"""
Who approves payments and hears about a customer on Telegram.

The agent's own supervisor (Agentes → Supervisor, `integrations.telegram.supervisor_chat_id`) when it has one.
Without it, the owners and managers of the business who linked Telegram in Equipo: before this, a business
that linked its people only in Equipo never got the approval request and the order stayed pending.

`telegram_user` and `tenant_member` belong to the panel; this service only reads them.
"""

from typing import Any, Dict, List, Optional

import structlog
from sqlalchemy import text

from app.core.config import settings
from app.core.database import get_session_factory

logger = structlog.get_logger()

APPROVER_ROLES = ("owner", "manager")

_TEAM_CHATS = text("""
    SELECT DISTINCT u.chat_id
    FROM telegram_user u
    JOIN tenant_member m ON m.id = u.member_id
    WHERE u.tenant_id = :tenant_id AND u.active AND m.active AND m.tenant_id = :tenant_id
      AND m.role IN ('owner', 'manager') AND u.chat_id IS NOT NULL AND u.chat_id <> ''
    ORDER BY u.chat_id
""")


def supervisor_chat(agent_config: Optional[Dict[str, Any]]) -> Optional[str]:
    """The agent's own Telegram supervisor, if linked and on."""
    tg = ((agent_config or {}).get("integrations") or {}).get("telegram") or {}
    chat_id = tg.get("supervisor_chat_id")
    return str(chat_id) if tg.get("enabled") and chat_id else None


async def team_chats(tenant_id: Optional[int]) -> List[str]:
    """Owners and managers of the business with Telegram linked. Empty on any failure (never raises)."""
    if not tenant_id:
        return []
    try:
        async with get_session_factory()() as db:
            rows = (await db.execute(_TEAM_CHATS, {"tenant_id": tenant_id})).scalars().all()
        return [str(r) for r in rows]
    except Exception as exc:
        logger.error("approvers_lookup_failed", tenant_id=tenant_id, error=str(exc))
        return []


async def telegram_chats(tenant_id: Optional[int], agent_config: Optional[Dict[str, Any]]) -> List[str]:
    """Where approval requests and customer notices go. Empty when nobody can receive them."""
    if not settings.telegram_bot_token:
        return []
    own = supervisor_chat(agent_config)
    if own:
        return [own]
    chats = await team_chats(tenant_id)
    if chats:
        logger.info("approvals_to_team", tenant_id=tenant_id, recipients=len(chats))
    return chats
