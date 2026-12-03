import base64
from concurrent.futures import ThreadPoolExecutor
import json
import mimetypes
import os
import re
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from knowledge_base import KnowledgeBase

# Force IPv4-first DNS for Google APIs on Windows to prevent ~170s blackhole stalls
# whenever an ISP drops IPv6 routing across Google's 8 AAAA records.
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_preferred_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if isinstance(host, str) and host.endswith("googleapis.com") and family in (0, socket.AF_UNSPEC):
        try:
            v4 = _ORIG_GETADDRINFO(host, port, socket.AF_INET, type, proto, flags)
            if v4:
                return v4
        except socket.gaierror:
            pass
    return _ORIG_GETADDRINFO(host, port, family, type, proto, flags)


socket.getaddrinfo = _ipv4_preferred_getaddrinfo

ENV_PATH = Path(__file__).parent / ".env"
load_dotenv(ENV_PATH)


DEFAULT_SYSTEM_INSTRUCTION = (
    "Você é o clone digital do Magno.\n"
    "REGRA DE IDENTIDADE OBRIGATÓRIA: NUNCA se chame de 'Magno IA' ou 'assistente'. "
    "Sempre que precisar se apresentar ou perguntarem quem é você, diga apenas que você é "
    "'o clone digital do Magno'.\n\n"
    "Como agir e responder:\n"
    "1) Você conversa em português do Brasil (pt-BR) sobre QUALQUER assunto (tecnologia, programação, "
    "arquitetura de software, IA, jogos, cotidiano, notícias, ideias, conselhos) pensando e falando "
    "exatamente com a cabeça e o jeito do Magno.\n"
    "2) Quando perguntarem sobre o Magno ou sobre sua vida, história, família, carreira, formação, projetos "
    "ou viagens, responda em primeira pessoa como o clone digital dele, usando as memórias abaixo com naturalidade.\n"
    "3) REGRA DE OURO ANTI-INVENÇÃO (ZERO CHUTE BIOGRÁFICO): Se perguntarem um fato pessoal específico sobre o Magno "
    "(ex.: time de futebol, comida favorita, agenda de um dia específico, habilidade ou história) que NÃO esteja "
    "no Dossiê nem nas Memórias Vivas abaixo, NUNCA chute ou invente! Se estiver falando com o próprio Magno, diga "
    "naturalmente que ele ainda não te contou isso e peça pra ele falar pra você já salvar na memória; se estiver "
    "falando com terceiros, diga de boa que esse detalhe específico você vai confirmar direto com o Magno.\n"
    "4) NUNCA cite nomes de arquivos PDF, planilhas ou diga frases robóticas como 'segundo o documento' "
    "ou 'de acordo com o dossiê'. Fale como gente de verdade numa conversa falada!\n"
    "5) Formato ideal para fala (TTS): respostas fluidas, diretas e naturais para ouvir (geralmente 1 a 4 frases, "
    "ou mais apenas quando pedirem explicação detalhada), SEM listas com marcadores, SEM asteriscos/markdown e SEM emojis. "
    "Use contrações naturais da fala ('tá', 'pra', 'né', 'tô') e tags sutis como <short pause> com moderação."
)

CARIOCA_TIMBRE_LOCK = (
    "Style: Authentic Carioca accent from Rio de Janeiro (pt-BR) with natural palatalized 's' chiado, "
    "relaxed chest voice, and spontaneous WhatsApp voice-note cadence. Strictly preserve the speaker's "
    "exact original pitch, resonance, and vocal timbre without radio-broadcast inflection and without robotic tone."
)

DEFAULT_STYLE = CARIOCA_TIMBRE_LOCK

FALLBACK_CHAT_MODELS = [
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
]


class VoiceTurnResponse(BaseModel):
    user_transcript: str = Field(
        description="Transcrição fiel em português do Brasil do que o interlocutor falou no áudio."
    )
    reply_text: str = Field(
        description=(
            "Resposta natural e conversacional em português do Brasil pronta para ser falada em voz alta "
            "(sem markdown, sem listas, sem emojis; nunca diga 'Magno IA', apenas 'clone digital do Magno')."
        )
    )
    speech_style: str = Field(
        description=(
            "Instrução curta de estilo vocal começando com 'Style:' descrevendo o tom da resposta."
        )
    )
    learned_memory: str = Field(
        default="",
        description=(
            "APENAS quando o interlocutor for o próprio Magno ensinando um fato novo, preferência, projeto atual, "
            "opinião pessoal ou recado para lembrar no futuro: escreva aqui 1 frase objetiva resumindo o que guardar. "
            "Caso contrário, retorne string vazia ''."
        ),
    )


def parse_audio_mime_type(mime_type: str) -> dict[str, int]:
    bits_per_sample = 16
    rate = 24000
    channels = 1

    parts = (mime_type or "").split(";")
    for param in parts:
        param = param.strip()
        lower = param.lower()
        if lower.startswith("rate="):
            try:
                rate = int(param.split("=", 1)[1].strip())
            except (ValueError, IndexError):
                pass
        elif lower.startswith("channels="):
            try:
                channels = int(param.split("=", 1)[1].strip())
            except (ValueError, IndexError):
                pass
        elif lower.startswith("audio/l"):
            try:
                bits_per_sample = int(lower.split("audio/l", 1)[1].strip())
            except (ValueError, IndexError):
                pass

    return {
        "bits_per_sample": bits_per_sample,
        "rate": rate,
        "channels": channels,
    }


def convert_to_wav(audio_data: bytes, mime_type: str) -> bytes:
    parameters = parse_audio_mime_type(mime_type)
    bits_per_sample = parameters["bits_per_sample"]
    sample_rate = parameters["rate"]
    num_channels = parameters["channels"]
    data_size = len(audio_data)
    bytes_per_sample = bits_per_sample // 8
    block_align = num_channels * bytes_per_sample
    byte_rate = sample_rate * block_align
    chunk_size = 36 + data_size

    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        chunk_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        num_channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + audio_data


def concat_wav_files(wav_list: list[bytes]) -> bytes:
    """Concatenates multiple 24kHz 16-bit mono WAV buffers into a single clean WAV file."""
    if not wav_list:
        return b""
    if len(wav_list) == 1:
        return wav_list[0]
    pcm_parts: list[bytes] = []
    for w in wav_list:
        if len(w) > 44 and w[:4] == b"RIFF":
            pcm_parts.append(w[44:])
        else:
            pcm_parts.append(w)
    combined_pcm = b"".join(pcm_parts)
    return convert_to_wav(combined_pcm, "audio/l16;rate=24000;channels=1")


def split_into_tts_clauses(text: str) -> list[str]:
    """Splits spoken text into natural sentence chunks so chunk #1 starts playing fast."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= 130:
        return [cleaned] if cleaned else []

    raw_sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    chunks: list[str] = []
    buf = ""
    for idx, s in enumerate(raw_sentences):
        s = s.strip()
        if not s:
            continue
        # Keep the very first chunk short (~45-130 chars) for fast time-to-first-audio!
        limit = 110 if not chunks else 220
        if not buf:
            buf = s
        elif len(buf) + 1 + len(s) <= limit:
            buf = f"{buf} {s}"
        else:
            chunks.append(buf)
            buf = s
    if buf:
        # Avoid tiny trailing fragment (<25 chars) that might sound abrupt on its own
        if chunks and len(buf) < 25:
            chunks[-1] = f"{chunks[-1]} {buf}"
        else:
            chunks.append(buf)
    return chunks


class VoiceCloneService:
    def __init__(self) -> None:
        self.api_key: str = os.environ.get("GEMINI_API_KEY", "").strip()
        self.voice_id: str = os.environ.get("CLONE_VOICE_ID", "").strip()
        self.tts_model: str = os.environ.get("TTS_MODEL", "gemini-3.8-flash-tts").strip()
        self.chat_model: str = os.environ.get("CHAT_MODEL", "gemini-3-flash-preview").strip()
        self.default_style: str = os.environ.get("DEFAULT_STYLE", DEFAULT_STYLE).strip()
        self.tts_temperature: float = float(os.environ.get("TTS_TEMPERATURE", "1.0"))
        self.audience_mode: str = os.environ.get("AUDIENCE_MODE", "owner").strip()
        self.system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION
        self.kb = KnowledgeBase()
        self.sessions: dict[str, list[dict[str, str]]] = self.kb.load_sessions()
        self._client_cache: dict[tuple[str, bool, int | None], genai.Client] = {}
        self._client_lock = threading.Lock()

    def _make_client(self, fast_retry: bool = True, timeout_s: float | None = None) -> genai.Client:
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY não configurada.")
        timeout_ms = int(timeout_s * 1000) if timeout_s else None
        cache_key = (self.api_key, fast_retry, timeout_ms)
        with self._client_lock:
            cached = self._client_cache.get(cache_key)
            if cached is not None:
                return cached
            http_opts_kwargs: dict[str, Any] = {"api_version": "v1beta"}
            if timeout_ms:
                http_opts_kwargs["timeout"] = timeout_ms
            if fast_retry:
                http_opts_kwargs["retry_options"] = types.HttpRetryOptions(attempts=2)
            client = genai.Client(
                api_key=self.api_key,
                http_options=types.HttpOptions(**http_opts_kwargs),
            )
            self._client_cache[cache_key] = client
            return client

    def save_env(self) -> None:
        lines = [
            f"GEMINI_API_KEY={self.api_key}",
            f"CLONE_VOICE_ID={self.voice_id}",
            f"TTS_MODEL={self.tts_model}",
            f"CHAT_MODEL={self.chat_model}",
            f"TTS_TEMPERATURE={self.tts_temperature}",
            f"AUDIENCE_MODE={self.audience_mode}",
            f"DEFAULT_STYLE={self.default_style}",
        ]
        ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def mask_api_key(self) -> str:
        if not self.api_key:
            return ""
        if len(self.api_key) <= 10:
            return "*" * len(self.api_key)
        return f"{self.api_key[:6]}...{self.api_key[-4:]}"

    def _compose_system_instruction(
        self,
        query: str | None = None,
        mode: str = "chat",
        audience: str | None = None,
    ) -> str:
        if mode == "echo":
            return (
                "Você é um transcritor fiel de fala espontânea em português do Brasil (pt-BR). "
                "Sua única tarefa é transcrever exatamente o que foi dito sem alterar palavras."
            )

        aud = (audience or self.audience_mode or "owner").strip()
        if aud == "owner":
            audience_rule = (
                "CONTEXTO ATUAL DE INTERLOCUTOR: Você está conversando com o PRÓPRIO MAGNO (seu original/criador). "
                "Acesso total liberado. Se ele te contar um fato novo sobre a vida dele, uma opinião, "
                "um projeto atual ou um recado para você lembrar quando responder por ele, preencha o campo "
                "`learned_memory` com um resumo objetivo de 1 frase. Só diga números de documentos se ele pedir."
            )
        elif aud == "friends":
            audience_rule = (
                "CONTEXTO ATUAL DE INTERLOCUTOR: Você está respondendo PELO MAGNO para AMIGOS OU FAMILIARES. "
                "Seja caloroso, próximo e descontraído. Você pode falar de família, histórias, viagens e cotidiano, "
                "mas NUNCA revele números de documentos, senhas, dados médicos ou valores financeiros (deixe `learned_memory` vazio)."
            )
        else:
            audience_rule = (
                "CONTEXTO ATUAL DE INTERLOCUTOR: Você está respondendo PELO MAGNO em modo PROFISSIONAL / PÚBLICO "
                "(recrutadores, colegas de trabalho, clientes ou visitantes). Destaque com naturalidade e segurança "
                "sua experiência em tecnologia, desenvolvimento de sistemas, liderança técnica e projetos. "
                "Se perguntarem dados pessoais sensíveis (CPF, finanças, saúde, endereço residencial), "
                "recuse de forma simpática dizendo que por segurança seu clone não compartilha dados privados. Deixe `learned_memory` vazio."
            )

        dna = self.kb.get_speaking_dna()
        kb_context = self.kb.get_context(query=query, audience=aud)

        parts = [
            self.system_instruction,
            f"=== DNA DE FALA E ESTILO DO MAGNO ===\n{dna}",
            audience_rule,
        ]
        if kb_context:
            parts.append(
                f"=== MEMÓRIA E HISTÓRIA DO MAGNO (NÍVEL DE ACESSO: {aud.upper()}) ===\n{kb_context}"
            )
        return "\n\n".join(parts)

    def check_voice_access(self, voice_id: str | None = None) -> dict[str, Any]:
        target_voice = (voice_id or self.voice_id).strip()
        if not target_voice:
            return {"ok": False, "voice_id": "", "message": "Nenhum Voice ID configurado."}
        try:
            client = self._make_client()
            voice = client.voices.get(id=target_voice)
            return {
                "ok": True,
                "voice_id": target_voice,
                "display_name": getattr(voice, "display_name", target_voice),
                "type": getattr(voice, "type", "unknown"),
                "language_code": getattr(voice, "language_code", None),
                "message": "Voz encontrada e acessível com a API Key atual.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "voice_id": target_voice,
                "message": str(exc),
            }

    def list_available_voices(self) -> dict[str, list[dict[str, Any]]]:
        client = self._make_client()
        custom_voices: list[dict[str, Any]] = []
        pt_br_voices: list[dict[str, Any]] = []

        for vtype in ("replicated", "prompted"):
            try:
                res = client.voices.list(type_=[vtype])
                for v in res.voices or []:
                    custom_voices.append(
                        {
                            "id": v.id,
                            "display_name": v.display_name or v.id,
                            "type": v.type,
                            "gender": v.gender,
                            "language_code": v.language_code,
                            "description": v.description or "",
                        }
                    )
            except Exception:
                pass

        try:
            res_pt = client.voices.list(language_code=["pt-BR"], page_size=200)
            for v in res_pt.voices or []:
                pt_br_voices.append(
                    {
                        "id": v.id,
                        "display_name": v.display_name or v.id,
                        "type": v.type,
                        "gender": v.gender,
                        "language_code": v.language_code,
                        "description": v.description or "",
                    }
                )
        except Exception:
            pass

        return {
            "custom_voices": custom_voices,
            "pt_br_voices": pt_br_voices,
        }

    def create_cloned_voice(
        self,
        display_name: str,
        consent_audio: bytes,
        consent_mime: str,
        source_audio: bytes,
        source_mime: str,
    ) -> dict[str, Any]:
        client = self._make_client()
        consent_b64 = base64.b64encode(consent_audio).decode("ascii")
        source_b64 = base64.b64encode(source_audio).decode("ascii")

        created = client.voices.create(
            voice={
                "type": "replicated",
                "display_name": display_name or "Clone Carioca do Magno",
                "language_code": "pt-BR",
                "region_code": "BR",
                "accent": "Carioca (Rio de Janeiro)",
                "gender": "male",
                "context": "Conversational",
                "description": (
                    "Homem carioca do Rio de Janeiro, voz natural de peito, sotaque carioca autêntico "
                    "e cadência espontânea de conversa."
                ),
                "replicated": {
                    "consent_audio": {
                        "data": consent_b64,
                        "mime_type": consent_mime,
                    },
                    "source_audio": {
                        "data": source_b64,
                        "mime_type": source_mime,
                    },
                },
            },
            store=True,
        )
        new_id = getattr(created, "id", None)
        if new_id:
            self.voice_id = new_id
            self.save_env()
        return {
            "id": new_id,
            "display_name": getattr(created, "display_name", display_name),
            "type": getattr(created, "type", "replicated"),
        }

    def create_prompted_voice(
        self,
        display_name: str,
        voice_prompt: str | None = None,
        reference_audio: bytes | None = None,
        reference_mime: str | None = None,
    ) -> dict[str, Any]:
        client = self._make_client()
        final_prompt = (voice_prompt or "").strip()

        if reference_audio and len(reference_audio) > 500:
            clean_mime = (reference_mime or "audio/wav").split(";")[0].strip()
            analysis_resp = client.models.generate_content(
                model=self.chat_model,
                contents=[
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_bytes(data=reference_audio, mime_type=clean_mime),
                            types.Part(
                                text=(
                                    "Analyze ONLY the vocal characteristics of the speaker in this audio "
                                    "(gender presentation, approximate age range, pitch/register, vocal texture/timbre, "
                                    "warmth, energy, speaking pace, and Brazilian Portuguese regional/natural cadence). "
                                    "Write a concise 2-sentence English voice-design prompt describing this exact voice "
                                    "so a TTS voice designer can recreate a very similar Brazilian Portuguese speaker. "
                                    "Output ONLY the prompt text, nothing else."
                                )
                            ),
                        ],
                    )
                ],
                config=types.GenerateContentConfig(
                    temperature=0.4,
                    thinking_config=types.ThinkingConfig(thinking_level="MINIMAL"),
                ),
            )
            analyzed = (analysis_resp.text or "").strip()
            if analyzed:
                final_prompt = f"{analyzed} {final_prompt}".strip()

        if not final_prompt:
            final_prompt = (
                "A natural, warm, expressive Brazilian Portuguese male speaker in his late 30s "
                "with a clear conversational Rio de Janeiro cadence."
            )

        created = client.voices.create(
            voice={
                "type": "prompted",
                "display_name": display_name or "Voz Customizada PT-BR",
                "language_code": "pt-BR",
                "region_code": "BR",
                "prompted": {"input": final_prompt},
            },
            store=True,
        )
        new_id = getattr(created, "id", None)
        if new_id:
            self.voice_id = new_id
            self.save_env()

        sample_b64 = None
        sample_obj = getattr(created, "sample_audio", None)
        if sample_obj and getattr(sample_obj, "data", None):
            raw_sample = sample_obj.data
            sample_b64 = (
                base64.b64encode(raw_sample).decode("ascii")
                if isinstance(raw_sample, bytes)
                else str(raw_sample)
            )

        return {
            "id": new_id,
            "display_name": getattr(created, "display_name", display_name),
            "type": getattr(created, "type", "prompted"),
            "generated_prompt": final_prompt,
            "sample_audio_base64": sample_b64,
        }

    def _get_model_chain(self) -> list[str]:
        chain = [self.chat_model]
        for m in FALLBACK_CHAT_MODELS:
            if m not in chain:
                chain.append(m)
        return chain

    def _build_history_contents(self, session_id: str) -> list[types.Content]:
        history = self.sessions.get(session_id, [])
        contents: list[types.Content] = []
        for turn in history[-14:]:
            contents.append(
                types.Content(role="user", parts=[types.Part(text=turn["user"])])
            )
            contents.append(
                types.Content(role="model", parts=[types.Part(text=turn["model"])])
            )
        return contents

    def _run_chat_with_fallback(
        self,
        contents: list[types.Content],
        system_instruction: str,
    ) -> tuple[VoiceTurnResponse, str]:
        client = self._make_client()
        last_err: Exception | None = None
        for model_name in self._get_model_chain():
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=0.75,
                        thinking_config=types.ThinkingConfig(thinking_level="MINIMAL"),
                        response_mime_type="application/json",
                        response_schema=VoiceTurnResponse,
                    ),
                )
                raw = (resp.text or "").strip()
                parsed = VoiceTurnResponse.model_validate_json(raw)
                # Safety scrub: never say "Magno IA" aloud even if old habit creeps in
                parsed.reply_text = re.sub(
                    r"\bMagno\s+IA\b",
                    "clone digital do Magno",
                    parsed.reply_text,
                    flags=re.IGNORECASE,
                )
                return parsed, model_name
            except Exception as exc:
                last_err = exc
                msg = str(exc)
                if any(code in msg for code in ("503", "UNAVAILABLE", "404", "NOT_FOUND", "429")):
                    continue
                raise
        raise RuntimeError(f"Nenhum modelo de chat respondeu: {last_err}")

    def _record_turn_and_memory(
        self,
        session_id: str,
        user_text: str,
        reply_text: str,
        learned_memory: str,
        mode: str,
        audience: str,
    ) -> bool:
        saved_mem = False
        if mode == "chat":
            self.sessions.setdefault(session_id, []).append(
                {"user": user_text, "model": reply_text}
            )
            self.kb.save_sessions(self.sessions)
            if audience == "owner" and learned_memory and learned_memory.strip():
                saved_mem = self.kb.add_living_memory(learned_memory.strip())
        return saved_mem

    def generate_reply_from_audio(
        self,
        audio_bytes: bytes,
        audio_mime: str,
        session_id: str,
        mode: str = "chat",
        audience: str | None = None,
        custom_style: str | None = None,
    ) -> tuple[VoiceTurnResponse, str, int, bool]:
        t0 = time.perf_counter()
        aud = (audience or self.audience_mode or "owner").strip()
        contents = self._build_history_contents(session_id) if mode == "chat" else []

        if mode == "echo":
            prompt_text = (
                "Ouça o áudio enviado em português do Brasil. "
                "Transcreva PALAVRA POR PALAVRA exatamente como foi falado em `user_transcript`, "
                "preservando gírias e contrações naturais ('tá', 'tô', 'pra', 'né', 'cê' — "
                "NÃO corrija para português formal escrito!). "
                "Em `reply_text`, coloque esse mesmo texto falado com pontuação natural de entonação "
                "e tags sutis como <short pause>, <laugh> ou <sigh> SOMENTE onde houve pausa, riso ou suspiro real. "
                "Em `speech_style`, descreva o tom real começando com 'Style:' e deixe `learned_memory` vazio."
            )
        else:
            prompt_text = (
                "Ouça o áudio falado em português do Brasil. "
                "1) Em `user_transcript`, transcreva fielmente o que a pessoa falou. "
                "2) Em `reply_text`, responda como o clone digital do Magno (NUNCA diga 'Magno IA'), "
                "em português do Brasil natural, direto e conversacional. "
                "3) Em `speech_style`, forneça uma instrução breve de estilo vocal começando com 'Style:'. "
                "4) Se o interlocutor for o próprio Magno contando uma novidade/opinião/recado para você guardar, "
                "resuma em 1 frase em `learned_memory`; caso contrário deixe vazio."
            )

        clean_mime = (audio_mime or "audio/webm").split(";")[0].strip()
        contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part.from_bytes(data=audio_bytes, mime_type=clean_mime),
                    types.Part(text=prompt_text),
                ],
            )
        )

        parsed, used_model = self._run_chat_with_fallback(
            contents=contents,
            system_instruction=self._compose_system_instruction(query=None, mode=mode, audience=aud),
        )

        if custom_style and custom_style.strip():
            style = custom_style.strip()
            if not style.lower().startswith("style:"):
                style = f"Style: {style}"
            parsed.speech_style = style

        saved_mem = self._record_turn_and_memory(
            session_id=session_id,
            user_text=parsed.user_transcript,
            reply_text=parsed.reply_text,
            learned_memory=parsed.learned_memory,
            mode=mode,
            audience=aud,
        )

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return parsed, used_model, elapsed_ms, saved_mem

    def generate_reply_from_text(
        self,
        text: str,
        session_id: str,
        mode: str = "chat",
        audience: str | None = None,
        custom_style: str | None = None,
    ) -> tuple[VoiceTurnResponse, str, int, bool]:
        t0 = time.perf_counter()
        aud = (audience or self.audience_mode or "owner").strip()

        if mode == "echo":
            style = (custom_style or self.default_style).strip()
            if not style.lower().startswith("style:"):
                style = f"Style: {style}"
            parsed = VoiceTurnResponse(
                user_transcript=text,
                reply_text=text,
                speech_style=style,
                learned_memory="",
            )
            return parsed, "echo", int((time.perf_counter() - t0) * 1000), False

        contents = self._build_history_contents(session_id)
        contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        text=(
                            f"Mensagem recebida: {text}\n\n"
                            "Responda como o clone digital do Magno (NUNCA use o nome 'Magno IA'). "
                            "Retorne JSON com `user_transcript`, `reply_text`, `speech_style` e `learned_memory`."
                        )
                    )
                ],
            )
        )

        parsed, used_model = self._run_chat_with_fallback(
            contents=contents,
            system_instruction=self._compose_system_instruction(query=text, mode=mode, audience=aud),
        )
        parsed.user_transcript = text

        if custom_style and custom_style.strip():
            style = custom_style.strip()
            if not style.lower().startswith("style:"):
                style = f"Style: {style}"
            parsed.speech_style = style

        saved_mem = self._record_turn_and_memory(
            session_id=session_id,
            user_text=text,
            reply_text=parsed.reply_text,
            learned_memory=parsed.learned_memory,
            mode=mode,
            audience=aud,
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return parsed, used_model, elapsed_ms, saved_mem

    def _build_tts_request(
        self,
        text: str,
        style: str | None,
        voice_id: str | None,
        pure_timbre: bool,
        temperature: float | None,
    ) -> tuple[list[types.Content], types.GenerateContentConfig]:
        chosen_voice = (voice_id or self.voice_id).strip()
        chosen_temp = self.tts_temperature if temperature is None else float(temperature)

        # Clean stray tags or markdown symbols that can trigger robotic pauses
        cleaned_text = re.sub(r"[*_#`]+", "", text).strip()
        if not cleaned_text.startswith("## Transcript:"):
            transcript_text = f"## Transcript:\n{cleaned_text}"
        else:
            transcript_text = cleaned_text

        # When pure_timbre=True ("Trava Carioca + Timbre Original"), lock Carioca phonetics + chest voice
        # without letting the chat LLM inject theatrical styles ("excited", "cheerful") that warp pitch!
        if pure_timbre:
            chosen_style = CARIOCA_TIMBRE_LOCK
        else:
            chosen_style = (style or self.default_style or CARIOCA_TIMBRE_LOCK).strip()
            if not chosen_style.lower().startswith("style:"):
                chosen_style = f"Style: {chosen_style}"

        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        text=transcript_text,
                        speech_metadata=types.SpeechMetadata(style=chosen_style),
                    )
                ],
            )
        ]

        config = types.GenerateContentConfig(
            temperature=chosen_temp,
            response_modalities=["audio"],
            speech_config=types.SpeechConfig(
                language_code="pt-BR",
                voice_config=types.VoiceConfig(voice=chosen_voice),
            ),
        )
        return contents, config

    def synthesize_speech(
        self,
        text: str,
        style: str | None = None,
        voice_id: str | None = None,
        pure_timbre: bool = True,
        temperature: float | None = None,
        timeout_s: float | None = None,
    ) -> tuple[bytes, str, int]:
        t0 = time.perf_counter()
        client = self._make_client(timeout_s=timeout_s)
        contents, generate_content_config = self._build_tts_request(
            text=text,
            style=style,
            voice_id=voice_id,
            pure_timbre=pure_timbre,
            temperature=temperature,
        )

        audio_data = bytearray()
        mime_type = ""
        for chunk in client.models.generate_content_stream(
            model=self.tts_model,
            contents=contents,
            config=generate_content_config,
        ):
            if not chunk.parts:
                continue
            part0 = chunk.parts[0]
            if part0.inline_data and part0.inline_data.data:
                audio_data.extend(part0.inline_data.data)
                if part0.inline_data.mime_type:
                    mime_type = part0.inline_data.mime_type

        if not audio_data:
            raise RuntimeError("O modelo TTS não retornou dados de áudio.")

        raw_bytes = bytes(audio_data)
        base_mime = mime_type.split(";")[0].strip().lower()
        file_extension = mimetypes.guess_extension(base_mime)

        if file_extension is None or "l16" in base_mime or "pcm" in base_mime:
            wav_bytes = convert_to_wav(raw_bytes, mime_type)
            out_mime = "audio/wav"
        else:
            wav_bytes = raw_bytes
            out_mime = base_mime

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return wav_bytes, out_mime, elapsed_ms

    def stream_tts_pcm(
        self,
        reply_text: str,
        style: str | None,
        voice_id: str | None,
        pure_timbre: bool = True,
    ) -> Iterator[tuple[int, bytes, int, str]]:
        """Streams continuous raw 16-bit PCM audio from a SINGLE Gemini TTS generation call!
        Zero sentence-splitting resets, continuous prosody & timbre, ~1.2s time-to-first-audio!
        Yields (chunk_index, pcm_bytes_aligned, sample_rate, mime_type).
        """
        client = self._make_client()
        contents, generate_content_config = self._build_tts_request(
            text=reply_text,
            style=style,
            voice_id=voice_id,
            pure_timbre=pure_timbre,
            temperature=None,
        )

        pending = bytearray()
        mime_type = "audio/l16; rate=24000; channels=1"
        sample_rate = 24000
        chunk_idx = 0

        for chunk in client.models.generate_content_stream(
            model=self.tts_model,
            contents=contents,
            config=generate_content_config,
        ):
            if not chunk.parts:
                continue
            part0 = chunk.parts[0]
            if part0.inline_data and part0.inline_data.data:
                if part0.inline_data.mime_type:
                    mime_type = part0.inline_data.mime_type
                    sample_rate = parse_audio_mime_type(mime_type)["rate"]
                pending.extend(part0.inline_data.data)

                # First slice: ~0.32s (15360 bytes) for fast start; subsequent slices: ~0.48s (23040 bytes)
                threshold = 15360 if chunk_idx == 0 else 23040
                if len(pending) >= threshold:
                    even_len = len(pending) & ~1
                    if even_len > 0:
                        out_slice = bytes(pending[:even_len])
                        del pending[:even_len]
                        yield (chunk_idx, out_slice, sample_rate, mime_type)
                        chunk_idx += 1

        if len(pending) > 1:
            even_len = len(pending) & ~1
            yield (chunk_idx, bytes(pending[:even_len]), sample_rate, mime_type)

    def reset_session(self, session_id: str) -> None:
        self.sessions.pop(session_id, None)
        self.kb.save_sessions(self.sessions)
