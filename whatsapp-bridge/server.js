/**
 * Standalone WhatsApp Multi-Device Companion Bridge for JARVIS.
 * Connects directly to WhatsApp via Baileys Multi-Device protocol.
 * Operates 24/7 independently of the user's phone battery.
 * Automatically downloads, stores, and auto-cleans voice notes.
 */

const http = require('http');
const fs = require('fs');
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

// Keep WhatsApp's local bridge separate from Jarvis's authenticated dashboard
// (which owns port 8765). The port remains configurable for existing setups.
const PORT = Number(process.env.JARVIS_WHATSAPP_PORT || 8767);
const ROOT_DIR = path.resolve(__dirname, '..');
const AUTH_DIR = path.resolve(__dirname, 'auth_info');
const OUTPUTS_DIR = path.resolve(ROOT_DIR, 'outputs');
const QR_PATH = path.resolve(OUTPUTS_DIR, 'whatsapp_qr.png');
const DESKTOP_QR = path.resolve(process.env.USERPROFILE || 'C:\\Users\\user', 'Desktop', 'WhatsApp_Link_QR.png');
const INBOX_LOG = path.resolve(ROOT_DIR, 'work', 'whatsapp_inbox.json');
const VOICE_DIR = path.resolve(ROOT_DIR, 'work', 'voice_notes');

// Prevent Node from exiting on unhandled promise rejections or socket drops
process.on('uncaughtException', (err) => {
  console.error('[bridge uncaughtException]:', err);
});
process.on('unhandledRejection', (reason, promise) => {
  console.error('[bridge unhandledRejection]:', reason);
});
setInterval(() => {}, 60000);

// Ensure required directories exist
if (!fs.existsSync(AUTH_DIR)) fs.mkdirSync(AUTH_DIR, { recursive: true });
if (!fs.existsSync(OUTPUTS_DIR)) fs.mkdirSync(OUTPUTS_DIR, { recursive: true });
if (!fs.existsSync(VOICE_DIR)) fs.mkdirSync(VOICE_DIR, { recursive: true });

let sock = null;
let currentQR = null;
let currentQRDataUrl = null;
let isConnected = false;
let userJid = null;
let userName = null;

// In-memory message store: { [jid]: [ { id, fromMe, sender, text, timestamp } ] }
const chatHistory = {};
const incomingNotifications = [];

function cleanOldVoiceNotes() {
  try {
    const files = fs.readdirSync(VOICE_DIR).map((f) => {
      const fullPath = path.join(VOICE_DIR, f);
      const stat = fs.statSync(fullPath);
      return { path: fullPath, time: stat.mtimeMs };
    });
    files.sort((a, b) => a.time - b.time);
    const now = Date.now();
    const maxAge = 24 * 60 * 60 * 1000; // 24-hour retention

    for (const file of files) {
      if (now - file.time > maxAge || files.length > 25) {
        try {
          fs.unlinkSync(file.path);
          files.shift();
        } catch (_) {}
      }
    }
  } catch (err) {
    console.error('[bridge] Error during voice note auto-clean:', err.message);
  }
}

function loadInbox() {
  try {
    if (fs.existsSync(INBOX_LOG)) {
      const data = JSON.parse(fs.readFileSync(INBOX_LOG, 'utf8'));
      if (Array.isArray(data)) {
        incomingNotifications.push(...data.slice(-50));
      }
    }
  } catch (_) {}
}

function saveInbox() {
  try {
    fs.writeFileSync(INBOX_LOG, JSON.stringify(incomingNotifications.slice(-50), null, 2), 'utf8');
  } catch (err) {
    console.error('[bridge] Error saving inbox:', err.message);
  }
}

loadInbox();
cleanOldVoiceNotes();

async function startWhatsAppBridge() {
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  let version = [2, 3000, 1015901307];
  try {
    const v = await fetchLatestBaileysVersion();
    if (v && v.version) version = v.version;
  } catch (_) {}

  sock = makeWASocket({
    version,
    logger: pino({ level: 'silent' }),
    printQRInTerminal: false,
    auth: state,
    browser: ['JARVIS Majordomo', 'Chrome', '120.0.0'],
    syncFullHistory: false,
    generateHighQualityLinkPreview: false,
  });

  sock.ev.on('creds.update', saveCreds);

  sock.ev.on('connection.update', async (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      currentQR = qr;
      console.log('[bridge] New QR Code generated. Saving to image...');
      try {
        currentQRDataUrl = await QRCode.toDataURL(qr, { width: 400, margin: 2 });
        await QRCode.toFile(QR_PATH, qr, { width: 500, margin: 2 });
        await QRCode.toFile(DESKTOP_QR, qr, { width: 500, margin: 2 });
      } catch (err) {
        console.error('[bridge] Failed to save QR image:', err.message);
      }
    }

    if (connection === 'close') {
      isConnected = false;
      const statusCode = lastDisconnect?.error?.output?.statusCode;
      const shouldReconnect = statusCode !== DisconnectReason.loggedOut;
      console.log(`[bridge] Connection closed (code: ${statusCode}). Reconnecting: ${shouldReconnect}`);
      if (shouldReconnect) {
        setTimeout(startWhatsAppBridge, 3000);
      } else {
        console.log('[bridge] Device logged out. Clearing auth directory.');
        try {
          fs.rmSync(AUTH_DIR, { recursive: true, force: true });
        } catch (_) {}
        setTimeout(startWhatsAppBridge, 3000);
      }
    } else if (connection === 'open') {
      isConnected = true;
      currentQR = null;
      currentQRDataUrl = null;
      userJid = sock.user?.id || '';
      userName = sock.user?.name || 'JARVIS User';
      console.log(`[bridge] WhatsApp connected successfully! Account: ${userJid} (${userName})`);

      try {
        if (fs.existsSync(DESKTOP_QR)) fs.unlinkSync(DESKTOP_QR);
      } catch (_) {}
    }
  });

  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    for (const msg of messages) {
      if (!msg.message) continue;

      const remoteJid = msg.key.remoteJid || '';
      const fromMe = Boolean(msg.key.fromMe);
      const pushName = msg.pushName || '';

      const content = msg.message;
      const isAudio = Boolean(content.audioMessage);
      const text =
        content.conversation ||
        content.extendedTextMessage?.text ||
        content.imageMessage?.caption ||
        content.videoMessage?.caption ||
        (isAudio ? '[Voice Note / Audio]' : '') ||
        '';

      if (!text && !isAudio) continue;

      const timestamp = msg.messageTimestamp ? Number(msg.messageTimestamp) * 1000 : Date.now();
      const cleanPhone = remoteJid.replace('@s.whatsapp.net', '').replace('@lid', '').replace('@g.us', '');

      let audioPath = null;
      let audioSeconds = 0;

      // Automatically download and cache voice note audio
      if (isAudio) {
        try {
          console.log(`[bridge] Downloading incoming voice note from ${pushName || cleanPhone}...`);
          const buffer = await downloadMediaMessage(
            msg,
            'buffer',
            {},
            { logger: pino({ level: 'silent' }), reuploadRequest: sock.updateMediaMessage }
          );
          const safeId = (msg.key.id || String(Date.now())).replace(/[^a-zA-Z0-9_-]/g, '');
          const audioFileName = `voice_${safeId}.ogg`;
          audioPath = path.resolve(VOICE_DIR, audioFileName);
          fs.writeFileSync(audioPath, buffer);
          audioSeconds = content.audioMessage.seconds || 0;
          cleanOldVoiceNotes();
          console.log(`[bridge] Voice note saved: ${audioPath} (${audioSeconds}s)`);
        } catch (err) {
          console.error('[bridge] Failed to download voice note:', err.message);
        }
      }

      const entry = {
        id: msg.key.id,
        remoteJid,
        phone: cleanPhone,
        sender: pushName || cleanPhone,
        fromMe,
        text,
        timestamp,
        date: new Date(timestamp).toLocaleTimeString(),
        hasAudio: isAudio,
        audioPath,
        seconds: audioSeconds,
      };

      if (!chatHistory[remoteJid]) chatHistory[remoteJid] = [];
      chatHistory[remoteJid].push(entry);
      if (chatHistory[remoteJid].length > 50) chatHistory[remoteJid].shift();

      if (!fromMe && !remoteJid.endsWith('@g.us')) {
        console.log(`[bridge] Message from ${entry.sender}: "${entry.text}"`);
        incomingNotifications.push(entry);
        saveInbox();
      }
    }
  });
}

// HTTP Server for JARVIS Python Backend
const server = http.createServer(async (req, res) => {
  const parsedUrl = new URL(req.url, `http://localhost:${PORT}`);
  const pathname = parsedUrl.pathname;

  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type');

  if (req.method === 'OPTIONS') {
    res.writeHead(204);
    res.end();
    return;
  }

  // 1. GET /status
  if (req.method === 'GET' && pathname === '/status') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(
      JSON.stringify({
        ok: true,
        connected: isConnected,
        userJid,
        userName,
        hasQR: Boolean(currentQR),
      })
    );
    return;
  }

  // 2. GET /notifications
  if (req.method === 'GET' && pathname === '/notifications') {
    const unread = incomingNotifications.slice(-20).reverse();
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(
      JSON.stringify({
        ok: true,
        count: unread.length,
        notifications: unread,
      })
    );
    return;
  }

  // 3. GET /latest-voice-note
  if (req.method === 'GET' && pathname === '/latest-voice-note') {
    const filterPhone = (parsedUrl.searchParams.get('phone') || '').replace(/[^\d]/g, '');
    const filterName = (parsedUrl.searchParams.get('name') || '').toLowerCase().trim();

    const voiceNotes = incomingNotifications.filter((n) => {
      if (!n.hasAudio || !n.audioPath || !fs.existsSync(n.audioPath)) return false;
      if (filterPhone && n.phone && !n.phone.includes(filterPhone)) return false;
      if (filterName && n.sender && !n.sender.toLowerCase().includes(filterName)) return false;
      return true;
    });

    const latest = voiceNotes.length > 0 ? voiceNotes[voiceNotes.length - 1] : null;

    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(
      JSON.stringify({
        ok: Boolean(latest),
        voiceNote: latest,
      })
    );
    return;
  }

  // 4. GET /chat?phone=...
  if (req.method === 'GET' && pathname === '/chat') {
    const phone = (parsedUrl.searchParams.get('phone') || '').replace(/[^\d]/g, '');
    const jid = `${phone}@s.whatsapp.net`;
    const messages = chatHistory[jid] || [];
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(
      JSON.stringify({
        ok: true,
        phone,
        count: messages.length,
        messages: messages.slice(-25),
      })
    );
    return;
  }

  // 5. POST /send
  if (req.method === 'POST' && pathname === '/send') {
    if (!isConnected || !sock) {
      res.writeHead(503, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: false, error: 'WhatsApp bridge is not connected or not linked yet.' }));
      return;
    }

    let body = '';
    req.on('data', (chunk) => {
      body += chunk;
    });

    req.on('end', async () => {
      try {
        const payload = JSON.parse(body || '{}');
        const rawPhone = (payload.to || payload.phone || '').replace(/[^\d]/g, '');
        const messageText = (payload.text || payload.message || '').trim();

        if (!rawPhone || !messageText) {
          res.writeHead(400, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ ok: false, error: 'Both phone and text are required.' }));
          return;
        }

        const jid = `${rawPhone}@s.whatsapp.net`;
        console.log(`[bridge] Sending to ${jid}: "${messageText}"...`);

        try {
          await sock.sendPresenceUpdate('composing', jid);
          await new Promise((r) => setTimeout(r, 800));
          await sock.sendPresenceUpdate('paused', jid);
        } catch (_) {}

        const sent = await sock.sendMessage(jid, { text: messageText });

        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(
          JSON.stringify({
            ok: true,
            messageId: sent.key.id,
            to: rawPhone,
            message: `Sent WhatsApp message to ${rawPhone} via standalone bridge.`,
          })
        );
      } catch (err) {
        console.error('[bridge] Send error:', err);
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ ok: false, error: err.message }));
      }
    });
    return;
  }

  // 5b. POST /send-file — send one local approved file with an optional caption
  if (req.method === 'POST' && pathname === '/send-file') {
    if (!isConnected || !sock) {
      res.writeHead(503, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: false, error: 'WhatsApp bridge is not connected or not linked yet.' }));
      return;
    }
    let body = '';
    req.on('data', (chunk) => { body += chunk; });
    req.on('end', async () => {
      try {
        const payload = JSON.parse(body || '{}');
        const rawPhone = (payload.to || payload.phone || '').replace(/[^\d]/g, '');
        const filePath = path.resolve(String(payload.filePath || ''));
        const caption = String(payload.caption || '').trim();
        const home = process.env.USERPROFILE || 'C:\\Users';
        const allowedRoots = [ROOT_DIR, path.join(home, 'Desktop'), path.join(home, 'Documents'), path.join(home, 'Downloads')]
          .map((p) => path.resolve(p));
        const allowed = allowedRoots.some((root) => filePath === root || filePath.startsWith(root + path.sep));
        // Keep validation errors separate.  A combined message made a valid
        // contact look invalid when the attachment path was stale or outside
        // the approved roots.
        if (!rawPhone || rawPhone.length < 8 || rawPhone.length > 15) {
          res.writeHead(400, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ ok: false, error: `Recipient phone number is missing or invalid after normalisation: ${rawPhone || '(empty)'}. Use the full international number, for example 1234567890.` }));
          return;
        }
        if (!fs.existsSync(filePath)) {
          res.writeHead(400, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ ok: false, error: `Attachment was not found: ${filePath}` }));
          return;
        }
        if (!allowed) {
          res.writeHead(403, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ ok: false, error: `Attachment is outside the approved Jarvis folders. Allowed roots: ${allowedRoots.join(', ')}` }));
          return;
        }
        const stat = fs.statSync(filePath);
        if (!stat.isFile() || stat.size > 100 * 1024 * 1024) {
          res.writeHead(400, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ ok: false, error: 'Attachment must be a file no larger than 100 MB.' }));
          return;
        }
        const jid = `${rawPhone}@s.whatsapp.net`;
        console.log(`[bridge] Sending file ${filePath} to ${jid}...`);
        const ext = path.extname(filePath).toLowerCase();
        const imageExts = new Set(['.jpg', '.jpeg', '.png', '.gif', '.webp']);
        const videoExts = new Set(['.mp4', '.mov', '.mkv', '.webm']);
        const audioExts = new Set(['.mp3', '.ogg', '.wav', '.m4a']);
        const data = fs.readFileSync(filePath);
        let content;
        if (imageExts.has(ext)) content = { image: data, caption, mimetype: `image/${ext.slice(1)}` };
        else if (videoExts.has(ext)) content = { video: data, caption, mimetype: `video/${ext.slice(1)}` };
        else if (audioExts.has(ext)) content = { audio: data, ptt: false, mimetype: `audio/${ext.slice(1)}` };
        else content = { document: data, fileName: path.basename(filePath), caption, mimetype: 'application/octet-stream' };
        const sent = await sock.sendMessage(jid, content);
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ ok: true, messageId: sent.key.id, to: rawPhone, fileName: path.basename(filePath) }));
      } catch (err) {
        console.error('[bridge] File send error:', err);
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ ok: false, error: err.message }));
      }
    });
    return;
  }

  // 6. POST /send-voice
  if (req.method === 'POST' && pathname === '/send-voice') {
    if (!isConnected || !sock) {
      res.writeHead(503, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: false, error: 'WhatsApp bridge is not connected or not linked yet.' }));
      return;
    }

    let body = '';
    req.on('data', (chunk) => {
      body += chunk;
    });

    req.on('end', async () => {
      try {
        const payload = JSON.parse(body || '{}');
        const rawPhone = (payload.to || payload.phone || '').replace(/[^\d]/g, '');
        const audioPath = payload.audioPath;

        if (!rawPhone || !audioPath || !fs.existsSync(audioPath)) {
          res.writeHead(400, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ ok: false, error: 'Valid phone and existing audioPath are required.' }));
          return;
        }

        const jid = `${rawPhone}@s.whatsapp.net`;
        console.log(`[bridge] Sending PTT voice note to ${jid} from ${audioPath}...`);

        try {
          await sock.sendPresenceUpdate('recording', jid);
          await new Promise((r) => setTimeout(r, 800));
          await sock.sendPresenceUpdate('paused', jid);
        } catch (_) {}

        const buffer = fs.readFileSync(audioPath);
        const sent = await sock.sendMessage(jid, {
          audio: buffer,
          mimetype: 'audio/ogg; codecs=opus',
          ptt: true,
        });

        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(
          JSON.stringify({
            ok: true,
            messageId: sent.key.id,
            to: rawPhone,
            message: `Sent WhatsApp voice note to ${rawPhone} via standalone bridge.`,
          })
        );
      } catch (err) {
        console.error('[bridge] Send voice error:', err);
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ ok: false, error: err.message }));
      }
    });
    return;
  }

  res.writeHead(404, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify({ ok: false, error: 'Endpoint not found.' }));
});

server.listen(PORT, '127.0.0.1', () => {
  console.log(`[bridge] JARVIS WhatsApp Bridge listening on http://127.0.0.1:${PORT}`);
  startWhatsAppBridge();
});
