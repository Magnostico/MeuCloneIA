import express from "express";
import fs from "fs";
import path from "path";
import QRCode from "qrcode";
import { fileURLToPath } from "url";
import pkg from "whatsapp-web.js";

const { Client, LocalAuth, MessageMedia } = pkg;

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const AUTH_DIR = path.join(__dirname, "wwebjs_auth");
const LOG_FILE = path.join(__dirname, "bridge.log");

const BRIDGE_PORT = Number(process.env.WA_BRIDGE_PORT || 8001);
const PYTHON_WEBHOOK_URL =
  process.env.PYTHON_WEBHOOK_URL || "http://127.0.0.1:8000/api/whatsapp/webhook";

function findBrowserExecutable() {
  const candidates = [
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
  ];
  for (const c of candidates) {
    if (fs.existsSync(c)) return c;
  }
  return undefined;
}

function logLine(msg) {
  const line = `[${new Date().toISOString()}] ${msg}\n`;
  try {
    fs.appendFileSync(LOG_FILE, line, "utf-8");
  } catch (_) {}
}

let waClient = null;
let isInitializing = false;
let connectionState = "disconnected"; // disconnected | connecting | qr | connected
let latestQrDataUrl = null;
let meInfo = null;
let cachedContacts = [];
const botSentIds = new Set();
// Precise per-chat, per-type tracking so clone messages NEVER cause false takeovers
// while Magno's own manual messages ALWAYS trigger takeover immediately!
const inFlightVoiceChats = new Map(); // jid -> count
const recentVoiceUntil = new Map();   // jid -> timestamp ms
const inFlightTextChats = new Map();  // jid -> count
const recentTextKeys = new Map();     // `${jid}|${body}` -> timestamp ms

function incMap(map, key, delta) {
  if (!key) return;
  const next = (map.get(key) || 0) + delta;
  if (next <= 0) map.delete(key);
  else map.set(key, next);
}

function isBotVoiceEcho(jid) {
  if (!jid) return false;
  if ((inFlightVoiceChats.get(jid) || 0) > 0) return true;
  return (recentVoiceUntil.get(jid) || 0) > Date.now();
}

function isBotTextEcho(jid, body) {
  if (!jid) return false;
  if ((inFlightTextChats.get(jid) || 0) > 0) return true;
  const key = `${jid}|${(body || "").trim()}`;
  const exp = recentTextKeys.get(key) || 0;
  if (exp > Date.now()) return true;
  if (exp > 0) recentTextKeys.delete(key);
  return false;
}

function cleanStaleChromeLocks() {
  const sessionDir = path.join(AUTH_DIR, "session");
  for (const name of ["SingletonLock", "SingletonCookie", "SingletonSocket"]) {
    const p = path.join(sessionDir, name);
    try {
      if (fs.existsSync(p)) fs.unlinkSync(p);
    } catch (_) {}
  }
}

const PYTHON_OWNER_URL = "http://127.0.0.1:8000/api/whatsapp/owner-action";

function normalizeTargetJid(jid) {
  if (!jid) return "";
  const s = String(jid).trim();
  if (s.endsWith("@s.whatsapp.net")) {
    return s.replace("@s.whatsapp.net", "@c.us");
  }
  if (s.includes("@")) return s;
  return `${s.replace(/\D/g, "")}@c.us`;
}

async function refreshContactsList() {
  if (!waClient || connectionState !== "connected") return;
  try {
    const all = await waClient.getContacts();
    const filtered = [];
    for (const c of all) {
      if (!c || !c.id || c.isGroup) continue;
      const serialized = c.id._serialized || "";
      if (!serialized.endsWith("@c.us") && !serialized.endsWith("@lid")) continue;
      if (!c.isMyContact && !c.name && !c.pushname) continue;
      const displayName = c.name || c.pushname || c.shortName || `+${c.number || ""}`;
      if (!displayName || displayName === "+") continue;
      filtered.push({
        jid: serialized,
        phone: c.number || "",
        displayName,
        notify: c.pushname || "",
      });
    }
    filtered.sort((a, b) => a.displayName.localeCompare(b.displayName, "pt-BR"));
    cachedContacts = filtered;
    logLine(`Contacts loaded: ${cachedContacts.length}`);
  } catch (err) {
    logLine(`refreshContactsList err: ${err.message}`);
  }
}

async function startWhatsApp() {
  if (isInitializing || (waClient && (connectionState === "connected" || connectionState === "qr"))) {
    return;
  }
  isInitializing = true;
  connectionState = "connecting";
  logLine("Starting official Chrome WhatsApp Web client...");
  cleanStaleChromeLocks();

  const execPath = findBrowserExecutable();
  waClient = new Client({
    authStrategy: new LocalAuth({ dataPath: AUTH_DIR }),
    puppeteer: {
      executablePath: execPath,
      headless: true,
      args: [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
      ],
    },
  });

  waClient.on("qr", async (qr) => {
    connectionState = "qr";
    isInitializing = false;
    try {
      latestQrDataUrl = await QRCode.toDataURL(qr, { margin: 2, width: 280 });
      logLine("QR Code ready.");
    } catch (_) {}
  });

  waClient.on("authenticated", () => {
    logLine("WhatsApp Web authenticated! Finalizing ready state...");
    connectionState = "connecting";
    latestQrDataUrl = null;
  });

  waClient.on("ready", async () => {
    isInitializing = false;
    connectionState = "connected";
    latestQrDataUrl = null;
    const wid = waClient.info?.wid?._serialized || "";
    const phone = waClient.info?.wid?.user || "";
    meInfo = {
      jid: wid,
      phone,
      name: waClient.info?.pushname || "Magno",
    };
    logLine(`READY & CONNECTED as ${JSON.stringify(meInfo)}`);
    refreshContactsList().catch(() => {});
  });

  waClient.on("disconnected", async (reason) => {
    logLine(`Disconnected: ${reason}`);
    isInitializing = false;
    connectionState = "disconnected";
    latestQrDataUrl = null;
    meInfo = null;
    try {
      await waClient.destroy();
    } catch (_) {}
    waClient = null;
  });

  // Detect when Magno himself sends a message from his phone (Auto Human Takeover + #pausar/#ativar commands!)
  waClient.on("message_create", async (msg) => {
    try {
      if (!msg || !msg.fromMe) return;
      const msgId = msg.id?._serialized || "";
      if (botSentIds.has(msgId)) return;

      const toJid = msg.to || "";
      if (!toJid || toJid === "status@broadcast" || toJid.endsWith("@g.us")) return;

      const msgType = msg.type || "";
      const rawBody = (msg.body || "").trim();

      // Filter ONLY exact echoes of the clone's own outgoing voice note or text message!
      if ((msgType === "ptt" || msgType === "audio") && isBotVoiceEcho(toJid)) {
        if (msgId) botSentIds.add(msgId);
        return;
      }
      if (msgType === "chat" && isBotTextEcho(toJid, rawBody)) {
        if (msgId) botSentIds.add(msgId);
        return;
      }

      const textBody = rawBody.toLowerCase();

      // Remote phone commands (#pausar, #ativar, #status) in self-chat or any chat!
      if (["#pausar", "#parar", "#off", "#ativar", "#ligar", "#on", "#status"].includes(textBody)) {
        logLine(`Owner command received from phone: ${textBody}`);
        await fetch(PYTHON_OWNER_URL, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action: "command",
            command: textBody,
            meJid: meInfo?.jid || toJid,
          }),
        });
        return;
      }

      if (textBody === "#clone") {
        logLine(`Owner returned chat ${toJid} back to clone.`);
        await fetch(PYTHON_OWNER_URL, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "release_chat", jid: toJid }),
        });
        return;
      }

      // If Magno manually messaged a contact (not self-chat), pause clone in that chat for 2h!
      const toPhone = toJid.split("@")[0];
      if (meInfo?.phone && toPhone !== meInfo.phone && toJid !== meInfo?.jid) {
        logLine(`Human takeover detected: Magno replied manually (${msgType}) in ${toJid}`);
        await fetch(PYTHON_OWNER_URL, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "takeover", jid: toJid, msgType }),
        });
      }
    } catch (_) {}
  });

  waClient.on("message", async (msg) => {
    try {
      if (!msg || msg.fromMe || msg.isStatus) return;
      if (msg.type === "e2e_notification" || msg.type === "notification_template" || msg.type === "gp2") return;
      const fromJid = msg.from || "";
      if (
        !fromJid ||
        fromJid === "status@broadcast" ||
        fromJid.endsWith("@g.us") ||
        fromJid.endsWith("@newsletter")
      ) {
        return;
      }

      const chat = await msg.getChat();
      if (chat.isGroup) return;

      const contact = await msg.getContact();
      const phone = contact?.number || fromJid.split("@")[0] || "";
      if (meInfo?.phone && phone === meInfo.phone) return;

      const displayName =
        contact?.name ||
        chat?.name ||
        contact?.pushname ||
        contact?.shortName ||
        msg._data?.notifyName ||
        "";

      logLine(`Incoming WhatsApp message from ${fromJid} (${displayName}): type=${msg.type}`);

      if (msg.hasMedia && (msg.type === "ptt" || msg.type === "audio")) {
        let media = null;
        for (let attempt = 1; attempt <= 3; attempt++) {
          try {
            media = await msg.downloadMedia();
            if (media && media.data) break;
          } catch (_) {}
          await new Promise((r) => setTimeout(r, 500));
        }
        if (media && media.data) {
          const resp = await fetch(PYTHON_WEBHOOK_URL, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              messageId: msg.id?._serialized || "",
              jid: fromJid,
              phone,
              name: displayName,
              kind: "audio",
              mimeType: media.mimetype || "audio/ogg",
              audioBase64: media.data,
              timestamp: msg.timestamp || Math.floor(Date.now() / 1000),
            }),
          });
          const body = await resp.json().catch(() => ({}));
          if (!body.queued) {
            logLine(`Webhook audio ignored for ${fromJid}: ${body.reason || resp.status}`);
          }
        } else {
          logLine(`Failed to download incoming audio media from ${fromJid} (${displayName})`);
        }
      } else if (msg.body && msg.body.trim()) {
        const resp = await fetch(PYTHON_WEBHOOK_URL, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            messageId: msg.id?._serialized || "",
            jid: fromJid,
            phone,
            name: displayName,
            kind: "text",
            text: msg.body.trim(),
            timestamp: msg.timestamp || Math.floor(Date.now() / 1000),
          }),
        });
        const body = await resp.json().catch(() => ({}));
        if (!body.queued) {
          logLine(`Webhook text ignored for ${fromJid}: ${body.reason || resp.status}`);
        }
      }
    } catch (err) {
      logLine(`Error on incoming message: ${err.message}`);
    }
  });

  try {
    await waClient.initialize();
  } catch (err) {
    isInitializing = false;
    connectionState = "disconnected";
    logLine(`Initialize error: ${err.message}`);
  }
}

// Express Local Control API
const app = express();
app.use(express.json({ limit: "25mb" }));

app.get("/status", (_req, res) => {
  res.json({
    state: connectionState,
    qrDataUrl: latestQrDataUrl,
    me: meInfo,
    contactsCount: cachedContacts.length,
  });
});

app.post("/connect", (_req, res) => {
  startWhatsApp().catch((e) => logLine(`Connect error: ${e.message}`));
  res.json({ ok: true, state: connectionState });
});

app.post("/logout", async (_req, res) => {
  try {
    if (waClient) {
      await waClient.logout();
      await waClient.destroy();
    }
  } catch (_) {}
  waClient = null;
  isInitializing = false;
  connectionState = "disconnected";
  latestQrDataUrl = null;
  meInfo = null;
  try {
    fs.rmSync(AUTH_DIR, { recursive: true, force: true });
  } catch (_) {}
  res.json({ ok: true });
});

app.get("/contacts", async (_req, res) => {
  if (cachedContacts.length === 0 && connectionState === "connected") {
    await refreshContactsList();
  }
  res.json({ contacts: cachedContacts });
});

app.post("/recording", async (req, res) => {
  try {
    if (!waClient || connectionState !== "connected") {
      return res.json({ ok: false });
    }
    const targetJid = normalizeTargetJid(req.body?.jid || "");
    if (!targetJid) return res.json({ ok: false });
    const chat = await waClient.getChatById(targetJid);
    await chat.sendStateRecording();
    res.json({ ok: true });
  } catch (_) {
    res.json({ ok: false });
  }
});

app.post("/send-voice", async (req, res) => {
  let trackedJids = [];
  try {
    if (!waClient || connectionState !== "connected") {
      return res.status(503).json({ error: "WhatsApp não está conectado." });
    }
    const { jid, oggBase64 } = req.body;
    if (!jid || !oggBase64) {
      return res.status(400).json({ error: "jid e oggBase64 são obrigatórios." });
    }

    const targetJid = normalizeTargetJid(jid);
    trackedJids = [targetJid];
    let canonicalJid = targetJid;
    try {
      const chat = await waClient.getChatById(targetJid);
      if (chat?.id?._serialized && chat.id._serialized !== targetJid) {
        canonicalJid = chat.id._serialized;
        trackedJids.push(canonicalJid);
      }
      await chat.sendStateRecording();
    } catch (_) {}

    for (const tj of trackedJids) incMap(inFlightVoiceChats, tj, 1);

    const media = new MessageMedia("audio/ogg; codecs=opus", oggBase64, "clone_voz.ogg");
    const sent = await waClient.sendMessage(canonicalJid, media, {
      sendAudioAsVoice: true,
    });
    if (sent?.id?._serialized) botSentIds.add(sent.id._serialized);
    if (sent?.to && !trackedJids.includes(sent.to)) trackedJids.push(sent.to);

    logLine(`VOICE NOTE SENT OK to ${canonicalJid} id=${sent?.id?._serialized || "ok"}`);
    res.json({ ok: true, id: sent?.id?._serialized || null });
  } catch (err) {
    logLine(`send-voice error: ${err.message}`);
    res.status(500).json({ error: err.message });
  } finally {
    const exp = Date.now() + 4000;
    for (const tj of trackedJids) {
      incMap(inFlightVoiceChats, tj, -1);
      recentVoiceUntil.set(tj, exp);
    }
  }
});

app.post("/send-text", async (req, res) => {
  let trackedJids = [];
  const rawText = String(req.body?.text || "").trim();
  try {
    if (!waClient || connectionState !== "connected") {
      return res.status(503).json({ error: "WhatsApp não está conectado." });
    }
    const { jid, text } = req.body;
    const targetJid = normalizeTargetJid(jid);
    trackedJids = [targetJid];
    let canonicalJid = targetJid;
    try {
      const chat = await waClient.getChatById(targetJid);
      if (chat?.id?._serialized && chat.id._serialized !== targetJid) {
        canonicalJid = chat.id._serialized;
        trackedJids.push(canonicalJid);
      }
    } catch (_) {}

    for (const tj of trackedJids) incMap(inFlightTextChats, tj, 1);
    const sent = await waClient.sendMessage(canonicalJid, text);
    if (sent?.id?._serialized) botSentIds.add(sent.id._serialized);
    if (sent?.to && !trackedJids.includes(sent.to)) trackedJids.push(sent.to);

    logLine(`TEXT SENT OK to ${canonicalJid}`);
    res.json({ ok: true, id: sent?.id?._serialized || null });
  } catch (err) {
    logLine(`send-text error: ${err.message}`);
    res.status(500).json({ error: err.message });
  } finally {
    const exp = Date.now() + 4000;
    for (const tj of trackedJids) {
      incMap(inFlightTextChats, tj, -1);
      recentTextKeys.set(`${tj}|${rawText}`, exp);
    }
  }
});

async function gracefulExit() {
  try {
    if (waClient) await waClient.destroy();
  } catch (_) {}
  process.exit(0);
}
process.on("SIGINT", gracefulExit);
process.on("SIGTERM", gracefulExit);

app.post("/shutdown", async (_req, res) => {
  res.json({ ok: true });
  try {
    if (waClient) await waClient.destroy();
  } catch (_) {}
  process.exit(0);
});

const server = app.listen(BRIDGE_PORT, "127.0.0.1", () => {
  logLine(`Official Chrome WhatsApp Web Bridge started on 127.0.0.1:${BRIDGE_PORT} pid=${process.pid}`);
  // Auto-start immediately so QR or saved Chrome profile is ready right away!
  startWhatsApp().catch((e) => logLine(`Auto-start err: ${e.message}`));
});

server.on("error", (err) => {
  logLine(`Port bind error (${err.code}) — exiting duplicate.`);
  process.exit(1);
});
