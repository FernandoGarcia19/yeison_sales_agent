"""Payment approvals reach someone even when the agent has no Telegram supervisor.

Without the agent's own supervisor, the owners and managers who linked Telegram in Equipo get the request
(found in the 2026-12-14 test: the order stayed pending because only the supervisor was ever asked).
The database part needs TEST_DATABASE_URL with the yeison_migrations schema; it is skipped otherwise.
"""

import os
import random
import uuid

import pytest

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
os.environ.setdefault("DATABASE_URL", TEST_DATABASE_URL or "postgresql+asyncpg://unused/unused")

from app.core.config import settings  # noqa: E402
from app.services import approvers  # noqa: E402

needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")

SUPERVISED = {"integrations": {"telegram": {"enabled": True, "supervisor_chat_id": 555}}}


def test_the_agents_own_supervisor_only_when_linked_and_on():
    assert approvers.supervisor_chat(SUPERVISED) == "555"
    assert approvers.supervisor_chat({"integrations": {"telegram": {"enabled": False, "supervisor_chat_id": 555}}}) is None
    assert approvers.supervisor_chat({"integrations": {"telegram": {"enabled": True}}}) is None
    assert approvers.supervisor_chat({}) is None and approvers.supervisor_chat(None) is None


async def test_the_supervisor_wins_and_the_team_is_the_fallback(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "t")
    asked = []

    async def team(tenant_id):
        asked.append(tenant_id)
        return ["11", "22"]

    monkeypatch.setattr(approvers, "team_chats", team)
    assert await approvers.telegram_chats(7, SUPERVISED) == ["555"] and asked == []
    assert await approvers.telegram_chats(7, {}) == ["11", "22"] and asked == [7]


async def test_without_a_bot_nobody_is_asked(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", None)
    assert await approvers.telegram_chats(7, SUPERVISED) == []


async def test_no_business_no_team():
    assert await approvers.team_chats(None) == []


@pytest.fixture
async def db_factory(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(approvers, "get_session_factory", lambda: factory)
    yield factory
    await engine.dispose()


async def _business(factory, people):
    """A tenant with members [(role, telegram chat or None, member active, telegram active)]."""
    from sqlalchemy import text

    suffix = uuid.uuid4().hex[:8]
    async with factory() as db:
        tenant_id = (await db.execute(text(
            "insert into tenant (name, email, active, created_at, last_update) "
            "values (:n, :e, true, now(), now()) returning id"),
            {"n": f"T {suffix}", "e": f"{suffix}@example.com"})).scalar_one()
        for role, chat, member_active, tg_active in people:
            member_id = (await db.execute(text(
                "insert into tenant_member (tenant_id, name, role, active) values (:t, :n, :r, :a) returning id"),
                {"t": tenant_id, "n": f"{role} {suffix}", "r": role, "a": member_active})).scalar_one()
            if chat:
                await db.execute(text(
                    "insert into telegram_user (tenant_id, member_id, telegram_user_id, chat_id, active) "
                    "values (:t, :m, :u, :c, :a)"),
                    {"t": tenant_id, "m": member_id, "u": random.randint(10**9, 10**10), "c": chat, "a": tg_active})
        await db.commit()
    return tenant_id


@needs_db
async def test_owners_and_managers_with_telegram_of_this_business_only(db_factory):
    base = random.randint(10**6, 10**7)
    mine = await _business(db_factory, [
        ("owner", f"{base}1", True, True),
        ("manager", f"{base}2", True, True),
        ("accountant", f"{base}3", True, True),   # approves nothing
        ("employee", f"{base}4", True, True),     # approves nothing
        ("owner", None, True, True),              # no Telegram
        ("manager", f"{base}5", False, True),     # removed from the team
        ("owner", f"{base}6", True, False),       # unlinked Telegram
    ])
    other = await _business(db_factory, [("owner", f"{base}9", True, True)])

    assert await approvers.team_chats(mine) == sorted([f"{base}1", f"{base}2"])
    assert await approvers.team_chats(other) == [f"{base}9"]


@needs_db
async def test_a_business_with_nobody_linked_has_no_approvers(db_factory):
    tenant_id = await _business(db_factory, [("owner", None, True, True)])
    assert await approvers.team_chats(tenant_id) == []
