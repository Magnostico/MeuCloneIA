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
let lastBotSendTs = 0;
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
      // Extra guard in case ID arrives slightly before/after sendMessage resolves
      if (Date.now() - lastBotSendTs < 1800) return;

      const toJid = msg.to || "";
      if (!toJid || toJid === "status@broadcast" || toJid.endsWith("@g.us")) return;

      const textBody = (msg.body || "").trim().toLowerCase();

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
        logLine(`Human takeover detected: Magno replied manually in ${toJid}`);
        await fetch(PYTHON_OWNER_URL, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "takeover", jid: toJid }),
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
        const media = await msg.downloadMedia();
        if (media && media.data) {
          await fetch(PYTHON_WEBHOOK_URL, {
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
        }
      } else if (msg.body && msg.body.trim()) {
        await fetch(PYTHON_WEBHOOK_URL, {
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

app.post("/send-voice", async (req, res) => {
  try {
    if (!waClient || connectionState !== "connected") {
      return res.status(503).json({ error: "WhatsApp não está conectado." });
    }
    const { jid, oggBase64 } = req.body;
    if (!jid || !oggBase64) {
      return res.status(400).json({ error: "jid e oggBase64 são obrigatórios." });
    }

    const targetJid = normalizeTargetJid(jid);
    try {
      const chat = await waClient.getChatById(targetJid);
      await chat.sendStateRecording();
      await new Promise((r) => setTimeout(r, 1100));
    } catch (_) {}

    lastBotSendTs = Date.now();
    const media = new MessageMedia("audio/ogg; codecs=opus", oggBase64, "clone_voz.ogg");
    const sent = await waClient.sendMessage(targetJid, media, {
      sendAudioAsVoice: true,
    });
    if (sent?.id?._serialized) botSentIds.add(sent.id._serialized);
    lastBotSendTs = Date.now();

    logLine(`VOICE NOTE SENT OK to ${targetJid} id=${sent?.id?._serialized || "ok"}`);
    res.json({ ok: true, id: sent?.id?._serialized || null });
  } catch (err) {
    logLine(`send-voice error: ${err.message}`);
    res.status(500).json({ error: err.message });
  }
});

app.post("/send-text", async (req, res) => {
  try {
    if (!waClient || connectionState !== "connected") {
      return res.status(503).json({ error: "WhatsApp não está conectado." });
    }
    const { jid, text } = req.body;
    const targetJid = normalizeTargetJid(jid);
    lastBotSendTs = Date.now();
    const sent = await waClient.sendMessage(targetJid, text);
    if (sent?.id?._serialized) botSentIds.add(sent.id._serialized);
    lastBotSendTs = Date.now();
    logLine(`TEXT SENT OK to ${targetJid}`);
    res.json({ ok: true, id: sent?.id?._serialized || null });
  } catch (err) {
    logLine(`send-text error: ${err.message}`);
    res.status(500).json({ error: err.message });
  }
});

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
