import base64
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

from tts_service import VoiceCloneService

BASE_DIR = Path(__file__).parent
BRIDGE_DIR = BASE_DIR / "whatsapp_bridge"
KNOWLEDGE_DIR = BASE_DIR / "knowledge"
KNOWLEDGE_DIR.mkdir(exist_ok=True)

WA_CONFIG_PATH = KNOWLEDGE_DIR / "whatsapp_config.json"
WA_RECADOS_PATH = KNOWLEDGE_DIR / "whatsapp_recados.json"
BRIDGE_BASE_URL = "http://127.0.0.1:8001"


class WhatsAppDecision(BaseModel):
    contact_transcript: str = Field(
        description="O que o contato disse (se enviou áudio, transcreva fielmente em português)."
    )
    should_reply_audio: bool = Field(
        description=(
            "True quando devemos enviar resposta em áudio (saudação inicial, resposta a pergunta ou confirmação do recado). "
            "False APENAS quando o contato já deixou o recado antes e mandou só um agradecimento final curto ('valeu', 'obrigado', 'ok', '👍') para não gerar loop."
        )
    )
    reply_text: str = Field(
        description=(
            "Fala natural em português carioca (2 a 3 frases curtas, estilo áudio real de WhatsApp, sem markdown e sem emojis) "
            "se apresentando como o clone digital do Magno, avisando que vai avisar ao Magno e convidando a deixar recado (ou confirmando o recado anotado)."
        )
    )
    has_recado: bool = Field(
        description="True se o contato deixou um recado, pedido, assunto específico ou informação importante para avisar ao Magno."
    )
    recado_summary: str = Field(
        default="",
        description="Resumo claro e direto do recado/assunto deixado para o Magno (vazio se a pessoa só disse 'oi'/'tudo bem' ainda sem dizer o assunto).",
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
        self.pending_batches: dict[str, list[dict[str, Any]]] = {}
        self.debounce_timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()
        self._spawn_lock = threading.Lock()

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
                reply_msg = "🟢 *Clone Reativado!* Já estou atendendo seus contatos novamente."
            elif cmd == "#status":
                ativos = sum(1 for exp in self.human_takeover_until.values() if exp > time.time())
                estado = "🟢 ATIVO" if self.config.get("enabled") else "⏸️ PAUSADO"
                reply_msg = (
                    f"📊 *Status do seu Clone Digital*\n"
                    f"• Atendimento: {estado}\n"
                    f"• Conversas assumidas por você: {ativos}\n"
                    f"• Recados anotados: {len(self.recados)}"
                )
            if reply_msg and me_jid:
                try:
                    self._bridge_request("POST", "/send-text", {"jid": me_jid, "text": reply_msg}, timeout=10.0)
                except Exception:
                    pass
            return {"ok": True, "command": cmd}

        if action == "takeover" and target_jid:
            # Cancel any pending 4s debounce audio for this contact immediately!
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
            return {"ok": True, "released": target_jid}

        return {"ok": False}

    # --------- Incoming Webhook & Auto-Attendant ---------
    def _is_contact_allowed(self, jid: str, phone: str) -> bool:
        if not self.config.get("enabled", False):
            return False

        norm_jid = jid.strip()
        # Check if Magno manually took over this chat from his phone!
        takeover_exp = self.human_takeover_until.get(norm_jid, 0.0)
        if takeover_exp > time.time():
            return False
        blocked = set(self.config.get("blocked_jids", []))
        if norm_jid in blocked or (phone and any(phone in b for b in blocked)):
            return False

        mode = self.config.get("filter_mode", "all_private")
        if mode == "allowlist":
            allowed = set(self.config.get("allowed_jids", []))
            return norm_jid in allowed or (phone and any(phone in a for a in allowed))
        return True

    def handle_incoming_webhook(self, event: dict[str, Any]) -> dict[str, Any]:
        jid = event.get("jid", "")
        phone = event.get("phone", "")
        if not jid or not self._is_contact_allowed(jid, phone):
            return {"queued": False, "reason": "disabled_or_filtered"}

        with self._lock:
            self.pending_batches.setdefault(jid, []).append(event)
            old_timer = self.debounce_timers.pop(jid, None)
            if old_timer:
                old_timer.cancel()
            # Wait 4.0s to group consecutive short WhatsApp messages into a single natural voice reply
            timer = threading.Timer(4.0, self._process_contact_batch, args=(jid,))
            timer.daemon = True
            self.debounce_timers[jid] = timer
            timer.start()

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
            batch = self.pending_batches.pop(jid, [])
            self.debounce_timers.pop(jid, None)

        if not batch:
            return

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

        try:
            decision = self._generate_whatsapp_decision(jid, spoken_first_name, contact_label, batch)
        except Exception as exc:
            print(f"[WhatsAppManager] Erro IA para {jid}: {exc}")
            return

        # 1. Send voice note FIRST to the contact so nothing delays the audio reply!
        if decision.should_reply_audio and decision.reply_text.strip():
            try:
                wav_bytes, _, _ = self.voice_service.synthesize_speech(
                    text=decision.reply_text,
                    pure_timbre=True,
                )
                ogg_bytes = wav_to_whatsapp_ogg(wav_bytes)
                self._bridge_request(
                    "POST",
                    "/send-voice",
                    {
                        "jid": jid,
                        "oggBase64": base64.b64encode(ogg_bytes).decode("ascii"),
                    },
                    timeout=45.0,
                )
            except Exception as exc:
                print(f"[WhatsAppManager] Erro ao enviar áudio PTT para {jid}: {exc}")

        # 2. Save recado / contact ping and send summary note to Magno's own chat
        contact_name = contact_label
        if decision.has_recado and decision.recado_summary.strip():
            recado_item = {
                "id": f"rec_{int(time.time()*1000)}",
                "timestamp": datetime.now().strftime("%d/%m/%Y %H:%M"),
                "jid": jid,
                "phone": phone,
                "contact_name": contact_name,
                "summary": decision.recado_summary.strip(),
                "transcript": decision.contact_transcript.strip(),
                "clone_reply": decision.reply_text.strip(),
            }
            self.recados.insert(0, recado_item)
            self._save_recados()
            self._notify_magno_self(recado_item)
        elif len(self.contact_histories.get(jid, [])) == 1:
            ping_item = {
                "id": f"rec_{int(time.time()*1000)}",
                "timestamp": datetime.now().strftime("%d/%m/%Y %H:%M"),
                "jid": jid,
                "phone": phone,
                "contact_name": contact_name,
                "summary": f"{contact_name} entrou em contato no WhatsApp.",
                "transcript": decision.contact_transcript.strip(),
                "clone_reply": decision.reply_text.strip(),
            }
            self.recados.insert(0, ping_item)
            self._save_recados()
            self._notify_magno_self(ping_item, is_initial_ping=True)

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
        client = self.voice_service._make_client()
        history = self.contact_histories.get(jid, [])
        is_first_turn = len(history) == 0

        dna = self.voice_service.kb.get_speaking_dna()
        safe_bio = self.voice_service.kb.get_context(audience="public")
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
            "sem gírias paulistas ('meu', 'daora'), sem markdown, sem asteriscos e sem emojis no `reply_text` (pois será falado em áudio!).\n"
            f"3) Contexto atual do Magno: {away_note}\n"
            f"4) {name_hint}\n"
            "5) Se for a PRIMEIRA mensagem dessa conversa (`primeira_interacao=True`), você DEVE incluir estes 4 pontos de forma fluida e cordial:\n"
            "   (a) cumprimentar falando o nome da pessoa (se disponível);\n"
            "   (b) dizer cordialmente quem é ('aqui é o clone digital do Magno');\n"
            "   (c) dizer que vai falar/avisar ao Magno que ela entrou em contato;\n"
            "   (d) dizer que, se ela quiser adiantar o assunto, pode deixar a mensagem ou recado com você por aqui mesmo (em texto ou áudio) — "
            "e se ela JÁ tiver dito o assunto nessa primeira mensagem, confirme que já anotou e se quiser acrescentar algo é só falar!\n"
            "6) Se nas mensagens seguintes a pessoa deixar um recado ou assunto: confirme cordialmente pelo nome que anotou tudo "
            "e que vai passar pro Magno, preenchendo `has_recado=True` e `recado_summary`.\n"
            "7) Se a pessoa já deixou o recado antes e agora mandou apenas um encerramento curto ('valeu', 'obrigado', 'beleza', 'ok'), "
            "defina `should_reply_audio=False` para não ficar mandando áudios repetitivos!\n"
            "8) Mantenha o `reply_text` curto e agradável (2 a 3 frases, ~8 a 15 segundos de áudio).\n\n"
            f"=== DNA DE FALA ===\n{dna}\n\n"
            f"=== INFORMAÇÕES PÚBLICAS SEGURAS DO MAGNO ===\n{safe_bio[:8000]}"
        )

        contents: list[types.Content] = []
        for h in history[-6:]:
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
                wav_in = any_audio_to_wav(raw_audio)
                user_parts.append(types.Part.from_bytes(data=wav_in, mime_type="audio/wav"))
                user_parts.append(types.Part(text="[Áudio de voz enviado pelo contato acima]"))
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
