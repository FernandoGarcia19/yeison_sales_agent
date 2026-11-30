"""
Plan limit and rate limit for WhatsApp turns (Y-17).

Before a customer turn uses the models, the pipeline asks:
- the rate limit (Redis): at most RATE_PER_CUSTOMER turns per customer every 10
  minutes (over it the turn is dropped without an answer: spam or a loop between
  bots) and settings.sales_rate_per_tenant_hour per business per hour. Over the
  business limit the customer gets a fixed message once and the supervisor is told
  once per hour, so nobody is left waiting without knowing. The test chat («Probar
  agente») has its own count (RATE_SIMULATION): testing never uses up the turns of
  the real customers.
- the monthly plan limit, which the panel owns (GET /internal/usage/sales-gate,
  cached GATE_CACHE_SECONDS per business). "blocked" means the business passed
  its limit plus the grace: the customer gets a fixed message, once every
  HANDOFF_EVERY_SECONDS, and the supervisor is told.

Redis or the panel being down never stops a turn: the gate lets it through and logs it.
"""

import time
from typing import Optional

import httpx
import structlog

from app.core import simulation
from app.core.config import settings
from app.core.redis_client import get_redis_client

logger = structlog.get_logger()

RATE_PER_CUSTOMER = (20, 600)
RATE_PER_TENANT_WINDOW = 3600
RATE_SIMULATION = (300, 3600)
GATE_CACHE_SECONDS = 60
HANDOFF_EVERY_SECONDS = 12 * 3600

BUSY_MESSAGE = ("¡Gracias por escribirnos! En este momento tenemos muchos mensajes; una persona de nuestro equipo "
                "te responderá lo antes posible.")
PLAN_LIMIT_MESSAGE = ("¡Gracias por escribirnos! En este momento te atenderá una persona de nuestro equipo; "
                      "te responderemos lo antes posible.")


async def _count(key: str, window: int) -> int:
    redis = get_redis_client()
    async with redis.pipeline(transaction=True) as pipe:
        count, _ = await pipe.incr(key).expire(key, window + 5).execute()
    return int(count)


def tenant_limit() -> tuple:
    """(turns, seconds) for one business: the test chat counts apart, with its own smaller limit."""
    if simulation.current():
        return RATE_SIMULATION
    return max(1, int(settings.sales_rate_per_tenant_hour or 0)), RATE_PER_TENANT_WINDOW


async def limited(tenant_id: int, agent_id: Optional[int], customer: str) -> Optional[str]:
    """None when the turn may go on; 'customer' or 'business' when it passed that rate limit."""
    now = int(time.time())
    try:
        limit, window = RATE_PER_CUSTOMER
        if await _count(f"rate:customer:{agent_id}:{customer}:{now - now % window}", window) > limit:
            logger.warning("turn_rate_limited", scope="customer", tenant_id=tenant_id, customer=customer)
            return "customer"
        limit, window = tenant_limit()
        prefix = "rate:sim:tenant" if simulation.current() else "rate:tenant"
        if await _count(f"{prefix}:{tenant_id}:{now - now % window}", window) > limit:
            logger.warning("turn_rate_limited", scope="tenant", tenant_id=tenant_id, limit=limit,
                           simulation=bool(simulation.current()))
            return "business"
    except Exception as exc:
        logger.warning("rate_limit_skipped", error=str(exc))
    return None


async def allow_turn(tenant_id: int, agent_id: Optional[int], customer: str) -> bool:
    return await limited(tenant_id, agent_id, customer) is None


async def _first(key: str, seconds: int) -> bool:
    try:
        return bool(await get_redis_client().set(key, "1", ex=seconds, nx=True))
    except Exception:
        return True


async def first_busy_reply(agent_id: Optional[int], customer: str) -> bool:
    """True the first time this hour this customer is over the business limit (answer them only then)."""
    now = int(time.time())
    return await _first(f"usage:busy:{agent_id}:{customer}:{now - now % RATE_PER_TENANT_WINDOW}",
                        RATE_PER_TENANT_WINDOW + 5)


async def first_busy_alert(tenant_id: int) -> bool:
    """True the first time this hour the business is over its limit (tell the supervisor only then)."""
    now = int(time.time())
    scope = "sim:" if simulation.current() else ""
    return await _first(f"usage:busy-alert:{scope}{tenant_id}:{now - now % RATE_PER_TENANT_WINDOW}",
                        RATE_PER_TENANT_WINDOW + 5)


async def plan_state(tenant_id: int) -> str:
    """'ok', 'warning', 'grace' or 'blocked' (the panel decides; 'ok' when it cannot be asked)."""
    key = f"usage:gate:{tenant_id}"
    try:
        cached = await get_redis_client().get(key)
        if cached:
            return str(cached)
    except Exception as exc:
        logger.warning("usage_gate_cache_unavailable", error=str(exc))
    if not settings.backend_api_url or not settings.backend_api_key:
        return "ok"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{settings.backend_api_url.rstrip('/')}/internal/usage/sales-gate",
                                        params={"tenant_id": tenant_id},
                                        headers={"x-internal-key": settings.backend_api_key})
        response.raise_for_status()
        state = str(response.json().get("state") or "ok")
    except Exception as exc:
        logger.warning("usage_gate_unavailable", tenant_id=tenant_id, error=str(exc))
        return "ok"
    try:
        await get_redis_client().set(key, state, ex=GATE_CACHE_SECONDS)
    except Exception:
        pass
    return state


async def first_handoff(agent_id: Optional[int], customer: str) -> bool:
    """True the first time in HANDOFF_EVERY_SECONDS this customer hits the limit (answer and notify only then)."""
    try:
        return bool(await get_redis_client().set(f"usage:handoff:{agent_id}:{customer}", "1",
                                                 ex=HANDOFF_EVERY_SECONDS, nx=True))
    except Exception:
        return True
