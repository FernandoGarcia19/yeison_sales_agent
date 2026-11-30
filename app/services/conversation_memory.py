"""
Conversation memory: the prompts see the last messages word for word and a short summary of everything before.

A WhatsApp sale can take dozens of messages. Before this, the agent only saw the last 10, so the name, size,
colour or address the customer gave at the start were forgotten. Now:

- The prompts get the recent window: every message not yet summarized (between KEEP and KEEP + CHUNK - 1).
- When the window would grow past that, the oldest messages (all but the last KEEP) are folded into the
  summary with the small model: name, preferences, address, products asked about, decisions and open questions.
  So the summary is refreshed every CHUNK messages, not every turn, and no message is ever out of sight.
- The summary lives in Redis (30 days), keyed by the customer and the conversation's first message, not by
  the conversation id: the test chat rebuilds the conversation row on every turn. It can always be rebuilt
  from the messages in the database, so losing Redis only costs one summary call.
- Any failure (Redis, the model) leaves the agent as before: the last KEEP + CHUNK - 1 messages, no summary.
"""

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

import structlog
from openai import AsyncOpenAI

from app.core.config import settings
from app.core.redis_client import cache_get, cache_set
from app.services import llm_usage
from app.services.pipeline.llm_models import model_for, request_options

logger = structlog.get_logger()

KEEP = 10  # the newest messages always shown word for word
CHUNK = 6  # how many older messages the summary takes at a time
WINDOW_MAX = KEEP + CHUNK - 1
TTL = 30 * 24 * 3600
MAX_CHARS = 1200  # what a summary may grow to (about 200 words)

_client: Optional[AsyncOpenAI] = None


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        if settings.use_openrouter:
            _client = AsyncOpenAI(api_key=settings.openrouter_api_key, base_url="https://openrouter.ai/api/v1")
        else:
            _client = AsyncOpenAI(api_key=settings.openai_api_key)
    return _client


def key_for(tenant_id: Any, agent_id: Any, customer: Any, messages: List[Dict[str, Any]]) -> str:
    """Stable across turns of the same conversation (also in the test chat), different for another one."""
    first = messages[0] if messages else {}
    start = str(first.get("timestamp") or first.get("content") or "")[:80]
    digest = hashlib.sha1(f"{customer}|{start}".encode("utf-8")).hexdigest()[:16]
    return f"tenant:{tenant_id}:agent:{agent_id}:memory:{digest}"


def _line(message: Dict[str, Any]) -> str:
    who = "Cliente" if message.get("role") == "user" else "Agente"
    return f"{who}: {str(message.get('content') or '').strip()[:600]}"


def window(messages: List[Dict[str, Any]], covered: int) -> List[Dict[str, Any]]:
    """The messages the prompts see word for word: everything after the summary, at most WINDOW_MAX."""
    if covered and 0 < covered <= len(messages):
        return messages[covered:][-WINDOW_MAX:]
    return messages[-WINDOW_MAX:]


def needs_summary(total: int, covered: int) -> bool:
    return total - covered > WINDOW_MAX


async def _summarize(context: Any, previous: str, older: List[Dict[str, Any]]) -> Optional[str]:
    transcript = "\n".join(_line(m) for m in older)
    prompt = (
        "Eres la memoria de un vendedor que atiende a un cliente por WhatsApp. Actualiza el RESUMEN con los "
        "mensajes NUEVOS, para que el vendedor siga la venta sin volver a preguntar lo que el cliente ya dijo.\n"
        "Conserva SOLO datos útiles y concretos, en viñetas cortas (máximo 10), en español:\n"
        "- nombre del cliente y cómo quiere que lo traten;\n"
        "- preferencias: talla, color, material, presupuesto, para quién es;\n"
        "- dirección, zona o ubicación de entrega, teléfono, forma de pago o de entrega que pidió;\n"
        "- productos que consultó (con el precio que le dijeron) y lo que decidió llevar o descartar;\n"
        "- dudas o promesas pendientes (algo que el agente quedó en consultar).\n"
        "Si un dato nuevo contradice uno del resumen, deja el nuevo. No inventes nada que no esté en los "
        "mensajes. No copies saludos ni frases de cortesía. Responde solo con las viñetas.\n\n"
        f"RESUMEN ACTUAL:\n{previous or '(vacío)'}\n\nMENSAJES NUEVOS:\n{transcript}"
    )
    model = model_for("conversation_summary")
    try:
        response = await _openai().chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            extra_body=request_options(context, "conversation_summary", max_completion_tokens=900),
        )
        llm_usage.record(context, "sales.summary", model, response)
        text = (response.choices[0].message.content or "").strip()
    except Exception as exc:
        logger.warning("conversation_summary_failed", error=str(exc))
        return None
    return text[:MAX_CHARS] if text else None


async def prepare(context: Any, messages: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], str]:
    """(the recent window, the summary of everything before it). Refreshes the summary when it falls behind."""
    messages = [m for m in (messages or []) if isinstance(m, dict)]
    total = len(messages)
    if total <= WINDOW_MAX:
        return messages, ""
    key = key_for(getattr(context, "tenant_id", None), getattr(context, "agent_instance_id", None),
                  getattr(context, "sender_phone", None) or getattr(context, "conversation_id", None), messages)
    try:
        record = await cache_get(key) or {}
        if isinstance(record, str):
            record = json.loads(record)
    except Exception as exc:  # Redis down: the agent goes on with the recent messages only
        logger.warning("conversation_memory_unavailable", error=str(exc))
        return window(messages, 0), ""
    summary = str(record.get("summary") or "")
    covered = int(record.get("covered") or 0)
    if covered > total:  # the messages were reset: start over
        summary, covered = "", 0
    if needs_summary(total, covered):
        upto = total - KEEP
        new = await _summarize(context, summary, messages[covered:upto])
        if new:
            summary, covered = new, upto
            try:
                await cache_set(key, {"summary": summary, "covered": covered}, ttl=TTL)
            except Exception as exc:
                logger.warning("conversation_memory_not_saved", error=str(exc))
            logger.info("conversation_summary_updated", covered=covered, total=total, chars=len(summary))
    return window(messages, covered), summary
