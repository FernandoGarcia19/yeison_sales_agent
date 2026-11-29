"""Voice notes, product photos and the shared location (Y-72)."""

import asyncio
import os
from decimal import Decimal
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://unused/unused")

import pytest  # noqa: E402

from app.api.v1 import webhooks  # noqa: E402
from app.core import simulation  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.integrations.whatsapp import evolution  # noqa: E402
from app.schemas.pipeline import ConversationState, PipelineContext  # noqa: E402
from app.services import batch_manager, delivery, llm_usage, product_photos, transcription  # noqa: E402
from app.services import location as shared_location  # noqa: E402
from app.services.pipeline.stages.action_executor import ActionExecutorStage  # noqa: E402
from app.services.pipeline.stages.transcription import TranscriptionStage  # noqa: E402


def _evolution(message):
    return {"event": "messages.upsert", "instance": "yeison-12-ab12",
            "data": {"key": {"remoteJid": "59170000001@s.whatsapp.net", "fromMe": False, "id": "3EB0VOZ"},
                     "pushName": "Ana", "message": message}}


def _context(**over):
    values = {"message_sid": "m1", "sender_phone": "+59170000001", "recipient_phone": "+59160000000",
              "message_body": "", "tenant_id": 3, "agent_instance_id": 22, "conversation_id": 9}
    values.update(over)
    return PipelineContext(**values)


# --- what arrives from WhatsApp -----------------------------------------------------------------

def test_a_voice_note_is_not_taken_for_a_receipt():
    data = evolution.normalize_evolution_webhook_payload(_evolution(
        {"audioMessage": {"seconds": 7, "fileLength": "11234", "mimetype": "audio/ogg; codecs=opus", "ptt": True}}))
    assert data.get_media_urls() == []  # before Y-72 it went here and became the payment proof
    assert data.voice_notes == [{"url": "evolution-media://yeison-12-ab12/3EB0VOZ", "seconds": 7, "bytes": 11234,
                                 "mimetype": "audio/ogg"}]


def test_a_shared_location_becomes_the_message_and_its_link():
    data = evolution.normalize_evolution_webhook_payload(_evolution({"locationMessage": {
        "degreesLatitude": -16.5, "degreesLongitude": -68.15, "name": "Mi casa", "address": "Calle 21, Calacoto"}}))
    assert data.location["maps_url"] == "https://www.google.com/maps?q=-16.500000,-68.150000"
    assert data.Latitude == "-16.5" and "Calle 21, Calacoto" in data.body and data.location["maps_url"] in data.body
    assert shared_location.from_coordinates(None, 3) is None and shared_location.from_coordinates(0, 0) is None
    assert shared_location.from_coordinates(-95, 10) is None


def test_twilio_audio_media_is_a_voice_note():
    form = {"MediaUrl0": "https://api.twilio.com/2010/Media/ME1", "MediaContentType0": "audio/ogg",
            "MediaUrl1": "https://api.twilio.com/2010/Media/ME2", "MediaContentType1": "image/jpeg"}
    assert webhooks._build_form_media_urls(form) == ["https://api.twilio.com/2010/Media/ME2"]
    assert webhooks._build_form_voice_notes(form) == [
        {"url": "https://api.twilio.com/2010/Media/ME1", "seconds": None, "bytes": None, "mimetype": "audio/ogg"}]


def test_each_voice_note_keeps_its_place_in_the_batch():
    messages = [
        {"message_sid": "a", "body": "hola", "received_at": 1.0},
        {"message_sid": "b", "body": "", "received_at": 2.0, "voice_notes": [{"url": "u1", "seconds": 4}]},
        {"message_sid": "c", "body": "y otra cosa", "received_at": 3.0, "voice_notes": [{"url": "u2"}],
         "location": {"latitude": -16.5, "longitude": -68.1, "maps_url": "m"}},
    ]
    context = batch_manager.build_batch_context(messages, "+591700", "+591800")
    assert context.message_body == "hola\n⟦voz:0⟧\ny otra cosa\n⟦voz:1⟧"
    assert [n["slot"] for n in context.voice_notes] == ["⟦voz:0⟧", "⟦voz:1⟧"]
    assert context.location["maps_url"] == "m" and context.media_urls == []


# --- transcription ------------------------------------------------------------------------------

async def test_the_text_of_each_note_goes_in_its_slot(monkeypatch):
    async def fake(context, note):
        return {"u1": "mándame foto de la polera negra"}.get(note["url"])  # u2 cannot be heard

    monkeypatch.setattr(transcription, "transcribe", fake)
    context = batch_manager.build_batch_context([
        {"message_sid": "a", "body": "hola", "received_at": 1.0},
        {"message_sid": "b", "body": "", "received_at": 2.0, "voice_notes": [{"url": "u1"}]},
        {"message_sid": "c", "body": "", "received_at": 3.0, "voice_notes": [{"url": "u2"}]},
    ], "+591700", "+591800")
    await transcription.apply(context)
    assert context.message_body == "hola\nmándame foto de la polera negra"
    assert (context.voice_heard, context.voice_unheard, context.voice_notes) == (1, 1, [])
    assert [m["body"] for m in context.batch_messages] == [
        "hola", "🎤 mándame foto de la polera negra", "🎤 " + transcription.UNHEARD]


class _FakeTranscriptions:
    def __init__(self):
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(text=" Quiero dos poleras negras ", usage={"input_tokens": 90, "output_tokens": 8})


@pytest.fixture
def fake_openai(monkeypatch):
    fake = _FakeTranscriptions()
    monkeypatch.setattr(transcription, "_openai", lambda: SimpleNamespace(audio=SimpleNamespace(transcriptions=fake)))
    rows = []

    async def write(row):
        rows.append(row)

    monkeypatch.setattr(llm_usage, "_write", write)
    return fake, rows


async def test_a_note_is_transcribed_and_charged_by_the_minute(monkeypatch, fake_openai):
    fake, rows = fake_openai

    async def download(note, agent_phone):
        return b"OggS" + b"\0" * 1000, "audio/ogg"

    monkeypatch.setattr(transcription, "_download", download)
    context = _context()
    text = await transcription.transcribe(context, {"url": "evolution-media://i/1", "seconds": 30})
    await asyncio.sleep(0)
    assert text == "Quiero dos poleras negras"
    assert fake.calls[0]["language"] == "es" and fake.calls[0]["file"][0] == "nota.ogg"
    assert rows[0]["feature"] == "sales.transcription" and rows[0]["tenant_id"] == 3
    assert rows[0]["cost_usd"] == Decimal("0.0015")  # 30 s at USD 0.003 per minute
    assert (rows[0]["input_tokens"], rows[0]["output_tokens"]) == (90, 8)


async def test_notes_over_the_limits_never_reach_the_model(monkeypatch, fake_openai):
    fake, rows = fake_openai
    downloads = []

    async def download(note, agent_phone):
        downloads.append(note)
        return b"x" * (settings.voice_max_bytes + 1), "audio/ogg"

    monkeypatch.setattr(transcription, "_download", download)
    too_long = {"url": "evolution-media://i/1", "seconds": settings.voice_max_seconds + 1}
    assert await transcription.transcribe(_context(), too_long) is None
    assert downloads == []  # rejected by its length, before downloading
    assert await transcription.transcribe(_context(), {"url": "evolution-media://i/2", "seconds": 20}) is None
    assert len(downloads) == 1 and fake.calls == [] and rows == []  # too heavy: no model, no charge


async def test_a_failing_download_is_an_unheard_note(monkeypatch, fake_openai):
    async def download(note, agent_phone):
        raise RuntimeError("Evolution is down")

    monkeypatch.setattr(transcription, "_download", download)
    assert await transcription.transcribe(_context(), {"url": "evolution-media://i/1", "seconds": 5}) is None


async def test_a_turn_of_only_an_unheard_note_asks_to_write_it(monkeypatch):
    sent, saved = [], []

    async def unheard(context, note):
        return None

    async def send(to, body, from_number, media_url=None):
        sent.append(body)
        return "wamid.1"

    async def save(self, context):
        saved.append(context.history_body)

    from app.services.pipeline.stages import response_generator
    from app.services.pipeline.stages import transcription as stage_module

    monkeypatch.setattr(transcription, "transcribe", unheard)
    monkeypatch.setattr(stage_module, "send_whatsapp_message", send)
    monkeypatch.setattr(response_generator.ResponseGeneratorStage, "_save_messages_to_conversation", save)
    context = batch_manager.build_batch_context(
        [{"message_sid": "a", "body": "", "received_at": 1.0, "voice_notes": [{"url": "u"}]}], "+591700", "+591800")
    context.tenant_id = 3
    context = await TranscriptionStage().process(context)
    assert context.halted == "voice_unheard" and sent == [transcription.ASK_TO_WRITE]
    assert saved == ["🎤 " + transcription.UNHEARD]  # the inbox shows there was a voice note


async def test_the_test_chat_simulates_the_note_without_a_model():
    run = simulation.SimulationRun(tenant_id=3, agent_id=22, session_factory=None, customer_phone="sim1")
    token = simulation.activate(run)
    try:
        note = {"url": transcription.SIMULATED_SCHEME, "text": "¿tienen la polera negra?"}
        assert await transcription.transcribe(_context(), note) == "¿tienen la polera negra?"
    finally:
        simulation.deactivate(token)


# --- product photos -----------------------------------------------------------------------------

@pytest.mark.parametrize("message", ["Mándame foto de la polera negra", "¿tienes fotos?", "muéstrame la negra",
                                     "¿cómo se ve puesta?", "quiero ver los modelos", "me pasas una imagen"])
def test_asking_to_see_a_product(message):
    assert product_photos.asks_for_photos(message)


@pytest.mark.parametrize("message", ["¿cuánto cuesta la polera?", "quiero 2", "¿cómo es el pago?", "a ver, dale"])
def test_not_asking_for_photos(message):
    assert not product_photos.asks_for_photos(message)


def test_only_photos_of_the_business_itself_are_sent():
    own = {"id": 1, "name": "Polera negra", "image": "tenants/3/inventory/1/image-a1.jpg"}
    other = {"id": 2, "name": "Polera ajena", "image": "tenants/2/inventory/2/image-b2.jpg"}
    tricky = {"id": 4, "name": "Polera", "image": "tenants/33/inventory/4/image.jpg"}
    no_photo = {"id": 5, "name": "Gorra"}
    assert product_photos.with_photo([own, other, tricky, no_photo], tenant_id=3) == [own]
    assert product_photos.owned_key(own, None) is None


async def test_the_model_chooses_and_the_code_checks_the_ids(monkeypatch):
    products = [{"id": i, "name": f"Polera {i}", "image": f"tenants/3/inventory/{i}/x.jpg"} for i in range(1, 6)]

    class Completions:
        async def create(self, **kwargs):
            content = '{"ids": [99, 4, "2", 4, 1, 3]}'  # 99 is not a candidate, 4 twice
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=None)

    monkeypatch.setattr(llm_usage, "record", lambda *a, **k: None)
    client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    chosen = await product_photos.choose(_context(message_body="fotos"), products, client)
    assert [p["id"] for p in chosen] == [4, 2, 1]  # at most 3, only known ids
    assert await product_photos.choose(_context(), products[:1], client) == products[:1]  # one: no model call


async def test_each_photo_goes_with_its_name_and_price(monkeypatch):
    sent = []

    async def send(to, body, from_number, media_url=None):
        sent.append((body, media_url))
        return "wamid"

    from app.integrations.whatsapp import client as whatsapp_client

    monkeypatch.setattr(whatsapp_client, "send_whatsapp_message", send)
    monkeypatch.setattr(product_photos, "signed_url", lambda key: f"https://r2.example/{key}?sig=1")
    products = [{"id": 1, "name": "Polera negra", "price": "80.00", "image": "tenants/3/inventory/1/a.jpg"},
                {"id": 2, "name": "Ajena", "price": "10", "image": "tenants/2/inventory/2/b.jpg"}]
    result = await product_photos.send(_context(), products, "BOB")
    assert result == [{"id": 1, "name": "Polera negra"}]
    assert sent == [("*Polera negra* — Bs 80.00", "https://r2.example/tenants/3/inventory/1/a.jpg?sig=1")]


async def test_no_photo_means_the_reply_says_so(monkeypatch):
    context = _context(message_body="mándame foto de la gorra", relevant_products=[{"id": 5, "name": "Gorra"}])
    context.action_result = {"products": context.relevant_products}
    await ActionExecutorStage()._maybe_send_photos(context)
    assert context.action_result["photos"] == "none" and context.photos_sent == []


# --- location as the delivery address -----------------------------------------------------------

def test_a_shared_location_fills_the_delivery_address():
    shared = shared_location.from_coordinates(-16.52, -68.11, None, "Calle 21 de Calacoto")
    context = _context(location=shared, current_state=ConversationState.CART_BUILDING,
                       agent_config={"delivery": delivery.from_operations(
                           {"delivery": {"enabled": True, "zones": "La Paz"}, "pickup": {"enabled": True}})})
    stage = ActionExecutorStage()
    stage._note_location(context)
    assert context.cart_contents["delivery_method"] == delivery.DELIVERY  # «send it here»
    required = delivery.requirements(context.agent_config, context.cart_contents)
    assert delivery.ADDRESS_FIELD in required
    stage._fill_address_from_location(context, required)
    assert context.checkout_data[delivery.ADDRESS_FIELD] == (
        "Calle 21 de Calacoto — https://www.google.com/maps?q=-16.520000,-68.110000")
    assert context.cart_contents["checkout_data"] is context.checkout_data
    assert delivery.NAME_FIELD not in context.checkout_data


def test_a_location_does_not_answer_the_service_modality_or_override_pickup():
    assert not delivery.is_address_field(delivery.MODALITY_FIELD)
    assert not delivery.is_address_field(delivery.METHOD_FIELD)
    assert delivery.is_address_field("Ubicación para el envío")
    shared = shared_location.from_coordinates(-16.52, -68.11)
    pickup_only = _context(location=shared, current_state=ConversationState.BROWSING, agent_config={
        "delivery": delivery.from_operations({"delivery": {"enabled": False}, "pickup": {"enabled": True}})})
    ActionExecutorStage()._note_location(pickup_only)
    assert "delivery_method" not in pickup_only.cart_contents  # the shop does not deliver
    assert pickup_only.cart_contents["delivery_location"] == shared  # kept anyway
    assert shared_location.address_value(shared).startswith("Ubicación compartida: https://www.google.com/maps")
