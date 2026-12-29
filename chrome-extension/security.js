// Host-enforced security policy inside the Chrome MV3 extension.
// Never overridable by LLM prompts or webpage scripts.

const DENIED_ROOT_DOMAINS = [
  "accounts.google.com",
  "myaccount.google.com",
  "passwords.google.com",
  "pay.google.com",
  "mail.google.com",
  "outlook.live.com",
  "outlook.office.com",
  "outlook.office365.com",
  "login.microsoftonline.com",
  "login.live.com",
  "account.microsoft.com",
  "paypal.com",
  "stripe.com",
  "web.whatsapp.com",
  "cihnet.co.ma",
  "attijarinet.com",
  "bmcedirect.ma",
  "chaabinet.co.ma",
  "baridnet.poste.ma",
  "cfgbank.com",
  "cnie.ma",
  "cnss.ma",
  "tax.gov.ma",
  "wathiqa.ma",
  "web.telegram.org",
  "proton.me",
  "bankofamerica.com",
  "chase.com",
  "wise.com",
  "binance.com",
  "coinbase.com",
  "bitwarden.com",
  "1password.com",
  "lastpass.com"
];

const DENIED_HOST_PATHS = [
  { host: "github.com", prefix: "/settings" },
  { host: "github.com", prefix: "/login" },
  { host: "github.com", prefix: "/sessions" },
  { host: "discord.com", prefix: "/login" }
];

function isPrivateOrLoopbackHost(hostname) {
  const h = String(hostname || "").trim().toLowerCase().replace(/^\[|\]$/g, "");
  if (!h) return true;
  if (
    h === "localhost" ||
    h === "0.0.0.0" ||
    h === "::1" ||
    h === "::" ||
    h.startsWith("fe80:") ||
    h.startsWith("fc") ||
    h.startsWith("fd") ||
    h.startsWith("::ffff:127.") ||
    h.startsWith("::ffff:10.") ||
    h.startsWith("::ffff:192.168.") ||
    h.endsWith(".local") ||
    h.endsWith(".internal")
  ) {
    return true;
  }
  const m = h.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (m) {
    const a = Number(m[1]);
    const b = Number(m[2]);
    if (a === 127 || a === 10 || a === 0) return true;
    if (a === 192 && b === 168) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
  }
  return false;
}

function isUrlDenied(rawUrl) {
  const text = String(rawUrl || "").trim();
  if (!text) return { denied: true, reason: "empty_url" };
  let parsed;
  try {
    parsed = new URL(text);
  } catch {
    return { denied: true, reason: "invalid_url" };
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return { denied: true, reason: `blocked_scheme:${parsed.protocol}` };
  }
  const host = parsed.hostname.toLowerCase();
  if (isPrivateOrLoopbackHost(host)) {
    return { denied: true, reason: "blocked_loopback_or_lan" };
  }
  for (const root of DENIED_ROOT_DOMAINS) {
    if (host === root || host.endsWith("." + root)) {
      return { denied: true, reason: `blocked_sensitive_domain:${root}` };
    }
  }
  const path = parsed.pathname.toLowerCase();
  for (const rule of DENIED_HOST_PATHS) {
    if ((host === rule.host || host.endsWith("." + rule.host)) && path.startsWith(rule.prefix)) {
      return { denied: true, reason: `blocked_sensitive_path:${rule.host}${rule.prefix}` };
    }
  }
  return { denied: false, reason: "" };
}

function rootDomain(rawUrl) {
  try {
    const host = new URL(rawUrl).hostname.toLowerCase();
    const parts = host.split(".").filter(Boolean);
    return parts.length >= 2 ? parts.slice(-2).join(".") : host;
  } catch {
    return "";
  }
}
