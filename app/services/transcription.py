"""
Voice notes of the customer, turned into text (Y-72).

In Bolivia customers send many voice notes; the agent did not understand them (worse: an audio while
waiting for the payment was taken for the receipt). Now each voice note of the turn is downloaded from
the WhatsApp provider and transcribed with OpenAI's speech to text (TRANSCRIPTION_MODEL), in Spanish.

- Limits: VOICE_MAX_SECONDS (by the length WhatsApp reports, before downloading) and VOICE_MAX_BYTES.
- Every transcription is one llm_usage row, feature `sales.transcription`, priced by the minute.
- Its text goes in the note's «⟦voz:N⟧» slot (batch_manager), so the classifier and the rest of the
  pipeline read it as if the customer had written it; the history keeps it with a 🎤 in front.
- A note that cannot be heard (too long, too heavy, the download or the model failed) leaves its slot
  empty and is counted in `voice_unheard`: the reply asks the customer, kindly, to write it.
- In the agent test chat a voice note is simulated: its text comes with it and no model is called.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

import structlog
from openai import AsyncOpenAI

from app.core import simulation
from app.core.config import settings

logger = structlog.get_logger()

SIMULATED_SCHEME = "simulated://voice"
VOICE_MARK = "🎤 "
_SLOT = re.compile(r"⟦voz:\d+⟧")
_EXTENSIONS = {"audio/ogg": "ogg", "audio/opus": "ogg", "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a",
               "audio/m4a": "m4a", "audio/aac": "m4a", "audio/x-m4a": "m4a", "audio/wav": "wav", "audio/x-wav": "wav",
               "audio/webm": "webm", "audio/amr": "ogg"}

# When nothing of the turn could be understood: the agent asks for it in writing
ASK_TO_WRITE = ("Disculpa, no pude escuchar bien tu nota de voz 🙏 ¿Me lo puedes escribir? Así te ayudo enseguida.")

_client: Optional[AsyncOpenAI] = None


class VoiceNoteRejected(Exception):
    """The note is over the limits: it is not downloaded or sent to the model."""


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        if not settings.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is not set: voice notes cannot be transcribed")
        _client = AsyncOpenAI(api_key=settings.openai_api_key)  # OpenRouter has no speech to text
    return _client


def estimated_seconds(note: Dict[str, Any], size: int) -> float:
    """WhatsApp's length if it sent one; else from the size (a voice note is ~16 kbit/s Opus)."""
    seconds = note.get("seconds")
    return float(seconds) if seconds else size / 2000


def check_limits(note: Dict[str, Any], size: Optional[int] = None) -> None:
    seconds = note.get("seconds")
    if seconds and seconds > settings.voice_max_seconds:
        raise VoiceNoteRejected(f"{seconds} s is over the {settings.voice_max_seconds} s limit")
    size = size if size is not None else note.get("bytes")
    if size and size > settings.voice_max_bytes:
        raise VoiceNoteRejected(f"{size} bytes is over the {settings.voice_max_bytes} bytes limit")


async def _download(note: Dict[str, Any], agent_phone: str) -> tuple[bytes, str]:
    from app.services.media_downloader import download_whatsapp_media
    from app.services.whatsapp_connections import get_whatsapp_connection_for_phone

    connection = await get_whatsapp_connection_for_phone(agent_phone)
    provider = (connection or {}).get("provider") or "evolution"
    content, content_type = await download_whatsapp_media(note["url"], provider=provider, agent_phone=agent_phone)
    mimetype = note.get("mimetype") or content_type
    return content, (mimetype if str(mimetype).startswith("audio/") else "audio/ogg")


async def transcribe(context: Any, note: Dict[str, Any]) -> Optional[str]:
    """The text of one voice note, or None when it cannot be heard (the reason is logged)."""
    if simulation.current() or str(note.get("url") or "").startswith(SIMULATED_SCHEME):
        return (note.get("text") or "").strip() or None
    try:
        check_limits(note)
        content, mimetype = await _download(note, context.recipient_phone)
        check_limits(note, len(content))
        if not content:
            raise VoiceNoteRejected("empty audio")
        model = settings.transcription_model
        extension = _EXTENSIONS.get(mimetype, "ogg")
        response = await _openai().audio.transcriptions.create(
            model=model, file=(f"nota.{extension}", content, mimetype), language="es",
        )
        from app.services import llm_usage

        llm_usage.record_transcription(context, model, estimated_seconds(note, len(content)), response)
        text = (getattr(response, "text", None) or "").strip()
        logger.info("voice_note_transcribed", tenant_id=context.tenant_id, seconds=note.get("seconds"),
                    size_bytes=len(content), characters=len(text))
        return text or None
    except VoiceNoteRejected as exc:
        logger.info("voice_note_rejected", tenant_id=getattr(context, "tenant_id", None), reason=str(exc))
    except Exception as exc:  # the customer gets a kind «write it, please», never silence
        logger.warning("voice_note_not_transcribed", tenant_id=getattr(context, "tenant_id", None),
                       error=str(exc), error_type=type(exc).__name__)
    return None


UNHEARD = "(nota de voz que no se pudo transcribir)"


def _fill(text: str, texts: Dict[str, Optional[str]], mark: str = "") -> str:
    """Write each slot's text and tidy the lines left. For the models an unheard note leaves nothing;
    for the history (`mark`) it says there was one."""
    def slot(match) -> str:
        said = texts.get(match.group(0))
        if said:
            return mark + said
        return mark + UNHEARD if mark else ""

    filled = _SLOT.sub(slot, text or "")
    return "\n".join(line for line in (part.strip() for part in filled.split("\n")) if line)


async def apply(context: Any) -> None:
    """Transcribe the turn's voice notes into their slots (once: the notes are then emptied)."""
    notes = list(context.voice_notes or [])
    if not notes:
        return
    texts: Dict[str, Optional[str]] = {}
    for note in notes:
        texts[note["slot"]] = await transcribe(context, note)
    heard = sum(1 for text in texts.values() if text)
    context.voice_heard += heard
    context.voice_unheard += len(notes) - heard
    # The history (and the panel's inbox) shows what was said by voice
    context.history_body = _fill(context.message_body, texts, VOICE_MARK)
    context.message_body = _fill(context.message_body, texts)
    for message in context.batch_messages or []:
        message["body"] = _fill(message.get("body") or "", texts, VOICE_MARK)
    context.voice_notes = []
