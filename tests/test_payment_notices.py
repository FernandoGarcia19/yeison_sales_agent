"""
The payment steps must not break on an order line without price or quantity, and a QR that cannot be
sent must not leave the order stuck.

What happened (2026-11-24, production): a customer sent the payment proof for a service without
stock. The order line had "quantity": None, the WhatsApp notice to the supervisor multiplied
`float * None` and the whole step failed: the supervisor never got the proof to approve it.
The panel also lets a business switch on «Pago con QR» without uploading the image: the customer
chose QR and the order stayed stuck after «tuvimos un problema al enviar el QR».
"""

from types import SimpleNamespace

import pytest

from app.core.money import line
from app.schemas.pipeline import ConversationState, IntentType, PipelineContext
from app.services import notification_service, telegram_service
from app.services.notification_service import NotificationService
from app.services.pipeline.stages import action_executor as executor_module
from app.services.pipeline.stages.action_executor import ActionExecutorStage
from app.services.pipeline.stages.response_generator import ResponseGeneratorStage

SERVICE_LINE = {"name": "Corte de cabello", "price": "60.00", "quantity": None}


# --- order lines -------------------------------------------------------------------------------


@pytest.mark.parametrize("item, expected", [
    ({"price": "60.00", "quantity": 2}, (60.0, 2)),
    (SERVICE_LINE, (60.0, 1)),
    ({"price": None, "quantity": "3"}, (0.0, 3)),
    ({"price": "gratis", "quantity": "muchos"}, (0.0, 1)),
    ({"price": 10, "quantity": 0}, (10.0, 1)),
    ({}, (0.0, 1)),
])
def test_an_order_line_always_has_a_price_and_a_quantity(item, expected):
    assert line(item) == expected


@pytest.fixture
def whatsapp(monkeypatch):
    sent = []

    async def fake_send(to, body, from_number, media_url=None):
        sent.append({"to": to, "body": body, "media_url": media_url})
        return "SM1"

    monkeypatch.setattr(notification_service, "send_whatsapp_message", fake_send)
    return sent


async def test_the_payment_proof_reaches_the_supervisor_for_a_service_without_stock(whatsapp):
    ok = await NotificationService.forward_payment_proof_to_supervisor(
        supervisor_number="+59170000002", agent_phone="+59170000009", customer_phone="+59170000001",
        customer_name="Ana", products=[SERVICE_LINE], proof_presigned_url="https://r2/proof.jpg",
        currency="BOB",
    )
    assert ok
    assert "Bs 60.00 x 1 = Bs 60.00" in whatsapp[0]["body"]
    assert "TOTAL: Bs 60.00" in whatsapp[0]["body"]


async def test_the_sale_notice_reaches_the_supervisor_for_a_service_without_stock(whatsapp):
    ok = await NotificationService.notify_sale_completed(
        supervisor_number="+59170000002", agent_phone="+59170000009", customer_phone="+59170000001",
        customer_name="Ana", products=[SERVICE_LINE], currency="BOB",
    )
    assert ok
    assert "TOTAL: Bs 60.00" in whatsapp[0]["body"]


@pytest.fixture
def telegram(monkeypatch):
    posts = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, data=None, json=None, files=None):
            posts.append(data or json)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True})

    monkeypatch.setattr(telegram_service.settings, "telegram_bot_token", "test-token")
    monkeypatch.setattr(telegram_service.httpx, "AsyncClient", FakeClient)
    return posts


async def test_the_telegram_approval_request_shows_a_service_without_stock(telegram):
    sale = {"phone": "+59170000001", "items": [SERVICE_LINE], "total_price": "Bs 60.00", "currency": "BOB"}
    await telegram_service.send_payment_approval_request("123", sale, b"img", "image/jpeg")
    await telegram_service.send_purchase_intent_notification("123", sale)
    assert len(telegram) == 2
    for post in telegram:
        text = post.get("caption") or post.get("text")
        assert "Corte de cabello x1 @ Bs 60.00" in text


def test_without_a_cart_the_matched_products_count_one_unit_each():
    context = SimpleNamespace(cart_contents={}, relevant_products=[
        {"name": "Chompa", "price": "320.00", "quantity": 25},  # 25 is the stock, not the order
        {"name": "Corte", "price": "60.00", "quantity": None},
    ])
    items = ActionExecutorStage._order_items(context)
    assert [i["quantity"] for i in items] == [1, 1]
    assert context.relevant_products[0]["quantity"] == 25  # the catalogue is not touched

    context.cart_contents = {"items": [{"name": "Chompa", "price": "320.00", "quantity": 2}]}
    assert ActionExecutorStage._order_items(context) == context.cart_contents["items"]


# --- a QR that cannot be sent --------------------------------------------------------------------


def _context(**extra):
    context = PipelineContext(message_sid="m1", sender_phone="+59170000001", recipient_phone="+59170000009",
                              message_body="Pago con QR", conversation_history=[],
                              agent_config={"tenant_info": {"currency": "BOB"}}, agent_instance_id=22, tenant_id=2)
    context.intent, context.current_state = IntentType.UNKNOWN, ConversationState.AWAITING_PAYMENT_METHOD
    context.cart_contents = {"items": [{"name": "Chompa", "price": "320.00", "quantity": 1}]}
    for key, value in extra.items():
        setattr(context, key, value)
    return context


@pytest.fixture
def agent(monkeypatch):
    """The agent's sales_process as the database returns it."""
    holder = SimpleNamespace(sales_process={})

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, stmt):
            found = SimpleNamespace(configuration={"sales_process": holder.sales_process})
            return SimpleNamespace(scalar_one_or_none=lambda: found)

    monkeypatch.setattr(executor_module, "get_session_factory", lambda: Session)
    return holder


@pytest.fixture
def stage(monkeypatch):
    stage = ActionExecutorStage()
    stage.calls = []

    async def no_image(context):
        return ""

    async def physical(context):
        stage.calls.append("physical")
        context.action_type = "physical_payment_initiated"
        context.action_result = {"action": "physical_payment_initiated"}

    async def handoff(context, reason="Cliente solicitó hablar con una persona"):
        stage.calls.append(("handoff", reason))
        context.action_type = "handoff_request"
        context.current_state = ConversationState.PAUSED
        context.action_result = {"action": "handoff", "notified": True}

    monkeypatch.setattr(stage, "_get_qr_payment_url", no_image)
    monkeypatch.setattr(stage, "_handle_physical_payment_flow", physical)
    monkeypatch.setattr(stage, "_handle_handoff_request", handoff)
    return stage


async def test_qr_without_an_image_is_not_offered(stage, agent):
    agent.sales_process = {"QR_payment": True, "physical_payment": True}
    methods = await stage._get_payment_methods_enabled(_context())
    assert methods["qr"] is False and methods["physical"] is True

    agent.sales_process = {"QR_payment": True, "QR_code": "tenants/2/qr.png", "physical_payment": True}
    methods = await stage._get_payment_methods_enabled(_context())
    assert methods["qr"] is True


async def test_a_qr_that_cannot_be_sent_goes_on_as_a_cash_order(stage, agent):
    agent.sales_process = {"QR_payment": True, "physical_payment": True}
    context = _context()
    await stage._handle_qr_payment_flow(context)
    assert stage.calls == ["physical"]
    assert context.action_result["qr_unavailable"] is True

    assert "EL QR NO ESTÁ DISPONIBLE" in ResponseGeneratorStage()._build_user_prompt(context)


async def test_without_cash_payment_a_person_takes_over(stage, agent):
    agent.sales_process = {"QR_payment": True}
    context = _context()
    await stage._handle_qr_payment_flow(context)
    assert stage.calls == [("handoff", "No se pudo enviar el QR de pago al cliente")]
    assert context.current_state == ConversationState.PAUSED
    assert context.action_type == "qr_payment_failed"
    assert context.action_result["qr_failed"] is True
    assert "NO SE PUDO ENVIAR EL QR" in ResponseGeneratorStage()._build_user_prompt(context)
    # If the model is down too, the customer still gets the fixed reply that a person will write
    assert "una persona del equipo" in ResponseGeneratorStage()._generate_fallback_response(context)
