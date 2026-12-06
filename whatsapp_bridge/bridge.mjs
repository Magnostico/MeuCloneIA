import { execFileSync } from "child_process";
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
let isRestarting = false;
let isShuttingDown = false;
let manualLogout = false;
let connectionState = "disconnected"; // disconnected | connecting | qr | connected
let lastWaState = "NONE";
let latestQrDataUrl = null;
let meInfo = null;
let cachedContacts = [];
let connectingSince = 0;
let lastHealthOkAt = 0;
let consecutiveHealthFails = 0;
let reconnectCount = 0;
let reconnectAttempts = 0;
let reconnectTimer = null;
let lastWatchdogTick = Date.now();
const botSentIds = new Set();

function rememberBotSentId(id) {
  if (!id) return;
  botSentIds.add(id);
  if (botSentIds.size > 1000) {
    const first = botSentIds.values().next().value;
    if (first) botSentIds.delete(first);
  }
}

function withTimeout(promise, ms, label) {
  let timer = null;
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`${label} timeout (${ms}ms)`)), ms);
    }),
  ]).finally(() => {
    if (timer) clearTimeout(timer);
  });
}

function hasSavedSession() {
  return fs.existsSync(path.join(AUTH_DIR, "session"));
}

function killOrphanProfileChrome(pid = null) {
  if (process.platform === "win32") {
    if (pid) {
      try {
        execFileSync("taskkill", ["/PID", String(pid), "/T", "/F"], { stdio: "ignore", timeout: 5000 });
      } catch (_) {}
    }
    try {
      // Kill ONLY headless Chrome processes bound to this app's wwebjs_auth profile (never user's Chrome!)
      const psCmd =
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | " +
        "Where-Object { $_.CommandLine -like '*wwebjs_auth*' } | " +
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }";
      execFileSync("powershell", ["-NoProfile", "-Command", psCmd], { stdio: "ignore", timeout: 8000 });
    } catch (_) {}
  } else if (pid) {
    try {
      process.kill(pid, "SIGKILL");
    } catch (_) {}
  }
}

async function destroyClientSafely() {
  const client = waClient;
  waClient = null;
  let browserPid = null;
  if (client) {
    try {
      browserPid = client.pupBrowser?.process?.()?.pid || null;
    } catch (_) {}
    try {
      await withTimeout(client.destroy(), 10000, "client.destroy");
    } catch (err) {
      logLine(`destroyClientSafely warning: ${err.message}`);
    }
  }
  // Ensure no child chrome.exe remains holding wwebjs_auth/session locked on Windows
  killOrphanProfileChrome(browserPid);
  cleanStaleChromeLocks();
}

function scheduleReconnect(reason) {
  if (isShuttingDown || manualLogout) return;
  if (reconnectTimer) return;
  const delaysMs = [8000, 20000, 45000, 60000];
  const delay = delaysMs[Math.min(reconnectAttempts, delaysMs.length - 1)];
  reconnectAttempts += 1;
  logLine(`Auto-reconnect scheduled in ${Math.round(delay / 1000)}s (reason=${reason}, attempt=${reconnectAttempts})`);
  reconnectTimer = setTimeout(async () => {
    reconnectTimer = null;
    await restartWhatsApp(reason);
  }, delay);
}

async function restartWhatsApp(reason) {
  if (isShuttingDown || manualLogout || isRestarting) return;
  isRestarting = true;
  reconnectCount += 1;
  logLine(`Restarting WhatsApp Web client (reason=${reason}, totalReconnects=${reconnectCount})...`);
  try {
    isInitializing = false;
    connectionState = "disconnected";
    lastWaState = "RESTARTING";
    latestQrDataUrl = null;
    meInfo = null;
    consecutiveHealthFails = 0;
    await destroyClientSafely();
    cleanStaleChromeLocks();
    await new Promise((r) => setTimeout(r, 1500));
  } finally {
    isRestarting = false;
  }
  await startWhatsApp();
}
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
  if (isShuttingDown || isRestarting) return;
  if (isInitializing || (waClient && (connectionState === "connected" || connectionState === "qr"))) {
    return;
  }
  manualLogout = false;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  isInitializing = true;
  connectingSince = Date.now();
  connectionState = "connecting";
  lastWaState = "INITIALIZING";
  logLine("Starting official Chrome WhatsApp Web client...");
  cleanStaleChromeLocks();

  const execPath = findBrowserExecutable();
  const client = new Client({
    authStrategy: new LocalAuth({ dataPath: AUTH_DIR }),
    puppeteer: {
      executablePath: execPath,
      headless: true,
      args: [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=CalculateNativeWinOcclusion",
        "--disable-ipc-flooding-protection",
      ],
    },
  });
  waClient = client;

  client.on("qr", async (qr) => {
    if (waClient !== client) return;
    connectionState = "qr";
    lastWaState = "QR";
    isInitializing = false;
    connectingSince = 0;
    reconnectAttempts = 0;
    try {
      latestQrDataUrl = await QRCode.toDataURL(qr, { margin: 2, width: 280 });
      logLine("QR Code ready.");
    } catch (_) {}
  });

  client.on("authenticated", () => {
    if (waClient !== client) return;
    logLine("WhatsApp Web authenticated! Finalizing ready state...");
    connectionState = "connecting";
    lastWaState = "AUTHENTICATED";
    connectingSince = Date.now();
    latestQrDataUrl = null;
  });

  client.on("auth_failure", (msg) => {
    if (waClient !== client) return;
    logLine(`Auth failure: ${msg}`);
    isInitializing = false;
    connectionState = "disconnected";
    lastWaState = "AUTH_FAILURE";
    scheduleReconnect("auth_failure");
  });

  client.on("change_state", (state) => {
    if (waClient !== client) return;
    lastWaState = String(state || "UNKNOWN");
    logLine(`WhatsApp state changed -> ${lastWaState}`);
    if (["CONFLICT", "UNLAUNCHED", "TIMEOUT"].includes(lastWaState)) {
      scheduleReconnect(`state_${lastWaState}`);
    }
  });

  client.on("ready", async () => {
    if (waClient !== client) return;
    isInitializing = false;
    connectingSince = 0;
    connectionState = "connected";
    lastWaState = "CONNECTED";
    lastHealthOkAt = Date.now();
    consecutiveHealthFails = 0;
    reconnectAttempts = 0;
    latestQrDataUrl = null;
    const wid = client.info?.wid?._serialized || "";
    const phone = client.info?.wid?.user || "";
    meInfo = {
      jid: wid,
      phone,
      name: client.info?.pushname || "Magno",
    };
    logLine(`READY & CONNECTED as ${JSON.stringify(meInfo)}`);
    refreshContactsList().catch(() => {});
  });

  client.on("disconnected", async (reason) => {
    if (waClient !== client) return;
    logLine(`Disconnected: ${reason}`);
    isInitializing = false;
    connectingSince = 0;
    connectionState = "disconnected";
    lastWaState = `DISCONNECTED:${reason}`;
    latestQrDataUrl = null;
    meInfo = null;
    await destroyClientSafely();
    if (!manualLogout && String(reason).toUpperCase() !== "LOGOUT") {
      scheduleReconnect(`disconnected_${reason}`);
    }
  });

  // Detect when Magno himself sends a message from his phone (Auto Human Takeover + #pausar/#ativar commands!)
  client.on("message_create", async (msg) => {
    try {
      if (waClient !== client) return;
      if (!msg || !msg.fromMe) return;
      const msgId = msg.id?._serialized || "";
      if (botSentIds.has(msgId)) return;

      const toJid = msg.to || "";
      if (!toJid || toJid === "status@broadcast" || toJid.endsWith("@g.us")) return;

      const msgType = msg.type || "";
      const rawBody = (msg.body || "").trim();

      // Filter ONLY exact echoes of the clone's own outgoing voice note or text message!
      if ((msgType === "ptt" || msgType === "audio") && isBotVoiceEcho(toJid)) {
        rememberBotSentId(msgId);
        return;
      }
      if (msgType === "chat" && isBotTextEcho(toJid, rawBody)) {
        rememberBotSentId(msgId);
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

  client.on("message", async (msg) => {
    try {
      if (waClient !== client) return;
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

      const isMyContact = Boolean(contact?.isMyContact);
      const isEnterprise = Boolean(contact?.isEnterprise);
      const isBusiness = Boolean(contact?.isBusiness || isEnterprise);
      const verifiedLevel = Number(contact?.verifiedLevel || msg._data?.verifiedLevel || 0);
      const isOfficialVerified = Boolean(isEnterprise || verifiedLevel >= 2);
      const interactiveTypes = new Set([
        "buttons",
        "list",
        "template_button_reply",
        "buttons_response",
        "list_response",
        "interactive",
        "native_flow",
        "hsm",
        "product",
        "order",
        "call_log",
        "ciphertext",
        "revoked",
      ]);
      const hasBotInteractive = Boolean(
        interactiveTypes.has(msg.type) ||
          (Array.isArray(msg.dynamicReplyButtons) && msg.dynamicReplyButtons.length > 0) ||
          msg._data?.isDynamicReplyButtonsMsg ||
          (Array.isArray(msg._data?.hydratedButtons) && msg._data.hydratedButtons.length > 0) ||
          msg._data?.interactiveHeader ||
          (Array.isArray(msg._data?.interactiveAnnotations) && msg._data.interactiveAnnotations.length > 0) ||
          msg._data?.list ||
          msg._data?.templateId
      );

      logLine(
        `Incoming WhatsApp message from ${fromJid} (${displayName}): type=${msg.type} ` +
          `saved=${isMyContact} biz=${isBusiness} verified=${isOfficialVerified} interactive=${hasBotInteractive}`
      );

      // Layer 1 anti-bot (zero API cost): block verified official accounts, interactive bot menus/buttons,
      // unsaved Business accounts, and unsaved document blasts (invoices/boletos).
      if (isOfficialVerified) {
        logLine(`Anti-bot skipped verified/enterprise account ${fromJid} (${displayName})`);
        return;
      }
      if (hasBotInteractive) {
        logLine(`Anti-bot skipped interactive/button/list message from ${fromJid} (${displayName}): type=${msg.type}`);
        return;
      }
      if (isBusiness && !isMyContact) {
        logLine(`Anti-bot skipped unsaved Business account ${fromJid} (${displayName})`);
        return;
      }
      if (msg.type === "document" && !isMyContact) {
        logLine(`Anti-bot skipped unsaved document/invoice from ${fromJid} (${displayName})`);
        return;
      }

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
              isMyContact,
              isBusiness,
              isOfficialVerified,
              msgType: msg.type,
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
            isMyContact,
            isBusiness,
            isOfficialVerified,
            msgType: msg.type,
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
    await client.initialize();
  } catch (err) {
    if (waClient !== client) return;
    isInitializing = false;
    connectingSince = 0;
    connectionState = "disconnected";
    lastWaState = "INIT_ERROR";
    logLine(`Initialize error: ${err.message}`);
    if (/already running/i.test(err.message || "")) {
      logLine("Detected locked wwebjs_auth Chrome profile — killing orphan profile Chrome processes...");
    }
    await destroyClientSafely();
    cleanStaleChromeLocks();
    scheduleReconnect("init_error");
  }
}

// Background Watchdog: detects PC sleep/hibernation, frozen Chromium tabs, or silent WebSocket drops!
setInterval(async () => {
  const now = Date.now();
  const elapsed = now - lastWatchdogTick;
  lastWatchdogTick = now;

  if (isShuttingDown || manualLogout || isRestarting) return;

  const wokeFromSleep = elapsed > 120000;
  if (wokeFromSleep) {
    logLine(`Watchdog detected system sleep/stall (${Math.round(elapsed / 1000)}s gap) — verifying WhatsApp link...`);
  }

  // Case 1: Stuck in "connecting" for > 95 seconds
  if ((isInitializing || connectionState === "connecting") && connectingSince > 0 && now - connectingSince > 95000) {
    logLine("Watchdog: client stuck in connecting > 95s — restarting...");
    await restartWhatsApp("stuck_connecting");
    return;
  }

  // Case 2: Disconnected unexpectedly with a saved session -> auto-reconnect!
  if (connectionState === "disconnected" && !isInitializing && hasSavedSession() && !reconnectTimer) {
    scheduleReconnect("watchdog_disconnected");
    return;
  }

  // Case 3: Claims "connected" -> actively probe Puppeteer page + WhatsApp Web connection state!
  if (connectionState === "connected" && waClient) {
    try {
      const browserAlive = Boolean(waClient.pupBrowser && waClient.pupBrowser.isConnected());
      const pageAlive = Boolean(waClient.pupPage && !waClient.pupPage.isClosed());
      if (!browserAlive || !pageAlive) {
        throw new Error(`chrome_dead(browser=${browserAlive},page=${pageAlive})`);
      }
      const state = await withTimeout(waClient.getState(), 10000, "getState");
      lastWaState = String(state || "UNKNOWN");
      if (state === "CONNECTED") {
        // Also ping the page JS event loop & network status to ensure tab isn't frozen
        const online = await withTimeout(
          waClient.pupPage.evaluate(() => Boolean(navigator.onLine)),
          5000,
          "page.eval"
        );
        if (online) {
          lastHealthOkAt = now;
          consecutiveHealthFails = 0;
          if (wokeFromSleep) {
            logLine("Watchdog: post-sleep check OK (CONNECTED & online).");
          }
          return;
        }
        throw new Error("browser_offline");
      }
      throw new Error(`unexpected_state_${lastWaState}`);
    } catch (err) {
      consecutiveHealthFails += 1;
      logLine(`Watchdog health fail #${consecutiveHealthFails}: ${err.message}`);
      if (wokeFromSleep || consecutiveHealthFails >= 2) {
        await restartWhatsApp(`watchdog_${err.message}`);
      }
    }
  }
}, 45000);

// Express Local Control API
const app = express();
app.use(express.json({ limit: "25mb" }));

app.get("/status", (_req, res) => {
  res.json({
    state: connectionState,
    waState: lastWaState,
    lastHealthOkAt,
    reconnectCount,
    qrDataUrl: latestQrDataUrl,
    me: meInfo,
    contactsCount: cachedContacts.length,
  });
});

app.post("/connect", (_req, res) => {
  manualLogout = false;
  startWhatsApp().catch((e) => logLine(`Connect error: ${e.message}`));
  res.json({ ok: true, state: connectionState });
});

app.post("/reconnect", (_req, res) => {
  manualLogout = false;
  restartWhatsApp("manual_api").catch((e) => logLine(`Reconnect error: ${e.message}`));
  res.json({ ok: true, state: "connecting" });
});

app.post("/logout", async (_req, res) => {
  manualLogout = true;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  try {
    if (waClient) {
      await withTimeout(waClient.logout(), 8000, "logout");
    }
  } catch (_) {}
  await destroyClientSafely();
  isInitializing = false;
  connectingSince = 0;
  connectionState = "disconnected";
  lastWaState = "LOGGED_OUT";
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
    if (sent?.id?._serialized) rememberBotSentId(sent.id._serialized);
    if (sent?.to && !trackedJids.includes(sent.to)) trackedJids.push(sent.to);

    logLine(`VOICE NOTE SENT OK to ${canonicalJid} id=${sent?.id?._serialized || "ok"}`);
    res.json({ ok: true, id: sent?.id?._serialized || null });
  } catch (err) {
    logLine(`send-voice error: ${err.message}`);
    if (/Session closed|Target closed|detached Frame|Execution context/i.test(err.message || "")) {
      scheduleReconnect("send_voice_dead_session");
    }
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
    if (sent?.id?._serialized) rememberBotSentId(sent.id._serialized);
    if (sent?.to && !trackedJids.includes(sent.to)) trackedJids.push(sent.to);

    logLine(`TEXT SENT OK to ${canonicalJid}`);
    res.json({ ok: true, id: sent?.id?._serialized || null });
  } catch (err) {
    logLine(`send-text error: ${err.message}`);
    if (/Session closed|Target closed|detached Frame|Execution context/i.test(err.message || "")) {
      scheduleReconnect("send_text_dead_session");
    }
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
  isShuttingDown = true;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  await destroyClientSafely();
  process.exit(0);
}
process.on("SIGINT", gracefulExit);
process.on("SIGTERM", gracefulExit);
process.on("unhandledRejection", (reason) => {
  const msg = reason?.message || String(reason || "");
  logLine(`unhandledRejection: ${msg}`);
  if (/Session closed|Target closed|detached Frame|Execution context|Protocol error/i.test(msg)) {
    scheduleReconnect("unhandled_rejection");
  }
});
process.on("uncaughtException", (err) => {
  const msg = err?.message || String(err || "");
  logLine(`uncaughtException: ${msg}`);
  if (/Session closed|Target closed|detached Frame|Execution context|Protocol error/i.test(msg)) {
    scheduleReconnect("uncaught_exception");
  }
});

app.post("/shutdown", async (_req, res) => {
  res.json({ ok: true });
  await gracefulExit();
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
