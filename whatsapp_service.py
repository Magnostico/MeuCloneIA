import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from google.genai import types
import imageio_ffmpeg
from pydantic import BaseModel, Field

from knowledge_base import _redact_sensitive_patterns
from tts_service import VoiceCloneService

BASE_DIR = Path(__file__).parent
BRIDGE_DIR = BASE_DIR / "whatsapp_bridge"
KNOWLEDGE_DIR = BASE_DIR / "knowledge"
KNOWLEDGE_DIR.mkdir(exist_ok=True)

WA_CONFIG_PATH = KNOWLEDGE_DIR / "whatsapp_config.json"
WA_RECADOS_PATH = KNOWLEDGE_DIR / "whatsapp_recados.json"
WA_LOG_PATH = BASE_DIR / "whatsapp_service.log"
BRIDGE_BASE_URL = "http://127.0.0.1:8001"


def wa_log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(f"[WhatsApp] {line}", flush=True)
    try:
        with WA_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


# Layer 2 deterministic anti-bot / URA patterns (zero Gemini API cost)
_BOT_PHRASE_RX = re.compile(
    r"|".join(
        [
            r"\bassistente\s+virtual\b",
            r"\batendente\s+virtual\b",
            r"\batendimento\s+autom[aá]tico\b",
            r"\bmensagem\s+autom[aá]tica\b",
            r"\benvio\s+autom[aá]tico\b",
            r"\bdisparo\s+autom[aá]tico\b",
            r"\bn[aã]o\s+responda\s+(esta|essa)\s+mensagem\b",
            r"\b(este|esse)\s+[eé]\s+(o\s+)?(nosso\s+)?canal\s+oficial\b",
            r"\bc[oó]digo\s+de\s+verifica[cç][aã]o\b",
            r"\bseu\s+c[oó]digo\s+(de\s+acesso\s+)?[eé]\b",
            r"\bdigite\s+(a\s+op[cç][aã]o|o\s+n[uú]mero|transcrever\s+[aá]udio)\b",
            r"\btransforme\s+o\s+seu\s+[aá]udio\s+em\s+texto\b",
            r"\bvoltar\s+ao\s+in[ií]cio\b",
            r"\bmenu\s+(principal|anterior)\b",
            r"\bfalar\s+com\s+(um\s+)?(atendente|especialista|humano)\b",
            r"\bencerrar\s+(o\s+)?atendimento\b",
            r"\bprotocolo\s+de\s+atendimento\b",
            r"\bn[uú]mero\s+de\s+protocolo\b",
            r"\bclique\s+em\s+pagamento\s+via\s+pix\b",
            r"\bprimeiros\s+d[ií]gitos\s+do\s+seu\s+cpf\b",
            r"\bpara\s+(sair|cancelar|descadastrar),?\s+digite\b",
            r"\bopt[-\s]?out\b",
            r"\bclone\s+digital\s+d[eo]\b",
        ]
    ),
    re.IGNORECASE,
)
_URA_MENU_OPTION_RX = re.compile(r"(?:^|\n|\s)(?:\[?[1-9]\]?\s*[-.)]|(?:[1-9]\ufe0f?\u20e3))\s*[A-Za-zÀ-ÿ]")


def detect_automated_bot_text(text: str) -> Optional[str]:
    """Returns a short reason string if text looks unmistakably like an automated bot/URA/invoice blast."""
    t = (text or "").strip()
    if not t:
        return None
    m = _BOT_PHRASE_RX.search(t)
    if m:
        return f"bot_phrase:{m.group(0)[:32].lower()}"
    # Numbered URA menus with 3+ options (e.g., "1- Claro Móvel, 2- Claro Tv, 3- ...")
    if len(_URA_MENU_OPTION_RX.findall(t)) >= 3:
        return "bot_ura_menu"
    # Automated invoice / boleto blast
    low = t.lower()
    if any(k in low for k in ("fatura", "boleto")) and "vencimento" in low and any(
        k in low for k in ("r$", "código de barras", "codigo de barras", "pix copia e cola", "copie o código")
    ):
        return "bot_invoice_blast"
    return None


class WhatsAppDecision(BaseModel):
    contact_transcript: str = Field(
        description="O que o contato disse (se enviou áudio, transcreva fielmente em português)."
    )
    is_automated_bot: bool = Field(
        default=False,
        description=(
            "True se o remetente for um assistente virtual, URA, menu de opções, bot de empresa/operadora/banco, "
            "notificação automática, cobrança/fatura disparada por sistema, código OTP ou outro clone de IA. "
            "Quando True, SEMPRE defina should_reply_audio=False!"
        ),
    )
    should_reply_audio: bool = Field(
        description=(
            "True para conversas reais com humanos (saudação, pergunta, conversa, recado). "
            "False quando is_automated_bot=True OU quando a conversa já terminou e o contato mandou só um encerramento curto ('valeu', 'obrigado', 'ok', '👍') para não gerar loop."
        )
    )
    reply_text: str = Field(
        default="",
        description=(
            "Fala natural em português carioca (curta, estilo áudio real de WhatsApp, sem markdown e sem emojis). "
            "Deixe vazio ('') quando should_reply_audio=False! "
            "Na primeira mensagem: se apresenta como o clone digital do Magno. Nas seguintes: RESPONDE de verdade ao que foi dito/perguntado, continuando a conversa."
        ),
    )
    has_recado: bool = Field(
        description=(
            "True se o contato deixou um recado, pedido, pergunta que só o Magno responde ou aviso importante NOVO "
            "(False se a pessoa mandou apenas 'oi'/'tudo bem' ou um agradecimento final 'ok'/'obrigado' sem informação nova)."
        )
    )
    recado_summary: str = Field(
        default="",
        description="Resumo claro e direto do recado/assunto NOVO deixado para o Magno (vazio se não houver assunto novo).",
    )


def wav_to_whatsapp_ogg(wav_bytes: bytes) -> bytes:
    """Converts 24kHz WAV bytes into native WhatsApp PTT Opus OGG in memory."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.run(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "wav",
            "-i",
            "pipe:0",
            "-c:a",
            "libopus",
            "-b:a",
            "32k",
            "-vbr",
            "on",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-application",
            "voip",
            "-f",
            "ogg",
            "pipe:1",
        ],
        input=wav_bytes,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def any_audio_to_wav(audio_bytes: bytes) -> bytes:
    """Converts incoming WhatsApp Opus/OGG/MP4 audio into clean 16kHz mono WAV for Gemini transcription."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.run(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "wav",
            "pipe:1",
        ],
        input=audio_bytes,
        capture_output=True,
        check=True,
    )
    return proc.stdout


class WhatsAppManager:
    def __init__(self, voice_service: VoiceCloneService) -> None:
        self.voice_service = voice_service
        self.bridge_proc: Optional[subprocess.Popen] = None
        self.config: dict[str, Any] = self._load_config()
        self.recados: list[dict[str, Any]] = self._load_recados()

        # Per-contact conversation history and debounce buffers
        self.contact_histories: dict[str, list[dict[str, Any]]] = {}
        self.contact_last_ts: dict[str, float] = {}
        # Contacts where Magno manually replied on his phone -> pause clone for 2 hours!
        self.human_takeover_until: dict[str, float] = {}
        # Contacts identified as automated bots / URA / invoice blasts -> mute for 24 hours!
        self.bot_muted_until: dict[str, float] = {}
        # Anti-loop reply timestamps per contact
        self.reply_timestamps: dict[str, list[float]] = {}
        self.pending_batches: dict[str, list[dict[str, Any]]] = {}
        self.debounce_timers: dict[str, threading.Timer] = {}
        # Per-contact lock so replies go out in order (never two at once for the same chat)
        self.contact_locks: dict[str, threading.Lock] = {}
        # Backup guard ONLY for voice echoes while /send-voice is actively in flight
        self.bot_sending_voice_until: dict[str, float] = {}
        self._last_billing_alert_ts: float = 0.0
        self._ai_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="wa-ai")
        self._tts_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="wa-tts")
        self._lock = threading.Lock()
        self._spawn_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._supervisor_thread = threading.Thread(
            target=self._bridge_supervisor_loop, daemon=True, name="wa-bridge-supervisor"
        )
        self._supervisor_thread.start()

    def _bridge_supervisor_loop(self) -> None:
        """Relança automaticamente o bridge.mjs caso ele feche/trave mesmo com o navegador fechado."""
        while not self._stop_event.wait(60.0):
            try:
                self.ensure_bridge_running()
            except Exception as exc:
                wa_log(f"Supervisor bridge erro: {exc}")

    def _load_config(self) -> dict[str, Any]:
        default_cfg = {
            "enabled": False,
            "filter_mode": "all_private",  # 'all_private' | 'allowlist'
            "allowed_jids": [],
            "blocked_jids": [],
            "notify_self": True,
            "away_note": "O Magno não pode atender agora, mas eu aviso ele assim que possível.",
        }
        if WA_CONFIG_PATH.exists():
            try:
                loaded = json.loads(WA_CONFIG_PATH.read_text(encoding="utf-8"))
                default_cfg.update(loaded)
            except Exception:
                pass
        return default_cfg

    def save_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        for k in ("enabled", "filter_mode", "allowed_jids", "blocked_jids", "notify_self", "away_note"):
            if k in updates and updates[k] is not None:
                self.config[k] = updates[k]
        WA_CONFIG_PATH.write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return self.config

    def _load_recados(self) -> list[dict[str, Any]]:
        if WA_RECADOS_PATH.exists():
            try:
                return json.loads(WA_RECADOS_PATH.read_text(encoding="utf-8"))
            except Exception:
                return []
        return []

    def _save_recados(self) -> None:
        WA_RECADOS_PATH.write_text(
            json.dumps(self.recados[:200], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def clear_recados(self) -> None:
        self.recados = []
        self._save_recados()

    # --------- Node Bridge Communication ---------
    def _bridge_request(
        self,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(
            f"{BRIDGE_BASE_URL}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def ensure_bridge_running(self) -> None:
        try:
            self._bridge_request("GET", "/status", timeout=1.5)
            return
        except Exception:
            pass

        with self._spawn_lock:
            try:
                self._bridge_request("GET", "/status", timeout=1.5)
                return
            except Exception:
                pass

            if self.bridge_proc and self.bridge_proc.poll() is None:
                return

            bridge_script = BRIDGE_DIR / "bridge.mjs"
            if not bridge_script.exists():
                return

            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self.bridge_proc = subprocess.Popen(
                ["node", str(bridge_script)],
                cwd=str(BRIDGE_DIR),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            for _ in range(20):
                time.sleep(0.25)
                try:
                    self._bridge_request("GET", "/status", timeout=1.0)
                    break
                except Exception:
                    continue

    def stop_bridge(self) -> None:
        self._stop_event.set()
        try:
            self._bridge_request("POST", "/shutdown", {}, timeout=3.0)
        except Exception:
            pass
        if self.bridge_proc and self.bridge_proc.poll() is None:
            try:
                self.bridge_proc.terminate()
            except Exception:
                pass

    def get_status(self) -> dict[str, Any]:
        self.ensure_bridge_running()
        try:
            st = self._bridge_request("GET", "/status", timeout=3.0)
        except Exception as exc:
            st = {"state": "bridge_offline", "error": str(exc), "qrDataUrl": None, "me": None}
        return {
            "bridge": st,
            "config": self.config,
            "recados_count": len(self.recados),
            "active_takeovers": sum(1 for exp in self.human_takeover_until.values() if exp > time.time()),
        }

    def start_qr_connection(self) -> dict[str, Any]:
        self.ensure_bridge_running()
        self._bridge_request("POST", "/connect", {})
        time.sleep(0.6)
        return self.get_status()

    def logout(self) -> dict[str, Any]:
        self.ensure_bridge_running()
        try:
            self._bridge_request("POST", "/logout", {})
        except Exception:
            pass
        return self.get_status()

    def list_contacts(self) -> list[dict[str, Any]]:
        self.ensure_bridge_running()
        res = self._bridge_request("GET", "/contacts", timeout=5.0)
        return res.get("contacts", [])

    def send_manual_voice(self, jid: str, text: str) -> dict[str, Any]:
        wav_bytes, _, tts_ms = self.voice_service.synthesize_speech(
            text=text,
            pure_timbre=True,
        )
        ogg_bytes = wav_to_whatsapp_ogg(wav_bytes)
        res = self._bridge_request(
            "POST",
            "/send-voice",
            {
                "jid": jid,
                "oggBase64": base64.b64encode(ogg_bytes).decode("ascii"),
            },
            timeout=30.0,
        )
        return {"ok": True, "tts_ms": tts_ms, "bridge": res}

    def handle_owner_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handles Magno's own manual messages from his phone (commands or automatic human takeover)."""
        action = payload.get("action", "")
        target_jid = (payload.get("jid") or "").strip()
        me_jid = (payload.get("meJid") or "").strip()

        if action == "command":
            cmd = (payload.get("command") or "").lower().strip()
            reply_msg = ""
            if cmd in ("#pausar", "#parar", "#off"):
                self.save_config({"enabled": False})
                reply_msg = "⏸️ *Clone Pausado!* Você assumiu o controle total do WhatsApp. Mande *#ativar* quando quiser religar."
            elif cmd in ("#ativar", "#ligar", "#on"):
                self.save_config({"enabled": True})
                self.human_takeover_until.clear()
                self.bot_muted_until.clear()
                reply_msg = "🟢 *Clone Reativado!* Já estou atendendo seus contatos novamente."
            elif cmd == "#status":
                ativos = sum(1 for exp in self.human_takeover_until.values() if exp > time.time())
                bots = sum(1 for exp in self.bot_muted_until.values() if exp > time.time())
                estado = "🟢 ATIVO" if self.config.get("enabled") else "⏸️ PAUSADO"
                reply_msg = (
                    f"📊 *Status do seu Clone Digital*\n"
                    f"• Atendimento: {estado}\n"
                    f"• Conversas assumidas por você: {ativos}\n"
                    f"• Bots/empresas silenciados (24h): {bots}\n"
                    f"• Recados anotados: {len(self.recados)}"
                )
            if reply_msg and me_jid:
                try:
                    self._bridge_request("POST", "/send-text", {"jid": me_jid, "text": reply_msg}, timeout=10.0)
                except Exception:
                    pass
            return {"ok": True, "command": cmd}

        if action == "takeover" and target_jid:
            msg_type = (payload.get("msgType") or "").lower()
            # Ignore ONLY voice/audio echoes while /send-voice is actively running;
            # Magno's manual text messages ALWAYS trigger takeover immediately!
            if msg_type in ("ptt", "audio") and self.bot_sending_voice_until.get(target_jid, 0.0) > time.time():
                wa_log(f"Ignorado eco de áudio do próprio clone em {target_jid}")
                return {"ok": True, "ignored": "bot_echo"}
            wa_log(f"Magno assumiu manualmente a conversa {target_jid} ({msg_type or 'msg'}) — clone pausado 2h nesse chat")
            # Cancel any pending debounce audio for this contact immediately!
            with self._lock:
                self.pending_batches.pop(target_jid, None)
                t = self.debounce_timers.pop(target_jid, None)
                if t:
                    t.cancel()
            # Pause clone in this specific chat for 2 hours while Magno chats directly!
            self.human_takeover_until[target_jid] = time.time() + 7200
            return {"ok": True, "takeover_jid": target_jid}

        if action == "release_chat" and target_jid:
            self.human_takeover_until.pop(target_jid, None)
            self.bot_muted_until.pop(target_jid, None)
            return {"ok": True, "released": target_jid}

        return {"ok": False}

    # --------- Incoming Webhook & Auto-Attendant ---------
    def _contact_block_reason(
        self, jid: str, phone: str, is_my_contact: Optional[bool] = None
    ) -> Optional[str]:
        if not self.config.get("enabled", False):
            return "disabled"

        norm_jid = jid.strip()
        now = time.time()
        if self.human_takeover_until.get(norm_jid, 0.0) > now:
            return "human_takeover"
        if self.bot_muted_until.get(norm_jid, 0.0) > now:
            return "bot_muted_24h"
        blocked = set(self.config.get("blocked_jids", []))
        if norm_jid in blocked or (phone and any(phone in b for b in blocked)):
            return "blocked"

        mode = self.config.get("filter_mode", "all_private")
        if mode == "contacts_only" and is_my_contact is False:
            return "not_in_contacts"
        if mode == "allowlist":
            allowed = set(self.config.get("allowed_jids", []))
            if not (norm_jid in allowed or (phone and any(phone in a for a in allowed))):
                return "not_in_allowlist"
        return None

    def _is_contact_allowed(
        self, jid: str, phone: str, is_my_contact: Optional[bool] = None
    ) -> bool:
        return self._contact_block_reason(jid, phone, is_my_contact=is_my_contact) is None

    def _mute_bot_chat(self, jid: str, name: str, reason: str, duration_s: float = 86400.0) -> None:
        self.bot_muted_until[jid] = time.time() + duration_s
        with self._lock:
            self.pending_batches.pop(jid, None)
            t = self.debounce_timers.pop(jid, None)
            if t:
                t.cancel()
        wa_log(f"Anti-bot silenciou {name} ({jid}) por {int(duration_s/3600)}h — motivo: {reason}")

    def _check_anti_loop_limit(self, jid: str, name: str, is_my_contact: bool) -> Optional[str]:
        now = time.time()
        window_s = 300.0 if is_my_contact else 600.0
        max_replies = 12 if is_my_contact else 3
        recent = [ts for ts in self.reply_timestamps.get(jid, []) if now - ts <= window_s]
        self.reply_timestamps[jid] = recent
        if len(recent) >= max_replies:
            if is_my_contact:
                self._mute_bot_chat(jid, name, f"loop_guard_saved({len(recent)}/5min)", duration_s=1800.0)
                return "loop_guard_saved"
            self._mute_bot_chat(jid, name, f"loop_guard_unknown({len(recent)}/10min)", duration_s=7200.0)
            return "loop_guard_unknown"
        return None

    def handle_incoming_webhook(self, event: dict[str, Any]) -> dict[str, Any]:
        jid = event.get("jid", "")
        phone = event.get("phone", "")
        name = event.get("name") or phone or jid
        kind = event.get("kind", "text")
        is_my_contact = event.get("isMyContact")
        is_my_contact_bool = True if is_my_contact is None else bool(is_my_contact)
        if not jid:
            return {"queued": False, "reason": "missing_jid"}

        # Layer 1 backup guard in Python (official verified or unsaved Business)
        if event.get("isOfficialVerified"):
            self._mute_bot_chat(jid, name, "official_verified")
            return {"queued": False, "reason": "official_verified"}
        if event.get("isBusiness") and is_my_contact is False:
            self._mute_bot_chat(jid, name, "unsaved_business")
            return {"queued": False, "reason": "unsaved_business"}

        reason = self._contact_block_reason(jid, phone, is_my_contact=is_my_contact)
        if reason:
            wa_log(f"Mensagem ({kind}) de {name} ignorada: {reason}")
            return {"queued": False, "reason": reason}

        # Layer 2 deterministic anti-bot / URA text detection (zero API cost!)
        if kind == "text":
            bot_reason = detect_automated_bot_text(event.get("text", ""))
            if bot_reason:
                self._mute_bot_chat(jid, name, bot_reason)
                return {"queued": False, "reason": bot_reason}

        # Layer 4 anti-loop circuit breaker
        loop_reason = self._check_anti_loop_limit(jid, name, is_my_contact_bool)
        if loop_reason:
            return {"queued": False, "reason": loop_reason}

        # Audio messages don't need a long multi-bubble merge wait -> respond snappily!
        delay_s = 1.2 if kind == "audio" else 2.2
        with self._lock:
            self.pending_batches.setdefault(jid, []).append(event)
            old_timer = self.debounce_timers.pop(jid, None)
            if old_timer:
                old_timer.cancel()
            timer = threading.Timer(delay_s, self._process_contact_batch, args=(jid,))
            timer.daemon = True
            self.debounce_timers[jid] = timer
            timer.start()

        wa_log(f"Recebido ({kind}) de {name} (agenda={is_my_contact_bool}) — aguardando {delay_s:.1f}s")
        return {"queued": True}

    def _extract_spoken_name(self, raw_name: str, phone: str) -> str:
        """Extracts a clean human first name suitable for speaking aloud (never reads digits or emojis)."""
        cleaned = re.sub(r"[^\w\sÀ-ÿ-]", " ", raw_name or "").strip()
        # Remove pure numbers
        words = [w for w in cleaned.split() if not w.isdigit() and w.lower() not in ("contato", "amigo", "cliente")]
        if not words:
            return ""
        return words[0].capitalize()

    def _process_contact_batch(self, jid: str) -> None:
        with self._lock:
            contact_lock = self.contact_locks.setdefault(jid, threading.Lock())
        # Serialize per contact: if a reply is still being generated, the next batch waits its turn
        with contact_lock:
            with self._lock:
                batch = self.pending_batches.pop(jid, [])
                self.debounce_timers.pop(jid, None)
            if not batch:
                return
            # Magno may have taken over while we were waiting
            if not self._is_contact_allowed(jid, batch[-1].get("phone", "")):
                wa_log(f"Lote descartado para {jid}: clone pausado/assumido.")
                return
            self._process_batch_locked(jid, batch)

    def _send_recording_state(self, jid: str) -> None:
        try:
            self._bridge_request("POST", "/recording", {"jid": jid}, timeout=2.5)
        except Exception:
            pass

    def _send_voice_reply(self, jid: str, text: str) -> None:
        """Sends the reply as a voice note; if Google TTS is slow (> TTS_DEADLINE_S), sends TEXT instead right away."""
        TTS_DEADLINE_S = 25.0
        t0 = time.perf_counter()
        future = self._tts_pool.submit(
            self.voice_service.synthesize_speech, text=text, pure_timbre=True, timeout_s=TTS_DEADLINE_S
        )
        wav_bytes = b""
        try:
            wav_bytes, _, _ = future.result(timeout=TTS_DEADLINE_S)
            wa_log(f"TTS ok em {int((time.perf_counter()-t0)*1000)} ms")
        except FuturesTimeout:
            future.cancel()
            wa_log(f"TTS lento (> {TTS_DEADLINE_S:.0f}s) — enviando resposta em TEXTO para {jid}")
        except Exception as exc:
            wa_log(f"TTS falhou: {exc} — enviando resposta em TEXTO para {jid}")

        # Re-check if Magno manually took over while TTS was generating!
        if self.human_takeover_until.get(jid, 0.0) > time.time():
            wa_log(f"Envio cancelado para {jid}: Magno assumiu a conversa durante a geração.")
            return

        if not wav_bytes:
            self._bridge_request("POST", "/send-text", {"jid": jid, "text": text}, timeout=20.0)
            wa_log(f"Resposta em texto entregue para {jid}")
            return

        ogg_bytes = wav_to_whatsapp_ogg(wav_bytes)
        self.bot_sending_voice_until[jid] = time.time() + 60.0
        try:
            t0 = time.perf_counter()
            self._bridge_request(
                "POST",
                "/send-voice",
                {"jid": jid, "oggBase64": base64.b64encode(ogg_bytes).decode("ascii")},
                timeout=45.0,
            )
            wa_log(f"Áudio entregue ao WhatsApp em {int((time.perf_counter()-t0)*1000)} ms")
        finally:
            self.bot_sending_voice_until[jid] = time.time() + 2.0

    def _process_batch_locked(self, jid: str, batch: list[dict[str, Any]]) -> None:
        t_start = time.perf_counter()

        # Reset conversation session if > 2 hours since last message from this contact
        now_ts = time.time()
        last_ts = self.contact_last_ts.get(jid, 0.0)
        if now_ts - last_ts > 7200:
            self.contact_histories.pop(jid, None)
        self.contact_last_ts[jid] = now_ts

        raw_name = batch[-1].get("name") or ""
        phone = batch[-1].get("phone", "")
        spoken_first_name = self._extract_spoken_name(raw_name, phone)
        contact_label = raw_name if raw_name and raw_name != "Contato" else (f"+{phone}" if phone else jid)

        # Immediately show "gravando áudio..." for saved contacts; for unsaved numbers wait until AI confirms it's not a bot!
        if batch[-1].get("isMyContact") is not False:
            threading.Thread(target=self._send_recording_state, args=(jid,), daemon=True).start()

        try:
            t0 = time.perf_counter()
            ai_future = self._ai_pool.submit(
                self._generate_whatsapp_decision, jid, spoken_first_name, contact_label, batch
            )
            decision = ai_future.result(timeout=28.0)
            wa_log(
                f"IA respondeu {contact_label} em {int((time.perf_counter()-t0)*1000)} ms "
                f"(audio={decision.should_reply_audio}, recado={decision.has_recado}, bot={decision.is_automated_bot})"
            )
        except FuturesTimeout:
            wa_log(f"Timeout IA (>28s) para {contact_label} — liberando trava para próximas mensagens.")
            return
        except Exception as exc:
            wa_log(f"Erro IA para {jid}: {exc}")
            err_s = str(exc)
            if "402" in err_s or "RESOURCE_EXHAUSTED" in err_s or "prepayment credits" in err_s.lower():
                self._notify_billing_alert(contact_label)
            return

        # Re-check if Magno manually took over while AI was thinking!
        if self.human_takeover_until.get(jid, 0.0) > time.time():
            wa_log(f"Resposta cancelada para {contact_label}: Magno assumiu a conversa.")
            return

        # Layer 3 AI anti-bot: hard-enforce silence & mute chat for 24h!
        if decision.is_automated_bot:
            decision.should_reply_audio = False
            decision.reply_text = ""
            self._mute_bot_chat(jid, contact_label, "ai_detected_bot", duration_s=86400.0)

        # 1. Send voice note FIRST to the contact so nothing delays the audio reply!
        sent_audio = False
        if decision.should_reply_audio and decision.reply_text.strip():
            try:
                self._send_voice_reply(jid, decision.reply_text)
                sent_audio = True
                self.reply_timestamps.setdefault(jid, []).append(time.time())
            except Exception as exc:
                wa_log(f"Erro ao enviar áudio PTT para {jid}: {exc}")
        wa_log(f"Ciclo completo para {contact_label}: {int((time.perf_counter()-t_start)*1000)} ms")

        # 2. Save recado / contact ping and send summary note to Magno's own chat
        contact_name = contact_label
        recorded_reply = decision.reply_text.strip() if sent_audio else ""
        if decision.has_recado and decision.recado_summary.strip():
            recado_item = {
                "id": f"rec_{int(time.time()*1000)}",
                "timestamp": datetime.now().strftime("%d/%m/%Y %H:%M"),
                "jid": jid,
                "phone": phone,
                "contact_name": contact_name,
                "summary": decision.recado_summary.strip(),
                "transcript": decision.contact_transcript.strip(),
                "clone_reply": recorded_reply,
                "replied_audio": sent_audio,
                "is_bot": bool(decision.is_automated_bot),
            }
            self.recados.insert(0, recado_item)
            self._save_recados()
            self._notify_magno_self(recado_item)
        elif sent_audio and len(self.contact_histories.get(jid, [])) == 1:
            ping_item = {
                "id": f"rec_{int(time.time()*1000)}",
                "timestamp": datetime.now().strftime("%d/%m/%Y %H:%M"),
                "jid": jid,
                "phone": phone,
                "contact_name": contact_name,
                "summary": f"{contact_name} entrou em contato no WhatsApp.",
                "transcript": decision.contact_transcript.strip(),
                "clone_reply": recorded_reply,
                "replied_audio": True,
                "is_bot": False,
            }
            self.recados.insert(0, ping_item)
            self._save_recados()
            self._notify_magno_self(ping_item, is_initial_ping=True)

    def _notify_billing_alert(self, contact_name: str) -> None:
        now = time.time()
        if now - self._last_billing_alert_ts < 1800:
            return
        self._last_billing_alert_ts = now
        try:
            st = self._bridge_request("GET", "/status", timeout=3.0)
            me_jid = (st.get("me") or {}).get("jid")
            if not me_jid:
                return
            msg = (
                "⚠️ *Alerta do seu Clone Digital*\n"
                f"Não consegui responder *{contact_name}* porque os créditos da API do Google (AI Studio) acabaram (erro 402).\n"
                "Recarregue em: https://ai.studio/projects"
            )
            self._bridge_request("POST", "/send-text", {"jid": me_jid, "text": msg}, timeout=10.0)
        except Exception:
            pass

    def _notify_magno_self(self, item: dict[str, Any], is_initial_ping: bool = False) -> None:
        if not self.config.get("notify_self", True):
            return
        try:
            st = self._bridge_request("GET", "/status", timeout=3.0)
            me = st.get("me") or {}
            me_jid = me.get("jid")
            if not me_jid:
                return
            header = "🔔 *Alguém te chamou no WhatsApp*" if is_initial_ping else "📬 *Novo Recado Anotado pelo seu Clone*"
            msg = (
                f"{header}\n"
                f"👤 *Contato:* {item['contact_name']} ({item['phone'] or item['jid']})\n"
                f"🕒 *Horário:* {item['timestamp']}\n"
                f"📝 *Resumo:* {item['summary']}\n"
                f"💬 *Mensagem:* _{item['transcript']}_"
            )
            self._bridge_request("POST", "/send-text", {"jid": me_jid, "text": msg}, timeout=10.0)
        except Exception:
            pass

    def _generate_whatsapp_decision(
        self,
        jid: str,
        first_name: str,
        full_name: str,
        batch: list[dict[str, Any]],
    ) -> WhatsAppDecision:
        client = self.voice_service._make_client(timeout_s=25.0)
        history = self.contact_histories.get(jid, [])
        is_first_turn = len(history) == 0

        dna = self.voice_service.kb.get_speaking_dna()
        query_hint = " ".join(item.get("text", "") for item in batch if item.get("text")).strip()
        safe_bio = self.voice_service.kb.get_context(query=query_hint or None, audience="public", top_k=5)
        living_mem = _redact_sensitive_patterns(self.voice_service.kb.get_living_memories())
        away_note = self.config.get("away_note", "")

        name_hint = (
            f"Chame a pessoa cordialmente pelo nome '{first_name}'."
            if first_name
            else "Cumprimente a pessoa cordialmente (não há nome salvo, então NÃO leia números de telefone)."
        )

        sys_prompt = (
            "Você é o clone digital do Magno atendendo o WhatsApp pessoal dele com um áudio na voz dele.\n"
            "REGRAS OBRIGATÓRIAS:\n"
            "1) NUNCA se chame de 'Magno IA'. Apresente-se cordialmente dizendo que é 'o clone digital do Magno'.\n"
            "2) Sotaque e fraseado carioca cordial e natural do Rio de Janeiro, "
            "com pontuação normal (vírgulas, pontos e interrogações) para dar ritmo natural à voz, "
            "mas sem gírias paulistas ('meu', 'daora'), sem markdown, sem asteriscos e sem emojis no `reply_text` (pois será falado em áudio!).\n"
            f"3) Contexto atual do Magno: {away_note}\n"
            f"4) {name_hint}\n"
            "5) Se for a PRIMEIRA mensagem dessa conversa (`primeira_interacao=True`), inclua de forma fluida e cordial:\n"
            "   (a) cumprimentar falando o nome da pessoa (se disponível);\n"
            "   (b) dizer cordialmente quem é ('aqui é o clone digital do Magno');\n"
            "   (c) dizer que vai avisar ao Magno que ela entrou em contato;\n"
            "   (d) dizer que, se quiser adiantar o assunto, pode deixar recado ou bater um papo com você por aqui mesmo (texto ou áudio).\n"
            "   Se ela JÁ fez uma pergunta nessa primeira mensagem, responda a pergunta também (seguindo as regras 6 e 7).\n"
            "6) CONVERSA DE VERDADE (mensagens seguintes): NÃO se apresente de novo e NÃO repita o texto de boas-vindas! "
            "Continue a conversa naturalmente como o Magno conversaria: responda perguntas, comente, brinque, dê opinião, ajude e explique coisas "
            "(tecnologia, cotidiano, dúvidas gerais, assuntos públicos sobre o Magno que estejam nas informações seguras abaixo). "
            "Você DEVE continuar conversando normalmente com o contato até o Magno assumir a conversa.\n"
            "7) PRIVACIDADE ABSOLUTA: NUNCA revele dados sensíveis (CPF, RG, CNPJ, documentos, senhas, endereço residencial, dinheiro/salário/finanças, "
            "saúde/médico, e-mails privados, telefone de terceiros, dados de familiares ou localização em tempo real). "
            "Se pedirem algo sensível, recuse com simpatia dizendo que por segurança você não compartilha dados privados. "
            "E NUNCA invente fatos sobre a agenda ou vida atual do Magno (ex.: 'onde ele está agora', 'vai trabalhar amanhã') "
            "que não estejam abaixo: diga com naturalidade que isso você vai confirmar com ele e anote como recado (`has_recado=True`), mantendo o papo vivo.\n"
            "8) DETECÇÃO OBRIGATÓRIA DE ROBÔ / EMPRESA AUTOMÁTICA (ZERO LOOP): Se o remetente for um assistente virtual, URA, "
            "menu numerado de opções, notificação automática de banco/operadora/loja/entrega, fatura/boleto, código de verificação, "
            "promoção/spam ou outro clone de IA, defina OBRIGATORIAMENTE `is_automated_bot=True`, `should_reply_audio=False` e `reply_text=''`. "
            "NUNCA envie áudio respondendo a um robô! Se for um aviso útil (como fatura ou entrega), apenas preencha `has_recado=True` e `recado_summary`.\n"
            "9) Quando um humano deixar um recado, pedido ou pergunta NOVA que só o Magno pode responder, preencha `has_recado=True` e `recado_summary`. "
            "Se a pessoa mandou apenas um encerramento curto ('valeu', 'obrigado', 'ok', 'tchau', '👍') sem assunto novo, defina `should_reply_audio=False`, "
            "`reply_text=''` e `has_recado=False` (não repita recados antigos!). Se houver QUALQUER pergunta ou assunto novo de humano, responda (`should_reply_audio=True`).\n"
            "10) Mantenha o `reply_text` fluido e direto (1 a 3 frases curtas, ~5 a 14 segundos de áudio); só alongue se pedirem explicação detalhada.\n\n"
            f"=== DNA DE FALA ===\n{dna}\n\n"
            f"=== MEMÓRIAS RECENTES SEGURAS ===\n{living_mem[:1800]}\n\n"
            f"=== INFORMAÇÕES PÚBLICAS SEGURAS DO MAGNO ===\n{safe_bio[:6000]}"
        )

        contents: list[types.Content] = []
        for h in history[-12:]:
            contents.append(types.Content(role="user", parts=[types.Part(text=h["user"])]))
            contents.append(types.Content(role="model", parts=[types.Part(text=h["model"])]))

        user_parts: list[types.Part] = [
            types.Part(
                text=(
                    f"Contato no WhatsApp: {full_name} (primeiro nome: {first_name}) | "
                    f"primeira_interacao={is_first_turn}\n"
                    "Mensagens recebidas agora:"
                )
            )
        ]

        text_snippets: list[str] = []
        for item in batch:
            if item.get("kind") == "audio" and item.get("audioBase64"):
                raw_audio = base64.b64decode(item["audioBase64"])
                raw_mime = (item.get("mimeType") or "audio/ogg").split(";")[0].strip().lower()
                # Gemini 3 Flash natively accepts WhatsApp Opus audio/ogg directly (~12x smaller & faster than WAV!)
                if raw_mime in ("audio/ogg", "audio/mpeg", "audio/mp3", "audio/wav", "audio/mp4", "audio/aac", "audio/webm"):
                    audio_bytes_for_ai = raw_audio
                    audio_mime_for_ai = raw_mime
                else:
                    audio_bytes_for_ai = any_audio_to_wav(raw_audio)
                    audio_mime_for_ai = "audio/wav"
                user_parts.append(types.Part.from_bytes(data=audio_bytes_for_ai, mime_type=audio_mime_for_ai))
                user_parts.append(types.Part(text="[Áudio de voz enviado pelo contato acima — ouça e responda diretamente]"))
            elif item.get("text"):
                text_snippets.append(item["text"])
                user_parts.append(types.Part(text=f"Texto: {item['text']}"))

        contents.append(types.Content(role="user", parts=user_parts))

        last_err: Exception | None = None
        for model_name in self.voice_service._get_model_chain():
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=sys_prompt,
                        temperature=0.7,
                        thinking_config=types.ThinkingConfig(thinking_level="MINIMAL"),
                        response_mime_type="application/json",
                        response_schema=WhatsAppDecision,
                    ),
                )
                decision = WhatsAppDecision.model_validate_json((resp.text or "").strip())
                if not decision.contact_transcript and text_snippets:
                    decision.contact_transcript = " / ".join(text_snippets)

                self.contact_histories.setdefault(jid, []).append(
                    {
                        "user": decision.contact_transcript,
                        "model": decision.reply_text if decision.should_reply_audio else "[Encerrado]",
                    }
                )
                return decision
            except Exception as exc:
                last_err = exc
                continue
        raise RuntimeError(f"Falha ao gerar decisão do WhatsApp: {last_err}")
