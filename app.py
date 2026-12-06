import base64
from contextlib import asynccontextmanager
import ctypes
import json
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tts_service import VoiceCloneService, convert_to_wav
from whatsapp_service import WhatsAppManager

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
OUTPUTS_DIR = BASE_DIR / "outputs"
OUTPUTS_DIR.mkdir(exist_ok=True)

AVATAR_PATH = BASE_DIR / "knowledge" / "avatar_magno"

service = VoiceCloneService()
wa_manager = WhatsAppManager(service)


def _set_windows_keep_awake(enable: bool) -> None:
    """Impede o Windows de suspender por ociosidade enquanto o servidor estiver rodando (a tela apaga normal)."""
    if sys.platform != "win32":
        return
    try:
        es_continuous = 0x80000000
        es_system_required = 0x00000001
        flags = (es_continuous | es_system_required) if enable else es_continuous
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _set_windows_keep_awake(True)
    wa_manager.ensure_bridge_running()
    yield
    wa_manager.stop_bridge()
    _set_windows_keep_awake(False)


app = FastAPI(title="Clone Digital do Magno", lifespan=lifespan)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ConfigUpdate(BaseModel):
    api_key: Optional[str] = None
    voice_id: Optional[str] = None
    tts_model: Optional[str] = None
    chat_model: Optional[str] = None
    tts_temperature: Optional[float] = None
    audience_mode: Optional[str] = None
    default_style: Optional[str] = None
    system_instruction: Optional[str] = None
    save_to_env: bool = True


class TextTalkRequest(BaseModel):
    text: str
    session_id: str = "default"
    mode: str = "chat"
    audience: Optional[str] = None
    pure_timbre: bool = True
    voice_id: Optional[str] = None
    style: Optional[str] = None


class DnaUpdate(BaseModel):
    speaking_dna: str


class MemoryAddRequest(BaseModel):
    fact: str


class ResetRequest(BaseModel):
    session_id: str = "default"


def _find_avatar_file() -> Path | None:
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        cand = AVATAR_PATH.with_suffix(ext)
        if cand.exists():
            return cand
    return None


def _friendly_tts_error(exc: Exception, voice_id: str) -> str:
    msg = str(exc)
    if "404" in msg and ("voice" in msg.lower() or "NOT_FOUND" in msg):
        return (
            f"A voz '{voice_id}' não foi encontrada ou não pertence ao projeto da API Key atual (erro 404). "
            "Verifique sua API Key e Voice ID em 'Configurações'."
        )
    if "401" in msg or "403" in msg or "API_KEY_INVALID" in msg:
        return "API Key inválida ou sem permissão. Verifique sua chave nas Configurações."
    if "503" in msg or "UNAVAILABLE" in msg:
        return "O modelo do Google está temporariamente sobrecarregado (503). Tente novamente em alguns segundos."
    return f"Erro ao sintetizar voz: {msg}"


@app.get("/")
def index() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/avatar")
def get_avatar() -> Response:
    found = _find_avatar_file()
    if not found:
        return Response(status_code=204)
    return FileResponse(str(found))


@app.post("/api/avatar")
async def upload_avatar(file: UploadFile = File(...)) -> JSONResponse:
    fname = (file.filename or "avatar.png").lower()
    ext = Path(fname).suffix
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        ext = ".png"
    data = await file.read()
    if len(data) < 100:
        raise HTTPException(status_code=400, detail="Imagem inválida.")
    # Remove previous extensions
    for old_ext in (".png", ".jpg", ".jpeg", ".webp"):
        old = AVATAR_PATH.with_suffix(old_ext)
        if old.exists():
            old.unlink(missing_ok=True)
    target = AVATAR_PATH.with_suffix(ext)
    target.write_bytes(data)
    return JSONResponse({"ok": True, "avatar_url": f"/api/avatar?t={int(time.time())}"})


@app.get("/api/config")
def get_config() -> JSONResponse:
    voice_status = service.check_voice_access()
    has_avatar = _find_avatar_file() is not None
    return JSONResponse(
        {
            "api_key_masked": service.mask_api_key(),
            "voice_id": service.voice_id,
            "tts_model": service.tts_model,
            "chat_model": service.chat_model,
            "tts_temperature": service.tts_temperature,
            "audience_mode": service.audience_mode,
            "default_style": service.default_style,
            "system_instruction": service.system_instruction,
            "voice_status": voice_status,
            "has_avatar": has_avatar,
            "knowledge": service.kb.summary(),
        }
    )


@app.post("/api/config")
def update_config(payload: ConfigUpdate) -> JSONResponse:
    if payload.api_key is not None and payload.api_key.strip():
        service.api_key = payload.api_key.strip()
    if payload.voice_id is not None and payload.voice_id.strip():
        service.voice_id = payload.voice_id.strip()
    if payload.tts_model is not None and payload.tts_model.strip():
        service.tts_model = payload.tts_model.strip()
    if payload.chat_model is not None and payload.chat_model.strip():
        service.chat_model = payload.chat_model.strip()
    if payload.tts_temperature is not None:
        service.tts_temperature = max(0.2, min(1.5, float(payload.tts_temperature)))
    if payload.audience_mode in ("owner", "friends", "public"):
        service.audience_mode = payload.audience_mode
    if payload.default_style is not None:
        service.default_style = payload.default_style.strip()
    if payload.system_instruction is not None and payload.system_instruction.strip():
        service.system_instruction = payload.system_instruction.strip()

    if payload.save_to_env:
        service.save_env()

    voice_status = service.check_voice_access()
    return JSONResponse(
        {
            "ok": True,
            "api_key_masked": service.mask_api_key(),
            "voice_id": service.voice_id,
            "tts_model": service.tts_model,
            "chat_model": service.chat_model,
            "tts_temperature": service.tts_temperature,
            "audience_mode": service.audience_mode,
            "default_style": service.default_style,
            "system_instruction": service.system_instruction,
            "voice_status": voice_status,
            "has_avatar": _find_avatar_file() is not None,
            "knowledge": service.kb.summary(),
        }
    )


@app.get("/api/voices")
def list_voices() -> JSONResponse:
    try:
        return JSONResponse(service.list_available_voices())
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao listar vozes: {exc}")


@app.get("/api/knowledge")
def get_knowledge() -> JSONResponse:
    return JSONResponse(service.kb.summary())


@app.post("/api/knowledge/reload")
def reload_knowledge() -> JSONResponse:
    return JSONResponse(service.kb.reload())


@app.post("/api/knowledge/dna")
def save_dna(payload: DnaUpdate) -> JSONResponse:
    service.kb.save_speaking_dna(payload.speaking_dna)
    return JSONResponse({"ok": True, "knowledge": service.kb.summary()})


@app.post("/api/knowledge/memory")
def add_memory(payload: MemoryAddRequest) -> JSONResponse:
    added = service.kb.add_living_memory(payload.fact)
    return JSONResponse({"ok": True, "added": added, "knowledge": service.kb.summary()})


@app.post("/api/knowledge/upload")
async def upload_knowledge(file: UploadFile = File(...)) -> JSONResponse:
    fname = Path(file.filename or "memoria.txt").name
    ext = Path(fname).suffix.lower()
    if ext not in (".docx", ".txt", ".md"):
        raise HTTPException(
            status_code=400,
            detail="Formato não suportado. Envie arquivos .docx, .txt ou .md.",
        )
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Arquivo vazio.")
    dest = service.kb.directory / fname
    dest.write_bytes(data)
    summary = service.kb.reload()
    return JSONResponse({"ok": True, "uploaded": fname, "knowledge": summary})


@app.post("/api/clone-voice")
async def clone_voice(
    display_name: str = Form("Clone do Magno"),
    consent_audio: UploadFile = File(...),
    source_audio: UploadFile = File(...),
) -> JSONResponse:
    try:
        consent_bytes = await consent_audio.read()
        source_bytes = await source_audio.read()
        if len(consent_bytes) < 1000 or len(source_bytes) < 1000:
            raise HTTPException(
                status_code=400,
                detail="Os áudios de consentimento e amostra parecem vazios ou curtos demais.",
            )
        consent_mime = (consent_audio.content_type or "audio/wav").split(";")[0].strip()
        source_mime = (source_audio.content_type or "audio/wav").split(";")[0].strip()
        created = service.create_cloned_voice(
            display_name=display_name,
            consent_audio=consent_bytes,
            consent_mime=consent_mime,
            source_audio=source_bytes,
            source_mime=source_mime,
        )
        return JSONResponse({"ok": True, "voice": created})
    except HTTPException:
        raise
    except Exception as exc:
        msg = str(exc)
        if "Paid Quota Tier 1" in msg or "Free Quota Tier" in msg:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Sua API Key está no plano gratuito (Free Quota Tier). O Google exige 'Paid Quota Tier 1' "
                    "para clonagem exata por áudio."
                ),
            )
        raise HTTPException(status_code=500, detail=f"Erro ao clonar voz: {msg}")


@app.post("/api/design-voice")
async def design_voice(
    display_name: str = Form("Voz Customizada PT-BR"),
    voice_prompt: str = Form(""),
    sample_audio: Optional[UploadFile] = File(None),
) -> JSONResponse:
    try:
        ref_bytes: bytes | None = None
        ref_mime: str | None = None
        if sample_audio is not None:
            data = await sample_audio.read()
            if len(data) > 500:
                ref_bytes = data
                ref_mime = (sample_audio.content_type or "audio/wav").split(";")[0].strip()

        created = service.create_prompted_voice(
            display_name=display_name,
            voice_prompt=voice_prompt,
            reference_audio=ref_bytes,
            reference_mime=ref_mime,
        )
        return JSONResponse({"ok": True, "voice": created})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao criar voz customizada: {exc}")


def _ndjson_stream_generator(
    turn,
    chat_model_used: str,
    chat_ms: int,
    saved_mem: bool,
    active_voice: str,
    use_pure: bool,
) -> Iterator[bytes]:
    yield (
        json.dumps(
            {
                "type": "meta",
                "user_transcript": turn.user_transcript,
                "reply_text": turn.reply_text,
                "speech_style": turn.speech_style,
                "learned_memory": turn.learned_memory if saved_mem else "",
                "voice_id": active_voice,
                "chat_model": chat_model_used,
                "chat_ms": chat_ms,
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    all_pcm = bytearray()
    last_mime = "audio/l16; rate=24000; channels=1"
    first_tts_ms = 0
    t_tts_start = time.perf_counter()

    try:
        for idx, pcm_slice, sample_rate, mime_type in service.stream_tts_pcm(
            reply_text=turn.reply_text,
            style=turn.speech_style,
            voice_id=active_voice,
            pure_timbre=use_pure,
        ):
            if idx == 0:
                first_tts_ms = int((time.perf_counter() - t_tts_start) * 1000)
            last_mime = mime_type
            all_pcm.extend(pcm_slice)
            yield (
                json.dumps(
                    {
                        "type": "pcm_chunk",
                        "index": idx,
                        "sample_rate": sample_rate,
                        "pcm_base64": base64.b64encode(pcm_slice).decode("ascii"),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
    except Exception as exc:
        yield (
            json.dumps(
                {
                    "type": "error",
                    "error": _friendly_tts_error(exc, active_voice),
                },
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        return

    total_tts_ms = int((time.perf_counter() - t_tts_start) * 1000)
    full_wav = convert_to_wav(bytes(all_pcm), last_mime) if all_pcm else b""
    filename = f"clone_magno_{int(time.time())}.wav"
    if full_wav:
        (OUTPUTS_DIR / filename).write_bytes(full_wav)

    yield (
        json.dumps(
            {
                "type": "done",
                "filename": filename,
                "full_audio_base64": base64.b64encode(full_wav).decode("ascii") if full_wav else "",
                "mime_type": "audio/wav",
                "timings": {
                    "chat_ms": chat_ms,
                    "first_audio_ms": chat_ms + first_tts_ms,
                    "tts_ms": total_tts_ms,
                    "total_ms": chat_ms + total_tts_ms,
                },
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")


@app.post("/api/talk-stream")
async def talk_audio_stream(
    audio: UploadFile = File(...),
    session_id: str = Form("default"),
    mode: str = Form("chat"),
    audience: Optional[str] = Form(None),
    pure_timbre: str = Form("true"),
    voice_id: Optional[str] = Form(None),
    style: Optional[str] = Form(None),
) -> StreamingResponse:
    audio_bytes = await audio.read()
    if len(audio_bytes) < 500:
        raise HTTPException(
            status_code=400,
            detail="Áudio muito curto ou vazio. Fale um pouco mais no microfone.",
        )
    audio_mime = audio.content_type or "audio/webm"
    active_voice = (voice_id or service.voice_id).strip()
    use_pure = pure_timbre.lower() in ("true", "1", "yes", "on")

    try:
        turn, chat_model_used, chat_ms, saved_mem = service.generate_reply_from_audio(
            audio_bytes=audio_bytes,
            audio_mime=audio_mime,
            session_id=session_id,
            mode=mode,
            audience=audience,
            custom_style=style,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao entender/responder o áudio: {exc}")

    return StreamingResponse(
        _ndjson_stream_generator(
            turn=turn,
            chat_model_used=chat_model_used,
            chat_ms=chat_ms,
            saved_mem=saved_mem,
            active_voice=active_voice,
            use_pure=use_pure,
        ),
        media_type="application/x-ndjson",
    )


@app.post("/api/talk-text-stream")
def talk_text_stream(payload: TextTalkRequest) -> StreamingResponse:
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Digite uma mensagem.")
    active_voice = (payload.voice_id or service.voice_id).strip()

    try:
        turn, chat_model_used, chat_ms, saved_mem = service.generate_reply_from_text(
            text=text,
            session_id=payload.session_id,
            mode=payload.mode,
            audience=payload.audience,
            custom_style=payload.style,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao gerar resposta: {exc}")

    return StreamingResponse(
        _ndjson_stream_generator(
            turn=turn,
            chat_model_used=chat_model_used,
            chat_ms=chat_ms,
            saved_mem=saved_mem,
            active_voice=active_voice,
            use_pure=payload.pure_timbre,
        ),
        media_type="application/x-ndjson",
    )


@app.post("/api/talk")
async def talk_audio(
    audio: UploadFile = File(...),
    session_id: str = Form("default"),
    mode: str = Form("chat"),
    audience: Optional[str] = Form(None),
    pure_timbre: str = Form("true"),
    voice_id: Optional[str] = Form(None),
    style: Optional[str] = Form(None),
) -> JSONResponse:
    audio_bytes = await audio.read()
    if len(audio_bytes) < 500:
        raise HTTPException(status_code=400, detail="Áudio muito curto ou vazio.")
    audio_mime = audio.content_type or "audio/webm"
    active_voice = (voice_id or service.voice_id).strip()
    use_pure = pure_timbre.lower() in ("true", "1", "yes", "on")

    turn, chat_model_used, chat_ms, saved_mem = service.generate_reply_from_audio(
        audio_bytes=audio_bytes,
        audio_mime=audio_mime,
        session_id=session_id,
        mode=mode,
        audience=audience,
        custom_style=style,
    )
    wav_bytes, out_mime, tts_ms = service.synthesize_speech(
        text=turn.reply_text,
        style=turn.speech_style,
        voice_id=active_voice,
        pure_timbre=use_pure,
    )
    filename = f"clone_magno_{int(time.time())}.wav"
    (OUTPUTS_DIR / filename).write_bytes(wav_bytes)
    return JSONResponse(
        {
            "user_transcript": turn.user_transcript,
            "reply_text": turn.reply_text,
            "speech_style": turn.speech_style,
            "learned_memory": turn.learned_memory if saved_mem else "",
            "voice_id": active_voice,
            "chat_model": chat_model_used,
            "tts_model": service.tts_model,
            "audio_base64": base64.b64encode(wav_bytes).decode("ascii"),
            "mime_type": out_mime,
            "filename": filename,
            "timings": {"chat_ms": chat_ms, "tts_ms": tts_ms, "total_ms": chat_ms + tts_ms},
        }
    )


@app.post("/api/talk-text")
def talk_text(payload: TextTalkRequest) -> JSONResponse:
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Digite uma mensagem.")
    active_voice = (payload.voice_id or service.voice_id).strip()
    turn, chat_model_used, chat_ms, saved_mem = service.generate_reply_from_text(
        text=text,
        session_id=payload.session_id,
        mode=payload.mode,
        audience=payload.audience,
        custom_style=payload.style,
    )
    wav_bytes, out_mime, tts_ms = service.synthesize_speech(
        text=turn.reply_text,
        style=turn.speech_style,
        voice_id=active_voice,
        pure_timbre=payload.pure_timbre,
    )
    filename = f"clone_magno_{int(time.time())}.wav"
    (OUTPUTS_DIR / filename).write_bytes(wav_bytes)
    return JSONResponse(
        {
            "user_transcript": turn.user_transcript,
            "reply_text": turn.reply_text,
            "speech_style": turn.speech_style,
            "learned_memory": turn.learned_memory if saved_mem else "",
            "voice_id": active_voice,
            "chat_model": chat_model_used,
            "tts_model": service.tts_model,
            "audio_base64": base64.b64encode(wav_bytes).decode("ascii"),
            "mime_type": out_mime,
            "filename": filename,
            "timings": {"chat_ms": chat_ms, "tts_ms": tts_ms, "total_ms": chat_ms + tts_ms},
        }
    )


@app.post("/api/reset")
def reset_chat(payload: ResetRequest) -> JSONResponse:
    service.reset_session(payload.session_id)
    return JSONResponse({"ok": True})


# ========= WhatsApp Integration Endpoints =========
class WhatsAppConfigPayload(BaseModel):
    enabled: Optional[bool] = None
    filter_mode: Optional[str] = None
    allowed_jids: Optional[list[str]] = None
    blocked_jids: Optional[list[str]] = None
    notify_self: Optional[bool] = None
    away_note: Optional[str] = None


class WhatsAppManualVoicePayload(BaseModel):
    jid: str
    text: str


@app.get("/api/whatsapp/status")
def wa_status() -> JSONResponse:
    return JSONResponse(wa_manager.get_status())


@app.post("/api/whatsapp/connect")
def wa_connect() -> JSONResponse:
    try:
        return JSONResponse(wa_manager.start_qr_connection())
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao iniciar conexão WhatsApp: {exc}")


@app.post("/api/whatsapp/logout")
def wa_logout() -> JSONResponse:
    return JSONResponse(wa_manager.logout())


@app.post("/api/whatsapp/config")
def wa_update_config(payload: WhatsAppConfigPayload) -> JSONResponse:
    cfg = wa_manager.save_config(payload.model_dump(exclude_none=True))
    return JSONResponse({"ok": True, "config": cfg})


@app.get("/api/whatsapp/contacts")
def wa_contacts() -> JSONResponse:
    try:
        return JSONResponse({"contacts": wa_manager.list_contacts()})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao carregar contatos: {exc}")


@app.get("/api/whatsapp/recados")
def wa_list_recados() -> JSONResponse:
    return JSONResponse({"recados": wa_manager.recados})


@app.delete("/api/whatsapp/recados")
def wa_clear_recados() -> JSONResponse:
    wa_manager.clear_recados()
    return JSONResponse({"ok": True})


@app.post("/api/whatsapp/send-voice")
def wa_send_voice(payload: WhatsAppManualVoicePayload) -> JSONResponse:
    if not payload.jid.strip() or not payload.text.strip():
        raise HTTPException(status_code=400, detail="Selecione um contato e digite o texto do áudio.")
    try:
        res = wa_manager.send_manual_voice(payload.jid.strip(), payload.text.strip())
        return JSONResponse(res)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao enviar áudio no WhatsApp: {exc}")


@app.post("/api/whatsapp/webhook")
async def wa_webhook(req: Request) -> JSONResponse:
    body: dict[str, Any] = await req.json()
    return JSONResponse(wa_manager.handle_incoming_webhook(body))


@app.post("/api/whatsapp/owner-action")
async def wa_owner_action(req: Request) -> JSONResponse:
    body: dict[str, Any] = await req.json()
    return JSONResponse(wa_manager.handle_owner_action(body))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=False)
