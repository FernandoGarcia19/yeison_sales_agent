"""
One reminder for an abandoned cart or a pending payment (Y-73). Off by default:

    conversation_settings.followup = {"enabled": false, "cart_minutes": 120, "payment_minutes": 60, "text": ""}

`after_turn` runs after every real customer turn (never in the test chat). It replaces the pending
reminder of the conversation: a turn that leaves it in `cart_building` (with products) or in
`awaiting_receipt` (with the customer still to pay) schedules one in the Redis sorted set
`followup:due` (member: conversation id, score: when); `followup:job:<id>` keeps the state and the
customer's last message at that moment.

`run_scheduler` (main.py) takes the due ones; ZREM claims each, so it is never sent twice. It is sent
only when all of this still holds: the reminder is on, the conversation is in the same state (so not
paused), the customer has not written since, less than 24 h passed since their last message
(WhatsApp's window), they never asked not to be written to, this purchase cycle had no reminder yet
(`cart_contents.followup_sent_at`; a new cycle starts with an empty cart) and the plan and rate limits
allow one more turn. It counts as a WhatsApp turn of the plan (`llm_usage`, feature `sales.followup`).

Hours: the agent's `business_hours` when it is on (`enabled` with a weekly `schedule`), otherwise
08:00 to 21:00 in the business's time zone. Outside them the reminder waits for the next opening, and
is dropped if that is past the 24 h. The free text of «Entregas» ("L-S 9 a 19") is not read.

A reminder is sent at most once: if sending fails it is dropped, not retried.
"""

import asyncio
import json
import re
import uuid
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select
from sqlalchemy.orm import attributes

from app.core import simulation
from app.core.config import settings
from app.core.database import get_session_factory
from app.core.money import label as currency_label, money, normalize as normalize_currency
from app.core.redis_client import (
    acquire_token_lock,
    build_batch_queue_key,
    build_batch_run_key,
    build_conversation_cache_key,
    cache_delete,
    get_redis_client,
    list_length,
    release_token_lock,
)
from app.integrations.whatsapp.client import send_whatsapp_message
from app.integrations.whatsapp.formatting import to_whatsapp
from app.models import AgentInstance, SalesConversation
from app.models.tenant import Tenant
from app.services import bank_qr, llm_usage, usage_gate
from app.services.purchase_confirmation import normalize

logger = structlog.get_logger()

DUE_KEY = "followup:due"
# Marks of the purchase cycle: kept in the cart until a new cycle empties it
SENT_KEY = "followup_sent_at"
# `action_type` of the stored message: a "yes" to the cart reminder confirms the order (purchase_confirmation)
ACTIONS = {"cart": "cart_reminder", "payment": "payment_reminder"}

DEFAULT_CART_MINUTES = 120
DEFAULT_PAYMENT_MINUTES = 60
MIN_MINUTES, MAX_MINUTES = 10, 23 * 60
MAX_TEXT = 500
CUSTOMER_WINDOW = timedelta(hours=24)
# The stored timestamp is when the turn was saved, a bit after the message arrived
WINDOW_MARGIN = timedelta(minutes=5)
DEFAULT_HOURS = (time(8, 0), time(21, 0))
RETRY_SECONDS = 60
JOB_TTL = 26 * 3600
RUN_LOCK_SECONDS = 120
SCAN_BATCH = 50
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

_OPT_OUT = re.compile(
    r"\bno me (escriban|escribas|escriba)\b"
    r"|\bno (me )?(molesten|molestes|moleste|contacten|contactes|contacte)\b"
    r"|\bno (me )?(manden|mandes|mande|envien|envies|envie) (mas )?(mensajes|recordatorios|publicidad|nada mas)\b"
    r"|\bno (me )?(vuelvan|vuelvas|vuelva) a (escribir|mandar|enviar|contactar|molestar)\w*"
    r"|\b(dejen|dejes|deje|deja) de (escribir|mandar|enviar|molestar|contactar)(me|nos)\b"
    r"|\bno quiero (recibir )?(mas )?(sus |tus )?(mensajes|recordatorios|publicidad)\b"
    r"|\bdejenme en paz\b"
    r"|^(stop|baja)$"
)

CART_TEXT = ("¡Hola! 👋 Quedó pendiente tu pedido{total}. ¿Quieres que lo confirmemos? "
             "Si tienes alguna duda, escríbeme.")
PAYMENT_TEXT = ("¡Hola! 👋 Tu pedido{total} está pendiente de pago. Cuando pagues, envíanos por aquí la foto "
                "del comprobante. Si tienes alguna duda, escríbeme.")
BANK_QR_TEXT = ("¡Hola! 👋 Tu pedido{total} está pendiente de pago. Puedes pagar con el QR que te envié y el banco "
                "nos avisa. Si ya venció, escríbeme y te mando uno nuevo.")


def config_of(agent_config: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The reminder settings of an agent, or None when it is off (anything but `enabled: true`)."""
    raw = (((agent_config or {}).get("conversation_settings")) or {}).get("followup")
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None

    def minutes(value: Any, default: int) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return int(min(max(value, MIN_MINUTES), MAX_MINUTES))

    text = raw.get("text")
    return {
        "cart_minutes": minutes(raw.get("cart_minutes"), DEFAULT_CART_MINUTES),
        "payment_minutes": minutes(raw.get("payment_minutes"), DEFAULT_PAYMENT_MINUTES),
        "text": text.strip()[:MAX_TEXT] if isinstance(text, str) else "",
    }


def _state(value: Any) -> str:
    return getattr(value, "value", value) or "browsing"


def reminder_kind(state: str, cart: Dict[str, Any]) -> Optional[str]:
    """'cart' or 'payment' when the customer has something to do and this cycle had no reminder yet."""
    if cart.get(SENT_KEY):
        return None
    if state == "cart_building" and cart.get("items"):
        return "cart"
    if (state == "awaiting_receipt"
            # Cash on delivery, or a receipt already sent: the business has the next step, not the customer
            and cart.get("payment_method") != "physical"
            and not cart.get("payment_proof_submitted")
            and (cart.get("bank_qr") or {}).get("status") != "paid"):
        return "payment"
    return None


def last_customer_message(messages: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """The timestamp of the customer's last message, as stored."""
    return next((m.get("timestamp") for m in reversed(messages or []) if m.get("role") == "user"), None)


def asked_not_to_be_written(messages: Optional[List[Dict[str, Any]]]) -> bool:
    """«No me escriban más», at any point of the conversation."""
    return any(_OPT_OUT.search(normalize(m.get("content"))) for m in messages or [] if m.get("role") == "user")


def _zone(name: Optional[str]):
    try:
        return ZoneInfo(name or "America/La_Paz")
    except Exception:
        return timezone(timedelta(hours=-4))  # La Paz, when the image has no time zone data


def _clock(value: Any) -> Optional[time]:
    try:
        hour, minute = str(value).split(":")[:2]
        return time(int(hour), int(minute))
    except (ValueError, TypeError):
        return None


def _day_hours(business_hours: Dict[str, Any], weekday: int) -> Optional[Tuple[time, time]]:
    if business_hours.get("enabled") is not True or not isinstance(business_hours.get("schedule"), dict):
        return DEFAULT_HOURS
    day = business_hours["schedule"].get(_WEEKDAYS[weekday]) or {}
    opens, closes = _clock(day.get("open")), _clock(day.get("close"))
    if str(day.get("close")) in ("00:00", "24:00"):
        closes = time(23, 59, 59)
    return (opens, closes) if opens is not None and closes is not None and opens < closes else None


def next_opening(now: datetime, business_hours: Any) -> Optional[datetime]:
    """`now` (naive UTC) when the business is open, else when it opens next; None if it never does."""
    hours = business_hours if isinstance(business_hours, dict) else {}
    zone = _zone(hours.get("timezone"))
    local = now.replace(tzinfo=timezone.utc).astimezone(zone)
    for ahead in range(8):
        date = local.date() + timedelta(days=ahead)
        window = _day_hours(hours, date.weekday())
        if not window:
            continue
        opens, closes = (datetime.combine(date, at, tzinfo=zone) for at in window)
        if opens <= local < closes:
            return now
        if opens > local:
            return opens.astimezone(timezone.utc).replace(tzinfo=None)
    return None


def compose(kind: str, cart: Dict[str, Any], currency: Optional[str], custom: str = "") -> str:
    """The reminder as WhatsApp gets it: the business's own text, or one for the step; never a bare "$"."""
    total = bank_qr.cart_total(cart.get("items") or [])
    amount = money(total, currency) if total > 0 else ""
    if custom:
        text = re.sub(r"\$\s*(?=\{total\})", "", custom).replace("{total}", amount)
    else:
        template = CART_TEXT if kind == "cart" else (BANK_QR_TEXT if bank_qr.pending_charge(cart) else PAYMENT_TEXT)
        text = template.format(total=f" por {amount}" if amount else "")
    symbol = currency_label(currency)
    if symbol != "$":
        text = re.sub(r"(?<![A-Za-z])\$\s*(?=\d)", f"{symbol} ", text)
    return to_whatsapp(text)


def _job_key(conversation_id: Any) -> str:
    return f"followup:job:{conversation_id}"


def _epoch(moment: datetime) -> float:
    return moment.replace(tzinfo=timezone.utc).timestamp()


async def cancel(conversation_id: int) -> None:
    redis = get_redis_client()
    await redis.zrem(DUE_KEY, str(conversation_id))
    await redis.delete(_job_key(conversation_id))


async def after_turn(context: Any, failed: bool = False, now: Optional[datetime] = None) -> bool:
    """Called after a customer turn; True when a reminder was scheduled. Never raises."""
    try:
        if simulation.current() or not context.conversation_id:
            return False
        config = config_of(context.agent_config)
        if config is None:
            return False  # off: nothing happens (what was already pending is dropped when due)
        await cancel(context.conversation_id)
        if failed or context.error or context.halted:
            return False
        state = _state(context.current_state)
        kind = reminder_kind(state, context.cart_contents or {})
        if not kind:
            return False
        async with get_session_factory()() as db:
            messages = (await db.execute(select(SalesConversation.messages).where(
                SalesConversation.id == context.conversation_id))).scalar_one_or_none()
        customer_at = last_customer_message(messages)
        if not customer_at:
            return False
        now = now or datetime.utcnow()
        due = now + timedelta(minutes=config[f"{kind}_minutes"])
        redis = get_redis_client()
        await redis.set(_job_key(context.conversation_id),
                        json.dumps({"state": state, "customer_at": customer_at}), ex=JOB_TTL)
        await redis.zadd(DUE_KEY, {str(context.conversation_id): _epoch(due)})
        logger.info("followup_scheduled", conversation_id=context.conversation_id, kind=kind, due=due.isoformat())
        return True
    except Exception as exc:  # a reminder never breaks a customer's turn
        logger.warning("followup_not_scheduled", conversation_id=getattr(context, "conversation_id", None),
                       error=str(exc))
        return False


def _why_not(conversation: SalesConversation, job: Dict[str, Any], now: datetime) -> Optional[str]:
    """Why this reminder must not go out; None when it may."""
    state = _state(conversation.current_state)
    if not conversation.active or state != job.get("state"):
        return "state_changed"
    if not reminder_kind(state, conversation.cart_contents or {}):
        return "nothing_pending"
    customer_at = last_customer_message(conversation.messages)
    if not customer_at or customer_at != job.get("customer_at"):
        return "customer_wrote"
    if now - datetime.fromisoformat(customer_at) >= CUSTOMER_WINDOW - WINDOW_MARGIN:
        return "outside_24h"
    if asked_not_to_be_written(conversation.messages):
        return "opted_out"
    return None


async def _send(conversation_id: int, job: Dict[str, Any], now: datetime) -> Tuple[str, Optional[datetime]]:
    """Send one due reminder: ('sent' | the reason it was dropped, None) or ('later', when)."""
    async with get_session_factory()() as db:
        row = (await db.execute(
            select(SalesConversation, AgentInstance, Tenant.base_currency)
            .join(AgentInstance, AgentInstance.id == SalesConversation.agent_instance_id)
            .join(Tenant, Tenant.id == AgentInstance.tenant_id)
            .where(SalesConversation.id == conversation_id, AgentInstance.active == True)  # noqa: E712
        )).one_or_none()
    if row is None:
        return "gone", None
    conversation, agent, currency = row
    config = config_of(agent.configuration)
    if config is None:
        return "disabled", None
    reason = _why_not(conversation, job, now)
    if reason:
        return reason, None

    opening = next_opening(now, (agent.configuration or {}).get("business_hours"))
    last = datetime.fromisoformat(job["customer_at"])
    if opening is None or opening - last >= CUSTOMER_WINDOW - WINDOW_MARGIN:
        return "closed", None
    if opening > now:
        return "later", opening

    customer, agent_phone = conversation.external_user_id, agent.phone_number
    if not customer or not agent_phone:
        return "no_phone", None
    charge = bank_qr.pending_charge(conversation.cart_contents)
    if charge and bank_qr.is_configured():
        # Never remind someone who has just paid and whose payment the poller has not seen yet
        outcome = await bank_qr.check_and_confirm(charge["alias"], source="followup")
        if outcome in ("recorded", "already_recorded", "duplicate"):
            return "paid", None

    # The customer's turns of this chat wait while the reminder goes out, and the other way round
    run_key, token = build_batch_run_key(agent_phone, customer), uuid.uuid4().hex
    later = now + timedelta(seconds=RETRY_SECONDS)
    if not await acquire_token_lock(run_key, token, RUN_LOCK_SECONDS):
        return "later", later
    try:
        if await list_length(build_batch_queue_key(agent_phone, customer)):
            return "later", later
        if await usage_gate.plan_state(agent.tenant_id) == "blocked":
            return "plan_limit", None
        if await usage_gate.limited(agent.tenant_id, agent.id, customer):
            return "rate_limited", None

        async with get_session_factory()() as db:
            locked = (await db.execute(
                select(SalesConversation).where(SalesConversation.id == conversation_id).with_for_update()
            )).scalar_one()
            reason = _why_not(locked, job, now)
            if reason:
                return reason, None
            cart = dict(locked.cart_contents or {})
            kind = reminder_kind(_state(locked.current_state), cart)
            body = compose(kind, cart, normalize_currency(currency), config["text"])
            message_sid = await send_whatsapp_message(to=customer, body=body, from_number=agent_phone)
            locked.messages = list(locked.messages or [])
            locked.add_message(role="assistant", content=body, action_type=ACTIONS[kind], message_sid=message_sid)
            cart[SENT_KEY] = now.isoformat()
            locked.cart_contents = cart
            attributes.flag_modified(locked, "messages")
            attributes.flag_modified(locked, "cart_contents")
            await db.commit()
    finally:
        await release_token_lock(run_key, token)

    llm_usage.record_followup(agent.tenant_id, agent.id, message_sid)
    try:
        await cache_delete(build_conversation_cache_key(agent.tenant_id, conversation_id))
    except Exception as exc:  # the history cache expires on its own
        logger.warning("followup_cache_delete_failed", conversation_id=conversation_id, error=str(exc))
    return "sent", None


async def send_due(now: Optional[datetime] = None) -> int:
    """One pass over the reminders that are due; returns how many went out."""
    now = now or datetime.utcnow()
    redis = get_redis_client()
    sent = 0
    for member in await redis.zrangebyscore(DUE_KEY, "-inf", _epoch(now), start=0, num=SCAN_BATCH):
        if not await redis.zrem(DUE_KEY, member):
            continue  # another pass took it
        try:
            stored = await redis.get(_job_key(member))
            if not stored:
                continue
            outcome, when = await _send(int(member), json.loads(stored), now)
        except Exception as exc:
            logger.warning("followup_failed", conversation_id=member, error=str(exc), error_type=type(exc).__name__)
            await redis.delete(_job_key(member))
            continue
        if outcome == "later":
            # nx: a turn that ran meanwhile may have scheduled a newer one
            await redis.zadd(DUE_KEY, {member: _epoch(when)}, nx=True)
            continue
        await redis.delete(_job_key(member))
        sent += outcome == "sent"
        logger.info("followup_sent" if outcome == "sent" else "followup_dropped", conversation_id=member,
                    reason=outcome)
    return sent


async def run_scheduler() -> None:
    """Background loop started with the app (see main.py)."""
    logger.info("followup_scheduler_started", every_seconds=settings.followup_poll_seconds)
    while True:
        await asyncio.sleep(settings.followup_poll_seconds)
        try:
            await send_due()
        except Exception as exc:
            logger.warning("followup_scan_failed", error=str(exc))
