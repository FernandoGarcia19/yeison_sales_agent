"""The cart and payment reminder (Y-73), with a fake clock.

The rules need nothing; sending needs a PostgreSQL with the yeison_migrations schema in
TEST_DATABASE_URL. Redis, WhatsApp, the plan limit and the bank are faked.
"""

import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
os.environ.setdefault("DATABASE_URL", TEST_DATABASE_URL or "postgresql+asyncpg://unused/unused")

from app.core import simulation  # noqa: E402
from app.services import followups, llm_usage, purchase_confirmation  # noqa: E402

needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")

ON = {"conversation_settings": {"followup": {"enabled": True, "cart_minutes": 60, "payment_minutes": 30}}}
ITEMS = [{"id": 1, "name": "Polera básica", "price": 80, "quantity": 2}]
# The customer's last message: Tuesday 2026-12-01, 11:00 in La Paz (15:00 UTC)
T0 = datetime(2026, 12, 1, 15, 0)


class FakeRedis:
    def __init__(self):
        self.values, self.sets = {}, {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = str(value)
        return True

    async def get(self, key):
        return self.values.get(key)

    async def delete(self, key):
        return int(self.values.pop(key, None) is not None)

    async def zadd(self, key, mapping, nx=False):
        members = self.sets.setdefault(key, {})
        for member, score in mapping.items():
            if not (nx and member in members):
                members[member] = score

    async def zrem(self, key, member):
        return int(self.sets.get(key, {}).pop(member, None) is not None)

    async def zrangebyscore(self, key, low, high, start=0, num=100):
        due = sorted((score, member) for member, score in self.sets.get(key, {}).items() if score <= high)
        return [member for _, member in due][start:start + num]


def due_at(redis, conversation_id):
    score = redis.sets.get(followups.DUE_KEY, {}).get(str(conversation_id))
    return None if score is None else datetime(1970, 1, 1) + timedelta(seconds=score)


def turn(conversation_id=1, state="cart_building", cart=None, config=ON, **extra):
    """What after_turn reads from the context of a finished turn."""
    return SimpleNamespace(conversation_id=conversation_id, agent_config=config, current_state=state,
                           cart_contents={"items": ITEMS} if cart is None else cart,
                           error=extra.get("error"), halted=extra.get("halted"))


# --- the rules ---------------------------------------------------------------------------------

@pytest.mark.parametrize("config", [
    None, {}, {"conversation_settings": {}}, {"conversation_settings": {"followup": {}}},
    {"conversation_settings": {"followup": None}}, {"conversation_settings": {"followup": {"enabled": False}}},
    {"conversation_settings": {"followup": {"enabled": "false"}}},
])
def test_it_is_off_unless_the_agent_turned_it_on(config):
    assert followups.config_of(config) is None


def test_the_default_agent_configuration_leaves_it_off():
    from app.services.pipeline.stages.context_builder import ContextBuilderStage

    assert followups.config_of(ContextBuilderStage()._get_default_config()) is None


def test_the_minutes_have_defaults_and_limits():
    assert followups.config_of({"conversation_settings": {"followup": {"enabled": True}}}) == {
        "cart_minutes": 120, "payment_minutes": 60, "text": ""}
    odd = {"enabled": True, "cart_minutes": 1, "payment_minutes": 100_000, "text": "  Hola  "}
    assert followups.config_of({"conversation_settings": {"followup": odd}}) == {
        "cart_minutes": 10, "payment_minutes": 23 * 60, "text": "Hola"}


@pytest.mark.parametrize("state,cart,kind", [
    ("cart_building", {"items": ITEMS}, "cart"),
    ("cart_building", {}, None),
    ("awaiting_receipt", {"items": ITEMS, "payment_method": "qr"}, "payment"),
    ("awaiting_receipt", {"bank_qr": {"status": "pending"}, "payment_method": "qr"}, "payment"),
    ("awaiting_receipt", {"payment_method": "physical"}, None),  # the business collects it
    ("awaiting_receipt", {"payment_proof_submitted": True}, None),  # the business reviews it
    ("awaiting_receipt", {"bank_qr": {"status": "paid"}}, None),
    ("paused", {"items": ITEMS}, None),
    ("browsing", {"items": ITEMS}, None),
    ("fulfillment_coord", {"items": ITEMS}, None),
    ("order_completed", {"items": ITEMS}, None),
    ("cart_building", {"items": ITEMS, "followup_sent_at": "2026-12-01T00:00:00"}, None),  # once per cycle
])
def test_only_a_pending_step_of_the_customer_is_reminded(state, cart, kind):
    assert followups.reminder_kind(state, cart) == kind


@pytest.mark.parametrize("text", [
    "No me escriban más", "por favor no me escribas", "no me manden más mensajes", "No me contacten",
    "dejen de escribirme", "no me vuelvan a escribir", "no quiero recibir más mensajes", "STOP",
    "ya no me molesten",
])
def test_a_customer_can_ask_not_to_be_written(text):
    assert followups.asked_not_to_be_written([{"role": "user", "content": text}])


@pytest.mark.parametrize("text", [
    "no me manden la factura", "no se moleste, gracias", "no me escribió el precio", "quiero 2 poleras",
    "¿me escriben cuando llegue?", "no quiero la gorra",
])
def test_ordinary_messages_do_not_opt_out(text):
    assert not followups.asked_not_to_be_written([{"role": "user", "content": text}])


def test_what_the_agent_said_does_not_opt_out():
    assert not followups.asked_not_to_be_written([{"role": "assistant", "content": "no me escriban"}])


def test_without_business_hours_it_goes_out_between_8_and_21_in_la_paz():
    assert followups.next_opening(T0, None) == T0
    late = datetime(2026, 12, 2, 2, 30)  # 22:30 on the 1st in La Paz
    assert followups.next_opening(late, {"enabled": False}) == datetime(2026, 12, 2, 12, 0)
    early = datetime(2026, 12, 1, 10, 0)  # 06:00
    assert followups.next_opening(early, "L-S 9 a 19") == datetime(2026, 12, 1, 12, 0)  # free text is not read


def test_the_agent_schedule_is_respected_when_it_is_on():
    hours = {"enabled": True, "timezone": "America/La_Paz", "schedule": {
        "tuesday": {"open": "09:00", "close": "10:00"}, "wednesday": {"open": None, "close": None},
        "thursday": {"open": "14:00", "close": "00:00"}}}
    assert followups.next_opening(datetime(2026, 12, 1, 13, 30), hours) == datetime(2026, 12, 1, 13, 30)  # 09:30
    assert followups.next_opening(T0, hours) == datetime(2026, 12, 3, 18, 0)  # closed Wednesday
    assert followups.next_opening(T0, {"enabled": True, "schedule": {}}) is None


def test_the_text_uses_the_business_currency_and_whatsapp_format():
    cart = {"items": ITEMS}
    assert "por Bs 160.00." in followups.compose("cart", cart, "BOB")
    assert "comprobante" in followups.compose("payment", cart, None)
    bank = followups.compose("payment", {**cart, "bank_qr": {"alias": "a", "status": "pending"}}, "BOB")
    assert "QR" in bank and "comprobante" not in bank
    assert "por" not in followups.compose("cart", {"items": [{"name": "Corte", "price": None}]}, "BOB").split("pedido")[1][:4]
    custom = followups.compose("cart", cart, "BOB", "**Oferta**: tu pedido de $ {total}, envío $10 o US$ 2")
    assert custom == "*Oferta*: tu pedido de Bs 160.00, envío Bs 10 o US$ 2"
    for currency in ("BOB", "USD", "PEN"):
        assert "$" not in followups.compose("cart", cart, currency).replace("US$", "")


def test_a_yes_to_the_cart_reminder_confirms_the_order():
    history = [{"role": "assistant", "content": "Quedó pendiente tu pedido", "action_type": "cart_reminder"}]
    assert purchase_confirmation.confirms_offer("sí, dale", history)
    history[0]["action_type"] = "payment_reminder"
    assert not purchase_confirmation.confirms_offer("sí, dale", history)


async def test_off_never_touches_redis(monkeypatch):
    def broken():
        raise AssertionError("Redis must not be used")

    monkeypatch.setattr(followups, "get_redis_client", broken)
    monkeypatch.setattr(followups, "get_session_factory", broken)
    for config in (None, {}, {"conversation_settings": {"followup": {"enabled": False}}}):
        assert await followups.after_turn(turn(config=config)) is False


async def test_the_test_chat_schedules_nothing(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(followups, "get_redis_client", lambda: redis)
    token = simulation.activate(simulation.SimulationRun(tenant_id=1, agent_id=1, session_factory=None,
                                                         customer_phone="sim1"))
    try:
        assert await followups.after_turn(turn()) is False
    finally:
        simulation.deactivate(token)
    assert redis.sets == {} and redis.values == {}


async def test_a_broken_redis_never_breaks_the_turn(monkeypatch):
    def broken():
        raise RuntimeError("redis down")

    monkeypatch.setattr(followups, "get_redis_client", broken)
    assert await followups.after_turn(turn()) is False


async def test_the_pipeline_tells_it_about_each_turn(monkeypatch):
    from app.schemas.pipeline import PipelineContext
    from app.services.pipeline.base import PipelineStageError
    from app.services.pipeline.runner import PipelineRunner

    seen = []

    async def after_turn(context, failed=False, now=None):
        seen.append(failed)

    monkeypatch.setattr(followups, "after_turn", after_turn)
    runner = PipelineRunner()

    class Graph:
        error = None

        async def ainvoke(self, state):
            if self.error:
                raise self.error
            return state

    runner._graph = Graph()
    context = PipelineContext(message_sid="m", sender_phone="+591700", recipient_phone="+591800", message_body="hola")
    for error in (None, PipelineStageError("boom", stage="response"), RuntimeError("boom")):
        Graph.error = error
        await runner.run(context)
    assert seen == [False, True, True]


# --- sending, against the real schema ----------------------------------------------------------

@pytest.fixture
async def shop(monkeypatch):
    """A business whose agent has the reminder on, and a customer with a cart not yet confirmed."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core import database

    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_session_factory", None)
    suffix = uuid.uuid4().hex[:8]
    customer, agent_phone = "+59171234567", f"+5916{int(suffix, 16) % 10**7:07d}"
    messages = [{"role": "user", "content": "me interesan 2 poleras", "timestamp": T0.isoformat()},
                {"role": "assistant", "content": "¿Confirmamos?", "timestamp": T0.isoformat()}]
    async with engine.begin() as conn:
        tenant_id = (await conn.execute(text(
            "insert into tenant (name, email, base_currency, active, created_at, last_update) "
            "values (:n, :e, 'BOB', true, now(), now()) returning id"),
            {"n": f"Followup {suffix}", "e": f"followup{suffix}@example.com"})).scalar_one()
        agent_id = (await conn.execute(text(
            "insert into agent_instance (tenant_id, phone_number, agent_type, configuration, active, created_at, "
            "last_update) values (:t, :p, 'Ventas', cast(:c as jsonb), true, now(), now()) returning id"),
            {"t": tenant_id, "p": agent_phone, "c": json.dumps(ON)})).scalar_one()
        conversation_id = (await conn.execute(text(
            "insert into sales_conversation (agent_instance_id, external_user_id, messages, current_state, "
            "cart_contents, active, created_at, last_update) values (:a, :u, cast(:m as jsonb), 'cart_building', "
            "cast(:c as jsonb), true, now(), now()) returning id"),
            {"a": agent_id, "u": customer, "m": json.dumps(messages),
             "c": json.dumps({"items": ITEMS})})).scalar_one()

    redis = FakeRedis()
    world = SimpleNamespace(engine=engine, redis=redis, tenant_id=tenant_id, agent_id=agent_id,
                            id=conversation_id, customer=customer, agent_phone=agent_phone, sent=[],
                            plan="ok", limited=None, queued=0, busy=False)

    async def send(to, body, from_number, media_url=None):
        world.sent.append({"to": to, "body": body, "from": from_number})
        return f"wamid.{len(world.sent)}"

    async def plan_state(tenant):
        return world.plan

    async def limited(tenant, agent, who):
        return world.limited

    async def acquire(key, token, ttl):
        return not world.busy

    async def release(key, token):
        return True

    async def length(key):
        return world.queued

    async def forget(key):
        return True

    monkeypatch.setattr(followups, "get_redis_client", lambda: redis)
    monkeypatch.setattr(followups, "send_whatsapp_message", send)
    monkeypatch.setattr(followups.usage_gate, "plan_state", plan_state)
    monkeypatch.setattr(followups.usage_gate, "limited", limited)
    monkeypatch.setattr(followups, "acquire_token_lock", acquire)
    monkeypatch.setattr(followups, "release_token_lock", release)
    monkeypatch.setattr(followups, "list_length", length)
    monkeypatch.setattr(followups, "cache_delete", forget)
    yield world
    await engine.dispose()


async def _stored(shop):
    from sqlalchemy import text

    async with shop.engine.connect() as conn:
        return (await conn.execute(text(
            "select current_state, cart_contents, messages from sales_conversation where id = :i"),
            {"i": shop.id})).one()


async def _change(shop, **columns):
    from sqlalchemy import text

    async with shop.engine.begin() as conn:
        for column, value in columns.items():
            cast = "cast(:v as jsonb)" if column in ("cart_contents", "messages") else ":v"
            await conn.execute(text(f"update sales_conversation set {column} = {cast} where id = :i"),
                               {"v": json.dumps(value) if cast != ":v" else value, "i": shop.id})


async def _schedule(shop, **extra):
    assert await followups.after_turn(turn(shop.id, **extra), now=T0) is True


async def _usage(shop):
    from sqlalchemy import text

    loop = asyncio.get_running_loop()  # tasks of earlier tests belong to other loops
    await asyncio.gather(*[task for task in list(llm_usage._pending) if task.get_loop() is loop])
    async with shop.engine.connect() as conn:
        return (await conn.execute(text(
            "select feature, model, cost_usd, reference, agent_instance_id from llm_usage where tenant_id = :t"),
            {"t": shop.tenant_id})).all()


@needs_db
async def test_it_is_sent_once_when_due_and_counts_as_a_turn(shop):
    await _schedule(shop)
    assert due_at(shop.redis, shop.id) == T0 + timedelta(minutes=60)
    assert await followups.send_due(now=T0 + timedelta(minutes=59)) == 0 and shop.sent == []

    assert await followups.send_due(now=T0 + timedelta(minutes=60)) == 1
    assert shop.sent[0]["to"] == shop.customer and shop.sent[0]["from"] == shop.agent_phone
    assert "por Bs 160.00" in shop.sent[0]["body"] and "$" not in shop.sent[0]["body"]
    state, cart, messages = await _stored(shop)
    assert state == "cart_building" and cart["items"] == ITEMS and cart["followup_sent_at"]
    assert messages[-1]["role"] == "assistant" and messages[-1]["action_type"] == "cart_reminder"
    assert messages[-1]["content"] == shop.sent[0]["body"] and messages[-1]["message_sid"] == "wamid.1"
    rows = await _usage(shop)
    assert [(r[0], r[1], r[2], r[3], r[4]) for r in rows] == [("sales.followup", "none", 0, "wamid.1", shop.agent_id)]

    assert await followups.send_due(now=T0 + timedelta(minutes=120)) == 0
    # Once per purchase cycle: the next turn schedules nothing, also for the payment step
    for state in ("cart_building", "awaiting_receipt"):
        assert await followups.after_turn(turn(shop.id, state=state, cart=cart), now=T0) is False
    assert len(shop.sent) == 1 and shop.redis.sets[followups.DUE_KEY] == {}


@needs_db
async def test_the_payment_reminder_has_its_own_delay_and_the_business_text(shop):
    from sqlalchemy import text

    custom = {"conversation_settings": {"followup": {"enabled": True, "payment_minutes": 30,
                                                     "text": "Te esperamos: {total}"}}}
    async with shop.engine.begin() as conn:
        await conn.execute(text("update agent_instance set configuration = cast(:c as jsonb) where id = :i"),
                           {"c": json.dumps(custom), "i": shop.agent_id})
    cart = {"items": ITEMS, "payment_method": "qr"}
    await _change(shop, current_state="awaiting_receipt", cart_contents=cart)
    await _schedule(shop, state="awaiting_receipt", cart=cart, config=custom)
    assert due_at(shop.redis, shop.id) == T0 + timedelta(minutes=30)
    assert await followups.send_due(now=T0 + timedelta(minutes=30)) == 1
    assert shop.sent[0]["body"] == "Te esperamos: Bs 160.00"
    assert (await _stored(shop))[2][-1]["action_type"] == "payment_reminder"


@needs_db
@pytest.mark.parametrize("change", [
    {"current_state": "paused"},
    {"current_state": "order_completed"},
    {"current_state": "browsing"},
    {"active": False},
    {"cart_contents": {}},
    {"messages": [{"role": "user", "content": "ya no", "timestamp": (T0 + timedelta(minutes=5)).isoformat()}]},
])
async def test_not_sent_when_the_conversation_moved_on(shop, change):
    await _schedule(shop)
    await _change(shop, **change)
    assert await followups.send_due(now=T0 + timedelta(minutes=60)) == 0
    assert shop.sent == [] and shop.redis.sets[followups.DUE_KEY] == {} and shop.redis.values == {}


@needs_db
async def test_not_sent_once_24_hours_passed(shop):
    await _schedule(shop)
    assert await followups.send_due(now=T0 + timedelta(hours=24, minutes=1)) == 0
    assert shop.sent == [] and shop.redis.sets[followups.DUE_KEY] == {}


@needs_db
async def test_not_sent_to_who_asked_not_to_be_written(shop):
    messages = [{"role": "user", "content": "no me escriban más", "timestamp": (T0 - timedelta(days=3)).isoformat()},
                {"role": "user", "content": "quiero 2 poleras", "timestamp": T0.isoformat()}]
    await _change(shop, messages=messages)
    await _schedule(shop)
    assert await followups.send_due(now=T0 + timedelta(minutes=60)) == 0 and shop.sent == []


@needs_db
async def test_not_sent_after_the_business_turns_it_off(shop):
    from sqlalchemy import text

    await _schedule(shop)
    async with shop.engine.begin() as conn:
        await conn.execute(text("update agent_instance set configuration = '{}'::jsonb where id = :i"),
                           {"i": shop.agent_id})
    assert await followups.send_due(now=T0 + timedelta(minutes=60)) == 0 and shop.sent == []


@needs_db
@pytest.mark.parametrize("attribute,value", [("plan", "blocked"), ("limited", "business")])
async def test_not_sent_over_the_plan_or_rate_limit(shop, attribute, value):
    await _schedule(shop)
    setattr(shop, attribute, value)
    assert await followups.send_due(now=T0 + timedelta(minutes=60)) == 0
    assert shop.sent == [] and await _usage(shop) == []


@needs_db
@pytest.mark.parametrize("attribute,value", [("busy", True), ("queued", 1)])
async def test_it_waits_while_the_customer_is_being_answered(shop, attribute, value):
    await _schedule(shop)
    setattr(shop, attribute, value)
    now = T0 + timedelta(minutes=60)
    assert await followups.send_due(now=now) == 0 and shop.sent == []
    assert due_at(shop.redis, shop.id) == now + timedelta(seconds=followups.RETRY_SECONDS)
    setattr(shop, attribute, type(value)())
    assert await followups.send_due(now=now + timedelta(seconds=61)) == 1


@needs_db
async def test_outside_hours_it_waits_for_the_morning(shop):
    evening = datetime(2026, 12, 2, 0, 30)  # 20:30 in La Paz
    await _change(shop, messages=[{"role": "user", "content": "2 poleras", "timestamp": evening.isoformat()}])
    assert await followups.after_turn(turn(shop.id), now=evening) is True
    assert await followups.send_due(now=evening + timedelta(minutes=60)) == 0 and shop.sent == []
    assert due_at(shop.redis, shop.id) == datetime(2026, 12, 2, 12, 0)  # 08:00
    assert await followups.send_due(now=datetime(2026, 12, 2, 12, 0)) == 1


@needs_db
async def test_dropped_when_the_next_opening_is_past_24_hours(shop):
    from sqlalchemy import text

    closed = {**ON, "business_hours": {"enabled": True, "schedule": {"friday": {"open": "09:00", "close": "18:00"}}}}
    async with shop.engine.begin() as conn:
        await conn.execute(text("update agent_instance set configuration = cast(:c as jsonb) where id = :i"),
                           {"c": json.dumps(closed), "i": shop.agent_id})
    await _schedule(shop)
    assert await followups.send_due(now=T0 + timedelta(minutes=60)) == 0
    assert shop.sent == [] and shop.redis.sets[followups.DUE_KEY] == {}


@needs_db
async def test_a_failed_send_is_not_retried_and_marks_nothing(shop, monkeypatch):
    async def broken(**kwargs):
        raise RuntimeError("evolution down")

    monkeypatch.setattr(followups, "send_whatsapp_message", broken)
    await _schedule(shop)
    assert await followups.send_due(now=T0 + timedelta(minutes=60)) == 0
    _, cart, messages = await _stored(shop)
    assert "followup_sent_at" not in cart and len(messages) == 2
    assert shop.redis.sets[followups.DUE_KEY] == {} and await _usage(shop) == []


@needs_db
async def test_a_bank_qr_just_paid_is_not_reminded(shop, monkeypatch):
    cart = {"items": ITEMS, "payment_method": "qr", "bank_qr": {"alias": "A1", "status": "pending"}}
    await _change(shop, current_state="awaiting_receipt", cart_contents=cart)
    await _schedule(shop, state="awaiting_receipt", cart=cart)

    async def paid(alias, source):
        return "recorded"

    monkeypatch.setattr(followups.bank_qr, "is_configured", lambda: True)
    monkeypatch.setattr(followups.bank_qr, "check_and_confirm", paid)
    assert await followups.send_due(now=T0 + timedelta(minutes=30)) == 0 and shop.sent == []


@needs_db
async def test_a_turn_that_ends_elsewhere_removes_the_pending_one(shop):
    for last in (turn(shop.id, state="paused"), turn(shop.id, state="order_completed"),
                 turn(shop.id, error="boom"), turn(shop.id, halted="plan_limit")):
        await _schedule(shop)
        assert await followups.after_turn(last, now=T0) is False
        assert shop.redis.sets[followups.DUE_KEY] == {} and shop.redis.values == {}


@needs_db
async def test_a_turn_saved_after_the_reminder_keeps_the_mark(shop, monkeypatch):
    from app.schemas.pipeline import PipelineContext
    from app.services.pipeline.stages.response_generator import ResponseGeneratorStage

    async def forget(key):
        return True

    monkeypatch.setattr("app.core.redis_client.cache_delete", forget)
    await _change(shop, cart_contents={"items": ITEMS, "followup_sent_at": T0.isoformat()})
    context = PipelineContext(message_sid="m2", sender_phone=shop.customer, recipient_phone=shop.agent_phone,
                              message_body="una más", tenant_id=shop.tenant_id, conversation_id=shop.id)
    context.cart_contents = {"items": ITEMS}  # as read before the reminder
    await ResponseGeneratorStage()._save_messages_to_conversation(context)
    assert (await _stored(shop))[1]["followup_sent_at"] == T0.isoformat()
