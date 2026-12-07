const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const path = require('path');
const pino = require('pino');
const QRCode = require('qrcode');

const {
  default: makeWASocket,
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestBaileysVersion,
  downloadMediaMessage,
} = require('@whiskeysockets/baileys');

const PORT = Number(process.env.JARVIS_WHATSAPP_PORT || 8767);
const ROOT_DIR = path.resolve(__dirname, '..');
const WORK_DIR = process.env.JARVIS_WORK_DIR
  ? path.resolve(process.env.JARVIS_WORK_DIR)
  : path.join(ROOT_DIR, 'work');
const AUTH_DIR = path.resolve(__dirname, 'auth_info');
const INBOX_FILE = path.join(WORK_DIR, 'whatsapp_inbox.json');
const GROUP_FEED_FILE = path.join(WORK_DIR, 'whatsapp_group_feed.json');
const WATCHED_GROUPS_FILE = path.join(WORK_DIR, 'whatsapp_watched_groups.json');
const EVENTS_FILE = path.join(WORK_DIR, 'whatsapp_events.json');
const HASHES_FILE = path.join(WORK_DIR, 'whatsapp_saved_hashes.json');
const VOICE_DIR = path.join(WORK_DIR, 'voice_notes');
const TOKEN_FILE = path.join(WORK_DIR, 'whatsapp_bridge_token.txt');

function ensureDir(dir) {
  fs.mkdirSync(dir, { recursive: true });
}

ensureDir(WORK_DIR);
ensureDir(AUTH_DIR);
ensureDir(VOICE_DIR);

function readJson(file, fallback) {
  try {
    const value = JSON.parse(fs.readFileSync(file, 'utf8'));
    return value == null ? fallback : value;
  } catch (_) {
    return fallback;
  }
}

function atomicWrite(file, value) {
  ensureDir(path.dirname(file));
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(value, null, 2), 'utf8');
  fs.renameSync(tmp, file);
}

function getBridgeToken() {
  const configured = String(process.env.JARVIS_WHATSAPP_BRIDGE_TOKEN || '').trim();
  if (configured.length >= 32) return configured;
  try {
    const existing = fs.readFileSync(TOKEN_FILE, 'utf8').trim();
    if (existing.length >= 32) return existing;
  } catch (_) {}
  const token = crypto.randomBytes(32).toString('hex');
  ensureDir(path.dirname(TOKEN_FILE));
  fs.writeFileSync(TOKEN_FILE, token, 'utf8');
  try { fs.chmodSync(TOKEN_FILE, 0o600); } catch (_) {}
  return token;
}

const BRIDGE_TOKEN = getBridgeToken();

function authorized(req) {
  const supplied = String(req.headers['x-jarvis-bridge-token'] || '');
  if (!supplied) return false;
  const a = Buffer.from(supplied);
  const b = Buffer.from(BRIDGE_TOKEN);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

function json(res, status, value) {
  res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(value));
}

let sock = null;
let running = true;
let connected = false;
let connecting = false;
let lastError = '';
let currentQRDataUrl = '';
let userJid = '';
let userName = '';
let userPhoneMasked = '';
let reconnectCount = 0;
let reconnectTimer = null;
let reconnectBackoffIndex = 0;
const reconnectDelays = [5000, 15000, 45000, 120000];

const chatHistory = {};
let incomingNotifications = Array.isArray(readJson(INBOX_FILE, [])) ? readJson(INBOX_FILE, []) : [];
let watchedGroups = Array.isArray(readJson(WATCHED_GROUPS_FILE, [])) ? readJson(WATCHED_GROUPS_FILE, []) : [];
let groupFeed = readJson(GROUP_FEED_FILE, {});
let eventItems = Array.isArray(readJson(EVENTS_FILE, [])) ? readJson(EVENTS_FILE, []) : [];
let savedHashes = readJson(HASHES_FILE, {});
let groupsCache = { at: 0, groups: [] };
const outgoingSendTimes = [];

function read(file, fallback) {
  return readJson(file, fallback);
}

function stripDevice(raw) {
  return String(raw || '').replace(/:\d+$/, '').replace(/[^\d]/g, '');
}

function bareUserJids() {
  const phone = stripDevice(sock && sock.user ? sock.user.id : '');
  const lid = stripDevice(sock && sock.user ? sock.user.lid : '');
  return {
    phoneJid: phone ? `${phone}@s.whatsapp.net` : '',
    lidJid: lid ? `${lid}@s.whatsapp.net`.replace('@s.whatsapp.net', '@lid') : '',
  };
}

function saveWatchedGroups() {
  atomicWrite(WATCHED_GROUPS_FILE, watchedGroups);
}

function pruneVoiceNotes() {
  try {
    const now = Date.now();
    const files = fs.readdirSync(VOICE_DIR).map((name) => {
      const full = path.join(VOICE_DIR, name);
      const stat = fs.statSync(full);
      return { full, mtime: stat.mtimeMs };
    }).sort((a, b) => b.mtime - a.mtime);
    for (let index = 0; index < files.length; index += 1) {
      const file = files[index];
      if (now - file.mtime > 24 * 60 * 60 * 1000 || index >= 25) {
        fs.unlinkSync(file.full);
      }
    }
  } catch (_) {}
}

function sanitizeSegment(value, fallback = 'unnamed') {
  let clean = String(value || fallback).normalize('NFKC')
    .replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_')
    .replace(/\.\.+/g, '_')
    .replace(/^\s+|\s+$/g, '')
    .slice(0, 80);
  return clean || fallback;
}

function studyInbox() {
  if (process.env.JARVIS_STUDY_INBOX_DIR) {
    return path.resolve(process.env.JARVIS_STUDY_INBOX_DIR);
  }
  return path.join(process.env.USERPROFILE || process.env.HOME || process.cwd(), 'Documents', 'Jarvis_Study_Inbox');
}

function resolvedInboxSegment(groupName) {
  const root = path.resolve(studyInbox());
  ensureDir(root);
  return { root, groupRoot: path.resolve(root, sanitizeSegment(groupName)) };
}

async function saveStudyAttachment(message, content, groupName) {
  const document = content.documentMessage || content.documentWithCaptionMessage?.documentMessage;
  const image = content.imageMessage;
  if (!document && !image) return null;
  if (document) {
    const mime = String(document.mimetype || '').toLowerCase();
    const filename = String(document.fileName || 'document');
    const ext = path.extname(filename).toLowerCase();
    if (!['.pdf', '.docx', '.pptx', '.xlsx', '.txt'].includes(ext)) return null;
    if (Number(document.fileLength || 0) > 25 * 1024 * 1024) return null;
    if (mime.includes('archive') || mime.includes('executable')) return null;
  } else {
    if (Number(image.fileLength || 0) > 10 * 1024 * 1024) return null;
  }

  let mimetype = '';
  let originalName = '';
  if (document) {
    mimetype = String(document.mimetype || '').toLowerCase();
    originalName = String(document.fileName || 'document');
  } else {
    mimetype = String(image.mimetype || '').toLowerCase();
    originalName = 'image';
  }
  let ext = path.extname(originalName).toLowerCase();
  if (!ext && image) {
    if (mimetype.includes('jpeg')) ext = '.jpg';
    else if (mimetype.includes('png')) ext = '.png';
    else if (mimetype.includes('webp')) ext = '.webp';
  }
  if (image && !['.jpg', '.jpeg', '.png', '.webp'].includes(ext)) return null;

  const data = await downloadMediaMessage(
    message,
    'buffer',
    {},
    { logger: pino({ level: 'silent' }), reuploadRequest: sock && sock.updateMediaMessage },
  );
  if (!Buffer.isBuffer(data) || data.length === 0) return null;
  const sha = crypto.createHash('sha256').update(data).digest('hex');
  savedHashes = readJson(HASHES_FILE, {});
  if (savedHashes[sha] && fs.existsSync(savedHashes[sha].savedPath)) return savedHashes[sha].savedPath;

  const { root, groupRoot } = resolvedInboxSegment(groupName);
  const subdir = image ? 'Images' : 'Docs';
  const targetDir = path.resolve(groupRoot, subdir);
  const resolvedTargetDir = path.resolve(targetDir);
  if (!resolvedTargetDir.startsWith(root + path.sep)) return null;
  ensureDir(resolvedTargetDir);
  const safeName = sanitizeSegment(path.basename(originalName, ext) || (image ? 'image' : 'document'), 'file') + ext;
  let target = path.resolve(resolvedTargetDir, safeName);
  if (!target.startsWith(resolvedTargetDir + path.sep)) return null;
  let counter = 1;
  while (fs.existsSync(target)) {
    const stem = path.basename(safeName, ext);
    target = path.resolve(resolvedTargetDir, `${stem}_${counter}${ext}`);
    counter += 1;
  }
  fs.writeFileSync(target, data, { mode: 0o600 });
  savedHashes[sha] = { savedPath: target };
  atomicWrite(HASHES_FILE, savedHashes);
  return target;
}

function normalizedPhoneJid(raw) {
  const digits = String(raw || '').replace(/\D/g, '');
  return digits.length >= 8 && digits.length <= 15 ? `${digits}@s.whatsapp.net` : '';
}

function individualTarget(raw) {
  const value = String(raw || '').trim();
  const digits = value.replace(/\D/g, '');
  if (value.endsWith('@g.us') || value.endsWith('@newsletter') || value.endsWith('@broadcast')) return null;
  if (digits.length < 8 || digits.length > 15) return null;
  return `${digits}@s.whatsapp.net`;
}

let outgoingIndex = 0;
function rateLimitSend() {
  const now = Date.now();
  while (outgoingSendTimes.length && now - outgoingSendTimes[0] > 60 * 60 * 1000) outgoingSendTimes.shift();
  if (outgoingSendTimes.length >= 20) {
    return { ok: false, error: 'WhatsApp outgoing hourly limit reached (20 messages).' };
  }
  if (outgoingSendTimes.length && now - outgoingSendTimes[outgoingSendTimes.length - 1] < 4000) {
    return { ok: false, error: 'WhatsApp outgoing rate limit: wait at least 4 seconds.' };
  }
  outgoingSendTimes.push(now);
  outgoingIndex += 1;
  return { ok: true };
}

function watchedGroupByJid(jid) {
  return watchedGroups.find((item) => String(item.jid) === jid);
}

function appendGroupFeed(entry) {
  const jid = entry.groupJid;
  const cut = Date.now() - 7 * 24 * 60 * 60 * 1000;
  let rows = Array.isArray(groupFeed[jid]) ? groupFeed[jid] : [];
  rows = rows.filter((row) => Number(row.timestamp || 0) >= cut);
  if (!rows.some((row) => row.id === entry.id)) rows.push(entry);
  rows = rows.slice(-300);
  groupFeed[jid] = rows;
  atomicWrite(GROUP_FEED_FILE, groupFeed);
}

function appendEvent(event) {
  if (!eventItems.some((item) => item.id === event.id)) eventItems.push(event);
  eventItems = eventItems.slice(-500);
  atomicWrite(EVENTS_FILE, eventItems);
}

async function startWhatsAppBridge() {
  if (connecting) return;
  connecting = true;
  lastError = '';
  try {
  try { sock?.end?.(); } catch (_) {}
  sock = null;
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  let version = [2, 3000, 1015901307];
  try {
    const fetched = await fetchLatestBaileysVersion();
    if (fetched && fetched.version) version = fetched.version;
  } catch (_) {}

  sock = makeWASocket({
    version,
    logger: pino({ level: 'silent' }),
    auth: state,
    browser: ['JARVIS Companion', 'Chrome', '120.0.0'],
    markOnlineOnConnect: false,
    syncFullHistory: false,
    printQRInTerminal: false,
    generateHighQualityLinkPreview: false,
  });

  sock.ev.on('creds.update', saveCreds);
  sock.ev.on('connection.update', async (update) => {
    if (update.qr) {
      try {
        currentQRDataUrl = await QRCode.toDataURL(update.qr, { width: 400, margin: 2 });
      } catch (_) {
        currentQRDataUrl = '';
      } finally {
        connecting = false;
      }
    }
    if (update.connection === 'open') {
      connecting = false;
      lastError = '';
      connected = true;
      reconnectCount = 0;
      reconnectBackoffIndex = 0;
      currentQRDataUrl = '';
      userJid = sock.user?.id || '';
      userName = sock.user?.name || '';
      const phone = stripDevice(userJid);
      userPhoneMasked = phone ? `${phone.slice(0, 2)}••••${phone.slice(-3)}` : '';
    }
    if (update.connection === 'close') {
      connecting = false;
      connected = false;
      currentQRDataUrl = '';
      const statusCode = update.lastDisconnect?.error?.output?.statusCode;
      lastError = statusCode === DisconnectReason.loggedOut ? 'WhatsApp session logged out.' : 'WhatsApp disconnected; reconnecting.';
      if (statusCode === DisconnectReason.loggedOut) {
        try { fs.rmSync(AUTH_DIR, { recursive: true, force: true }); } catch (_) {}
        reconnectTimer = null;
        return;
      }
      const base = reconnectDelays[Math.min(reconnectBackoffIndex, reconnectDelays.length - 1)];
      reconnectBackoffIndex = Math.min(reconnectBackoffIndex + 1, reconnectDelays.length - 1);
      const jitter = base * (0.85 + Math.random() * 0.30);
      reconnectTimer = setTimeout(startWhatsAppBridge, jitter);
    }
  });

  sock.ev.on('messages.upsert', async ({ messages }) => {
    for (const msg of messages || []) {
      if (!msg.message || msg.key?.remoteJid === 'status@broadcast') continue;
      const remoteJid = String(msg.key.remoteJid || '');
      if (remoteJid.endsWith('@newsletter')) continue;
      const content = msg.message;
      const fromMe = Boolean(msg.key.fromMe);
      const text = content.conversation
        || content.extendedTextMessage?.text
        || content.imageMessage?.caption
        || content.documentWithCaptionMessage?.caption
        || content.documentMessage?.caption
        || '';

      const timestamp = msg.messageTimestamp ? Number(msg.messageTimestamp) * 1000 : Date.now();
      const ids = bareUserJids();
      if (fromMe && (remoteJid === ids.phoneJid || remoteJid === ids.lidJid)) {
        const trimmed = text.trim();
        if (/^(جارفيس|jarvis)/i.test(trimmed) || trimmed.startsWith('#')) {
          const commandText = trimmed.replace(/^(جارفيس|jarvis)/i, '').replace(/^#+\s*/, '').trim();
          if (commandText) appendEvent({
            id: msg.key.id,
            type: 'self_command',
            text: trimmed,
            commandText,
            timestamp,
            savedFilePath: '',
          });
        }
        continue;
      }

      if (remoteJid.endsWith('@g.us')) {
        const watched = watchedGroupByJid(remoteJid);
        if (!watched) continue;
        let savedPath = '';
        if (!content.stickerMessage && !content.videoMessage && !content.audioMessage) {
          try {
            savedPath = await saveStudyAttachment(msg, content, watched.name || remoteJid) || '';
          } catch (_) {}
        }
        const sender = msg.pushName || remoteJid;
        appendGroupFeed({
          id: msg.key.id,
          groupJid: remoteJid,
          groupName: watched.name || remoteJid,
          sender,
          text,
          timestamp,
          hasMedia: Boolean(content.imageMessage || content.documentMessage || content.documentWithCaptionMessage),
          mediaType: content.imageMessage ? 'image' : (content.documentMessage || content.documentWithCaptionMessage ? 'document' : ''),
          savedPath,
        });
        continue;
      }

      if (!fromMe) {
        let audioPath = '';
        let seconds = 0;
        if (content.audioMessage) {
          seconds = Number(content.audioMessage.seconds || 0);
          const size = Number(content.audioMessage.fileLength || 0);
          if (size <= 10 * 1024 * 1024) {
            try {
              pruneVoiceNotes();
              const buffer = await downloadMediaMessage(
                msg,
                'buffer',
                {},
                { logger: pino({ level: 'silent' }), reuploadRequest: sock.updateMediaMessage },
              );
              const safeId = String(msg.key.id || crypto.randomBytes(6).toString('hex')).replace(/[^A-Za-z0-9_-]/g, '');
              audioPath = path.join(VOICE_DIR, `voice_${safeId}.ogg`);
              fs.writeFileSync(audioPath, buffer, { mode: 0o600 });
            } catch (_) {}
          }
        }
        const phone = normalizedPhoneJid(remoteJid).replace('@s.whatsapp.net', '');
        const entry = {
          id: msg.key.id,
          type: 'direct_message',
          phone,
          remoteJid,
          sender: msg.pushName || phone,
          text,
          timestamp,
          hasAudio: Boolean(content.audioMessage),
          audioPath,
          seconds,
        };
        incomingNotifications.push(entry);
        incomingNotifications = incomingNotifications.slice(-50);
        atomicWrite(INBOX_FILE, incomingNotifications);

        if (!chatHistory[remoteJid]) chatHistory[remoteJid] = [];
        chatHistory[remoteJid].push(entry);
        chatHistory[remoteJid] = chatHistory[remoteJid].slice(-40);

        appendEvent({
          id: entry.id,
          type: 'direct_message',
          phone: entry.phone,
          sender: entry.sender,
          text: entry.text,
          hasAudio: entry.hasAudio,
          audioPath: entry.audioPath,
          timestamp: entry.timestamp,
        });
      }
    }
  });

  sock.ev.on('messages.update', () => {});
  } catch (_) {
    connecting = false;
    connected = false;
    lastError = 'WhatsApp bridge startup failed.';
    try { sock?.end?.(); } catch (_) {}
    sock = null;
  }
}

async function readJsonBody(req) {
  let body = '';
  for await (const chunk of req) body += chunk;
  if (body.length > 64 * 1024) throw new Error('Request body too large.');
  return body ? JSON.parse(body) : {};
}

const server = http.createServer(async (req, res) => {
  if (!authorized(req)) {
    json(res, 401, { ok: false, error: 'Unauthorized bridge request.' });
    return;
  }
  const url = new URL(req.url, `http://127.0.0.1:${PORT}`);
  const pathname = url.pathname;
  if (req.method === 'GET' && pathname === '/status') {
    json(res, 200, {
      ok: true,
      running,
      connected,
      connecting,
      lastError,
      hasQR: Boolean(currentQRDataUrl),
      qrDataUrl: connected ? '' : currentQRDataUrl,
      userName,
      userPhoneMasked,
    });
    return;
  }
  if (req.method === 'GET' && pathname === '/groups') {
    if (Date.now() - groupsCache.at < 45000 && groupsCache.groups.length) {
      const merged = groupsCache.groups.map((item) => ({
        ...item,
        watched: Boolean(watchedGroupByJid(item.jid)),
      }));
      json(res, 200, { ok: true, groups: merged });
      return;
    }
    if (!connected || !sock) {
      json(res, 503, { ok: false, groups: [] });
      return;
    }
    try {
      const all = await sock.groupFetchAllParticipating();
      const groups = Object.entries(all || {}).map(([jid, value]) => ({
        jid,
        name: String(value.subject || jid),
        watched: Boolean(watchedGroupByJid(jid)),
      }));
      groupsCache = { at: Date.now(), groups };
      json(res, 200, { ok: true, groups });
    } catch (_) {
      json(res, 503, { ok: false, groups: [] });
    }
    return;
  }
  if (req.method === 'POST' && pathname === '/watched-groups') {
    try {
      const body = await readJsonBody(req);
      const action = String(body.action || '');
      const jid = String(body.jid || '').trim();
      const name = String(body.name || '').trim();
      if (action === 'set') watchedGroups = Array.isArray(body.groups) ? body.groups : watchedGroups;
      else if (jid.endsWith('@g.us') && action === 'watch') {
        watchedGroups = watchedGroups.filter((item) => item.jid !== jid);
        watchedGroups.push({ jid, name: sanitizeSegment(name, jid) });
      } else if (jid.endsWith('@g.us') && action === 'unwatch') {
        watchedGroups = watchedGroups.filter((item) => item.jid !== jid);
      } else {
        json(res, 400, { ok: false, error: 'Invalid watched-group action.' });
        return;
      }
      saveWatchedGroups();
      json(res, 200, { ok: true, watched: watchedGroups });
    } catch (_) {
      json(res, 400, { ok: false, error: 'Invalid watched-group request.' });
    }
    return;
  }
  if (req.method === 'GET' && pathname === '/group-feed') {
    const group = url.searchParams.get('group') || '';
    const since = Number(url.searchParams.get('since') || 0);
    let messages = [];
    for (const [jid, rows] of Object.entries(groupFeed)) {
      const watched = watchedGroupByJid(jid);
      if (!watched) continue;
      if (group && !jid.includes(group) && !String(watched.name || '').toLowerCase().includes(group.toLowerCase())) continue;
      messages.push(...rows.map((row) => ({ ...row, groupName: row.groupName || watched.name })));
    }
    if (since) messages = messages.filter((row) => Number(row.timestamp || 0) >= since);
    messages.sort((a, b) => Number(a.timestamp || 0) - Number(b.timestamp || 0));
    json(res, 200, { ok: true, messages, watched: watchedGroups });
    return;
  }
  if (req.method === 'GET' && pathname === '/events') {
    json(res, 200, { ok: true, events: eventItems.filter((item) => !item.acknowledged) });
    return;
  }
  if (req.method === 'POST' && pathname === '/events/ack') {
    try {
      const body = await readJsonBody(req);
      const ids = new Set((body.ids || []).map(String));
      eventItems = eventItems.map((item) => ids.has(String(item.id)) ? { ...item, acknowledged: true } : item);
      atomicWrite(EVENTS_FILE, eventItems);
      json(res, 200, { ok: true });
    } catch (_) {
      json(res, 400, { ok: false, error: 'Invalid event acknowledgement.' });
    }
    return;
  }
  if (req.method === 'GET' && pathname === '/notifications') {
    json(res, 200, { ok: true, count: incomingNotifications.length, notifications: incomingNotifications.slice(-50).reverse() });
    return;
  }
  if (req.method === 'GET' && pathname === '/latest-voice-note') {
    const phone = url.searchParams.get('phone') || '';
    const name = (url.searchParams.get('name') || '').toLowerCase();
    const latest = incomingNotifications.slice().reverse().find((row) =>
      row.hasAudio && row.audioPath && fs.existsSync(row.audioPath)
      && (!phone || row.phone.includes(phone))
      && (!name || String(row.sender || '').toLowerCase().includes(name))
    );
    json(res, 200, { ok: Boolean(latest), voiceNote: latest || null });
    return;
  }
  if (req.method === 'GET' && pathname === '/chat') {
    const phone = url.searchParams.get('phone') || '';
    const jid = normalizedPhoneJid(phone);
    json(res, 200, { ok: true, phone, count: (chatHistory[jid] || []).length, messages: (chatHistory[jid] || []).slice(-40) });
    return;
  }
  if (['/send', '/send-file', '/send-voice'].includes(pathname) && req.method === 'POST') {
    let body;
    try { body = await readJsonBody(req); } catch (_) { json(res, 400, { ok: false, error: 'Invalid JSON body.' }); return; }
    const rawTarget = String(body.to || body.phone || '');
    const jid = individualTarget(rawTarget);
    if (!jid) {
      json(res, 403, { ok: false, error: 'Sending to groups, broadcasts, or channels is permanently blocked.' });
      return;
    }
    if (!connected || !sock) { json(res, 503, { ok: false, error: 'WhatsApp bridge is not connected or not linked yet.' }); return; }
    const limited = rateLimitSend();
    if (!limited.ok) { json(res, 429, limited); return; }
    try {
      let content;
      if (pathname === '/send') content = { text: String(body.text || body.message || '').trim() };
      else if (pathname === '/send-file') {
        const filePath = path.resolve(String(body.filePath || ''));
        if (!fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) { json(res, 400, { ok: false, error: 'Attachment file was not found.' }); return; }
        const allowedRoots = [
          ROOT_DIR,
          path.join(process.env.USERPROFILE || process.env.HOME || '', 'Desktop'),
          path.join(process.env.USERPROFILE || process.env.HOME || '', 'Documents'),
          path.join(process.env.USERPROFILE || process.env.HOME || '', 'Downloads'),
        ].map((item) => path.resolve(item));
        if (!allowedRoots.some((root) => filePath.startsWith(root + path.sep))) { json(res, 403, { ok: false, error: 'Attachment is outside approved Jarvis folders.' }); return; }
        const data = fs.readFileSync(filePath);
        const ext = path.extname(filePath).toLowerCase();
        if (['.jpg', '.jpeg', '.png', '.webp'].includes(ext)) content = { image: data, caption: String(body.caption || '') };
        else content = { document: data, fileName: path.basename(filePath), caption: String(body.caption || '') };
      } else {
        const audioPath = path.resolve(String(body.audioPath || ''));
        const voiceRoot = path.resolve(VOICE_DIR);
        if (!audioPath.startsWith(voiceRoot + path.sep)) { json(res, 403, { ok: false, error: 'Voice-note file must reside inside the managed voice-notes directory.' }); return; }
        if (!fs.existsSync(audioPath) || !fs.statSync(audioPath).isFile()) { json(res, 400, { ok: false, error: 'Voice-note file was not found.' }); return; }
        content = { audio: fs.readFileSync(audioPath), mimetype: 'audio/ogg; codecs=opus', ptt: true };
      }
      if (pathname === '/send' && !content.text) { json(res, 400, { ok: false, error: 'Message text is required.' }); return; }
      const sent = await sock.sendMessage(jid, content);
      json(res, 200, { ok: true, messageId: sent.key.id, to: jid.replace('@s.whatsapp.net', '') });
    } catch (error) {
      json(res, 500, { ok: false, error: 'WhatsApp send failed.' });
    }
    return;
  }
  if (req.method === 'POST' && pathname === '/pair') {
    if (!connected && !currentQRDataUrl) {
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (!connecting) startWhatsAppBridge().catch(() => {});
    }
    const deadline = Date.now() + 4000;
    while (Date.now() < deadline && !connected && !currentQRDataUrl && connecting) {
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    json(res, 200, {
      ok: true,
      running,
      connected,
      connecting,
      lastError,
      hasQR: Boolean(currentQRDataUrl),
      qrDataUrl: connected ? '' : currentQRDataUrl,
    });
    return;
  }
  if (req.method === 'POST' && pathname === '/logout') {
    try {
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (sock) await sock.logout();
      sock = null;
      connected = false;
      fs.rmSync(AUTH_DIR, { recursive: true, force: true });
      ensureDir(AUTH_DIR);
      currentQRDataUrl = '';
      groupsCache = { at: 0, groups: [] };
      json(res, 200, { ok: true, connected: false });
    } catch (_) {
      json(res, 500, { ok: false, error: 'Could not disconnect WhatsApp cleanly.' });
    }
    return;
  }
  json(res, 404, { ok: false, error: 'Endpoint not found.' });
});

server.listen(PORT, '127.0.0.1', () => {
  startWhatsAppBridge().catch(() => {});
});
