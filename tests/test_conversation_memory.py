"""Conversation memory: the recent messages word for word, and a summary of the older ones kept in Redis."""

import asyncio
from types import SimpleNamespace

import pytest

from app.services import conversation_memory as memory


def _messages(n, start=0):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"mensaje {i}", "timestamp": f"2026-11-30T10:{i:02d}"}
            for i in range(start, start + n)]


@pytest.fixture
def fake(monkeypatch):
    store, calls = {}, []

    async def cache_get(key):
        return store.get(key)

    async def cache_set(key, value, ttl=None):
        store[key] = value
        return True

    async def summarize(context, previous, older):
        calls.append((previous, [m["content"] for m in older]))
        return f"resumen hasta {older[-1]['content']}"

    monkeypatch.setattr(memory, "cache_get", cache_get)
    monkeypatch.setattr(memory, "cache_set", cache_set)
    monkeypatch.setattr(memory, "_summarize", summarize)
    return SimpleNamespace(store=store, calls=calls)


CTX = SimpleNamespace(tenant_id=2, agent_instance_id=22, sender_phone="+59170000000", conversation_id=9)


def test_a_short_conversation_is_shown_whole_and_not_summarized(fake):
    window, summary = asyncio.run(memory.prepare(CTX, _messages(memory.WINDOW_MAX)))
    assert len(window) == memory.WINDOW_MAX and summary == "" and fake.calls == []


def test_older_messages_go_into_the_summary_and_none_is_lost(fake):
    msgs = _messages(memory.WINDOW_MAX + 1)  # 16: one more than the window
    window, summary = asyncio.run(memory.prepare(CTX, msgs))
    # everything but the last KEEP was summarized; the window starts right after it
    assert fake.calls[0][1] == [m["content"] for m in msgs[: len(msgs) - memory.KEEP]]
    assert window == msgs[-memory.KEEP:] and summary == f"resumen hasta mensaje {len(msgs) - memory.KEEP - 1}"


def test_the_summary_is_refreshed_every_chunk_not_every_turn(fake):
    msgs = _messages(memory.WINDOW_MAX + 1)
    asyncio.run(memory.prepare(CTX, msgs))
    # the next turns add messages: no new summary until the window would pass WINDOW_MAX again
    for extra in range(1, memory.CHUNK):
        window, summary = asyncio.run(memory.prepare(CTX, msgs + _messages(extra, start=len(msgs))))
        assert len(fake.calls) == 1 and window[0] == msgs[-memory.KEEP] and summary.startswith("resumen")
    longer = msgs + _messages(memory.CHUNK, start=len(msgs))
    window, summary = asyncio.run(memory.prepare(CTX, longer))
    assert len(fake.calls) == 2
    # the update gets the previous summary and only the messages it had not seen
    previous, new = fake.calls[1]
    assert previous.startswith("resumen") and new[0] == msgs[len(msgs) - memory.KEEP]["content"]
    assert window == longer[-memory.KEEP:]


def test_another_conversation_has_its_own_memory(fake):
    asyncio.run(memory.prepare(CTX, _messages(memory.WINDOW_MAX + 1)))
    other = SimpleNamespace(**{**vars(CTX), "sender_phone": "+59171111111"})
    asyncio.run(memory.prepare(other, _messages(memory.WINDOW_MAX + 1)))
    assert len(fake.store) == 2 and len(fake.calls) == 2


def test_if_the_model_fails_the_agent_keeps_the_recent_messages(fake, monkeypatch):
    async def broken(*args):
        return None
    monkeypatch.setattr(memory, "_summarize", broken)
    msgs = _messages(30)
    window, summary = asyncio.run(memory.prepare(CTX, msgs))
    assert summary == "" and window == msgs[-memory.WINDOW_MAX:] and fake.store == {}


def test_if_redis_is_down_the_agent_keeps_the_recent_messages(monkeypatch):
    async def down(key):
        raise ConnectionError("redis down")
    monkeypatch.setattr(memory, "cache_get", down)
    msgs = _messages(30)
    window, summary = asyncio.run(memory.prepare(CTX, msgs))
    assert summary == "" and window == msgs[-memory.WINDOW_MAX:]


def test_a_reset_conversation_starts_a_new_summary(fake):
    msgs = _messages(memory.WINDOW_MAX + 1)
    key = memory.key_for(CTX.tenant_id, CTX.agent_instance_id, CTX.sender_phone, msgs)
    fake.store[key] = {"summary": "viejo", "covered": 500}
    window, summary = asyncio.run(memory.prepare(CTX, msgs))
    assert fake.calls[0][0] == "" and summary.startswith("resumen")
