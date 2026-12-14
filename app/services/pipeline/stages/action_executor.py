"""
Action executor stage - executes actions based on intent.
"""

import json
from typing import Optional, List
from sqlalchemy import select, text, update
from datetime import datetime, timedelta

from openai import AsyncOpenAI

from app.schemas.pipeline import PipelineContext, IntentType, ConversationState
from app.services.pipeline.base import BasePipelineStage
from app.services.notification_service import NotificationService
from app.models import Lead, SalesConversation
from app.core.database import get_session_factory
from app.core import simulation
from app.core.config import settings
from app.core.money import line, money
from app.services import approvers, bank_qr, cart, delivery, handoff, invoice_request, llm_usage, purchase_confirmation
from app.services import location as shared_location
from app.services import product_photos
from app.services.pipeline.llm_models import model_for, request_options
from app.services.customers import ensure_customer


# Before payment the cart can still change (Y-56)
CART_STATES = (
    ConversationState.CART_BUILDING,
    ConversationState.FULFILLMENT_COORD,
    ConversationState.AWAITING_PAYMENT_METHOD,
)


class ActionExecutorStage(BasePipelineStage):
    """
    Stage 5: Execute actions based on classified intent.

    Actions:
    - Check inventory availability
    - Create/update lead (via main backend API)
    - Schedule appointment (via main backend API)
    - Send product information
    - Log interaction
    """

    def __init__(self):
        super().__init__()
        self._client: Optional[AsyncOpenAI] = None

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            if settings.use_openrouter:
                self._client = AsyncOpenAI(
                    api_key=settings.openrouter_api_key,
                    base_url="https://openrouter.ai/api/v1"
                )
            else:
                self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        return self._client

    async def process(self, context: PipelineContext) -> PipelineContext:
        """Execute action based on intent."""

        self.log_info(
            "executing_action",
            intent=context.intent.value if context.intent else None,
            action_type=context.action_type
        )

        # A person took over this customer: stay quiet until resumed or the pause ends (Y-58)
        if context.current_state == ConversationState.PAUSED:
            if handoff.is_paused(context.cart_contents):
                context.action_type = "paused"
                context.action_result = {"action": "paused"}
                context.response_already_sent = True
                context.response_text = None
                return context
            context.current_state = ConversationState(handoff.resume(context.cart_contents))

        settings_ = (context.agent_config or {}).get("conversation_settings") or {}
        if context.intent == IntentType.HANDOFF_REQUEST or handoff.asks_for_person(
            context.message_body, settings_.get("handoff_to_human_keywords")
        ):
            await self._handle_handoff_request(context)
            return context

        # A cart left untouched too long is dropped; the reply welcomes the customer back (Y-58)
        stale_cart = context.current_state in CART_STATES and self._cart_is_stale(context)
        if stale_cart:
            self._clear_cart(context)

        await self._note_invoice_request(context)
        self._note_delivery_method(context)
        self._note_location(context)

        # Changes to the cart before paying: add, change, remove or cancel (Y-56)
        if (
            context.current_state in CART_STATES
            and context.cart_contents.get("items")
            and context.action_type != "payment_proof_received"
            and cart.might_edit(context.message_body, self._cart_catalogue(context))
            and await self._handle_cart_edit(context)
        ):
            self.log_info("action_executed", action_type=context.action_type)
            return context

        # If the customer is choosing between payment methods, intercept before normal routing.
        if context.current_state == ConversationState.AWAITING_PAYMENT_METHOD:
            await self._handle_payment_method_selection(context)
            return context

        # If waiting for payment proof, only allow payment_proof_received through
        if context.current_state == ConversationState.AWAITING_RECEIPT:
            charge = bank_qr.pending_charge(context.cart_contents)
            if charge and await self._bank_qr_paid(context, charge):
                return context
            if (charge and context.action_type != "payment_proof_received" and bank_qr.is_expired(charge)
                    and await self._handle_bank_qr_flow(context, renewed=True)):
                # The QR expired unpaid: a new one for the same total (the old one is still checked)
                return context
            if charge and context.action_type != "payment_proof_received":
                context.action_type = "awaiting_bank_payment"
                context.action_result = {
                    "action": "awaiting_bank_payment",
                    "amount": bank_qr.amount_label(charge.get("amount", 0), charge.get("currency", "BOB")),
                }
                return context
            if context.action_type != "payment_proof_received":
                proof_submitted = context.cart_contents.get("payment_proof_submitted", False)
                if proof_submitted:
                    context.action_type = "payment_review_pending"
                    context.action_result = {"action": "payment_review_pending"}
                else:
                    context.action_type = "awaiting_receipt_reminder"
                    context.action_result = {"action": "awaiting_receipt_reminder"}
                self.log_info("awaiting_receipt_non_proof_message", action_type=context.action_type)
                return context

        # If actively collecting checkout data, handle extraction/completion first.
        # Skip if action is already payment_proof_received — let it fall through to its handler.
        if context.current_state == ConversationState.FULFILLMENT_COORD and context.action_type != "payment_proof_received":
            await self._handle_checkout_collection(context)
            if context.action_result is not None:
                self.log_info("action_executed", action_type=context.action_type)
                return context

        # Check if this is a payment proof submission (special case)
        if context.action_type == "payment_proof_received":
            await self._handle_payment_proof_received(context)
        
        # "Sí" / "dale" right after the agent offered the order: the classifier sees no
        # purchase in two letters, but the customer is closing it
        elif (
            context.intent != IntentType.PURCHASE_INTENT
            and context.current_state in (None, ConversationState.BROWSING, ConversationState.CART_BUILDING)
            and purchase_confirmation.confirms_offer(context.message_body, context.conversation_history)
        ):
            context.intent = IntentType.PURCHASE_INTENT
            await self._handle_purchase_intent(context)

        # Route to appropriate action based on intent
        elif context.intent == IntentType.PRODUCT_INQUIRY:
            await self._handle_product_inquiry(context)
        
        elif context.intent == IntentType.PRICING_QUESTION:
            await self._handle_pricing_question(context)
        
        elif context.intent == IntentType.AVAILABILITY_CHECK:
            await self._handle_availability_check(context)
        
        elif context.intent == IntentType.PURCHASE_INTENT:
            await self._handle_purchase_intent(context)
        
        elif context.intent == IntentType.GREETING:
            await self._handle_greeting(context)
        
        elif context.intent == IntentType.CLOSING:
            await self._handle_closing(context)
        
        elif context.intent == IntentType.HANDOFF_REQUEST:
            await self._handle_handoff_request(context)
        
        else:
            await self._handle_general_question(context)

        await self._maybe_send_photos(context)

        if stale_cart:
            context.action_result = {**(context.action_result or {}), "previous_order_discarded": True}

        self.log_info(
            "action_executed",
            action_type=context.action_type
        )

        return context

    def _note_delivery_method(self, context: PipelineContext) -> None:
        """«Paso a recogerlo» / «envíamelo a casa»: how the order leaves the shop decides what is asked."""
        if context.current_state not in (None, ConversationState.BROWSING, *CART_STATES):
            return
        if delivery.only_services(context.cart_contents):
            return  # a service is not delivered: «a domicilio» is its modality (Y-103)
        method = delivery.detect_method(context.message_body)
        options = (context.agent_config or {}).get("delivery") or delivery.from_operations(None)
        if method and method in delivery.methods(options):
            context.cart_contents["delivery_method"] = method

    def _note_location(self, context: PipelineContext) -> None:
        """A shared location (Y-72) is kept for the delivery and means «send it to me», if the shop delivers."""
        if not context.location:
            return
        context.cart_contents[shared_location.CART_KEY] = context.location
        if context.current_state not in (None, ConversationState.BROWSING, *CART_STATES):
            return
        if delivery.only_services(context.cart_contents) or context.cart_contents.get("delivery_method"):
            return
        options = (context.agent_config or {}).get("delivery") or delivery.from_operations(None)
        if delivery.DELIVERY in delivery.methods(options):
            context.cart_contents["delivery_method"] = delivery.DELIVERY

    def _fill_address_from_location(self, context: PipelineContext, required_fields: List[str]) -> None:
        """The delivery address the checkout asks for, from the location the customer shared (Y-72)."""
        shared = context.cart_contents.get(shared_location.CART_KEY)
        if not shared:
            return
        for field in required_fields:
            if delivery.is_address_field(field) and not context.checkout_data.get(field):
                context.checkout_data[field] = shared_location.address_value(shared)
                context.cart_contents["checkout_data"] = context.checkout_data
                self.log_info("address_from_shared_location", field=field)

    async def _maybe_send_photos(self, context: PipelineContext) -> None:
        """«Mándame foto de la polera negra»: up to 3 photos of the products asked for, before the reply (Y-72)."""
        if not product_photos.asks_for_photos(context.message_body) or context.action_type in (
            "payment_proof_received", "handoff",
        ):
            return
        candidates = product_photos.with_photo(context.relevant_products, context.tenant_id)
        if not candidates:
            context.action_result = {**(context.action_result or {}), "photos": "none"}
            return
        chosen = await product_photos.choose(context, candidates, self._get_client())
        context.photos_sent = await product_photos.send(context, chosen, self._currency(context))
        context.action_result = {**(context.action_result or {}),
                                 "photos": [p["name"] for p in context.photos_sent] or "none"}

    def _cart_is_stale(self, context: PipelineContext) -> bool:
        settings_ = (context.agent_config or {}).get("conversation_settings") or {}
        minutes = settings_.get("session_timeout_minutes") or 24 * 60
        last = next((m.get("timestamp") for m in reversed(context.conversation_history or []) if m.get("timestamp")), None)
        if not last:
            return False
        try:
            return datetime.utcnow() - datetime.fromisoformat(last) > timedelta(minutes=float(minutes))
        except (TypeError, ValueError):
            return False

    async def _handle_product_inquiry(self, context: PipelineContext):
        """Handle product inquiry intent."""
        context.action_type = "product_inquiry"
        context.action_result = {
            "products": context.relevant_products
        }
    
    async def _handle_pricing_question(self, context: PipelineContext):
        """Handle pricing question intent."""
        context.action_type = "pricing_inquiry"
        context.action_result = {
            "products": context.relevant_products
        }
    
    async def _handle_availability_check(self, context: PipelineContext):
        """Handle availability check intent."""
        context.action_type = "availability_check"
        context.action_result = {
            "products": context.relevant_products,
            "available_count": len(context.relevant_products)
        }
    
    async def _handle_purchase_intent(self, context: PipelineContext):
        """
        Handle purchase intent - manages payment flow based on configuration.
        
        If QR payment is enabled:
        1. Send QR code to customer
        2. Wait for payment proof (image/document)
        3. Forward proof to supervisor with purchase details
        
        If QR payment is disabled:
        1. Notify supervisor of confirmed sale
        2. Mark lead as converted
        """
        context.action_type = "purchase_intent"

        is_purchase_confirmed = await self._is_purchase_confirmed(context)

        # If a previous purchase cycle is complete, start a fresh one when the
        # customer is confirming a new purchase.
        if context.current_state == ConversationState.ORDER_COMPLETED:
            if is_purchase_confirmed:
                await self._start_new_purchase_cycle(context)
            else:
                context.action_result = {"action": "order_already_completed"}
                return

        changes: list = []
        if not context.cart_contents.get("items"):
            changes = await self._fill_cart(context, confirmed=is_purchase_confirmed)

        if not context.cart_contents.get("items"):
            # Nothing identifiable to sell: ask for the product instead of collecting data
            # (and notifying the supervisor) for an empty order
            context.action_result = {
                "lead_id": context.lead_info.get("id") if context.lead_info else None,
                "action": "qualify_lead",
                "stage": "considering",
                "missing": "product",
                "cart_changes": cart.describe_changes(changes),
            }
            return

        if not is_purchase_confirmed and purchase_confirmation.asks_for_item(context.message_body) and any(
            c.get("op") == "added" for c in changes
        ):
            # «Quiero el Club Moda Andina mensual»: no quantity, but this very message named the item it
            # wants and it is now in the cart. That is a purchase, like «quiero 2 medias» (Y-103)
            is_purchase_confirmed = True

        if not is_purchase_confirmed:
            # The cart is ready; the customer still has to confirm it
            context.current_state = ConversationState.CART_BUILDING
            context.action_result = {
                "lead_id": context.lead_info.get("id") if context.lead_info else None,
                "action": "qualify_lead",
                "stage": "considering",
                "cart": cart.summary(context.cart_contents["items"], self._currency(context)),
                "cart_changes": cart.describe_changes(changes),
            }
            return

        # Gate: all checkout data must be collected before payment. The same message, or what the customer said
        # earlier in the conversation, may already bring it («quiero 1 jean, envío a la Sagárnaga 450, a nombre de
        # Ana»): it is read now, not after asking for it again. Then the payment step follows as usual.
        context.current_state = ConversationState.FULFILLMENT_COORD
        await self._handle_checkout_collection(context)
        if context.action_type == "collect_checkout_data" and context.action_result is not None:
            context.action_result["cart"] = cart.summary(context.cart_contents["items"], self._currency(context))
            context.action_result["cart_changes"] = cart.describe_changes(changes)
    
    async def _is_purchase_confirmed(self, context: PipelineContext) -> bool:
        """
        Whether the customer closed the purchase with this message (app/services/purchase_confirmation.py):
        a closing phrase ("confírmalo", "quiero pagar", "me llevo 2") or a "sí" to the agent's offer.
        Does NOT require products in context: the customer may have seen them in earlier messages.
        """
        if purchase_confirmation.closes_purchase(context.message_body):
            return True
        if context.current_state == ConversationState.ORDER_COMPLETED:
            # "ok, gracias" after a finished order is not a new one
            return False
        return purchase_confirmation.confirms_offer(context.message_body, context.conversation_history)

    @staticmethod
    def _currency(context: PipelineContext) -> str:
        """The business's currency, loaded with the agent configuration (context_builder)."""
        return ((context.agent_config or {}).get("tenant_info") or {}).get("currency") or "BOB"

    @staticmethod
    def _order_items(context: PipelineContext) -> list:
        """What the customer is buying: the cart. Before a cart exists, the products the message
        matched, one unit each: their "quantity" is the stock (None for a service), not the order."""
        items = context.cart_contents.get("items")
        if items:
            return items
        return [{**p, "quantity": 1} for p in context.relevant_products]

    async def _is_qr_payment_enabled(self, context: PipelineContext) -> bool:
        """
        Check if QR payment is enabled for the active agent.
        Reads agent_instance.configuration.sales_process.QR_payment.
        """
        try:
            from app.core.database import get_session_factory
            from app.models import AgentInstance
            from sqlalchemy import select

            if not context.agent_instance_id:
                return False

            session_factory = get_session_factory()
            async with session_factory() as db:
                stmt = select(AgentInstance).where(AgentInstance.id == context.agent_instance_id)
                result = await db.execute(stmt)
                agent = result.scalar_one_or_none()

                if not agent or not agent.configuration:
                    return False

                sales_process = (agent.configuration or {}).get("sales_process") or {}
                return bool(sales_process.get("QR_payment"))

        except Exception as e:
            self.log_error(
                "failed_to_check_qr_payment",
                tenant_id=context.tenant_id,
                agent_instance_id=context.agent_instance_id,
                error=str(e)
            )
            return False

    async def _get_payment_methods_enabled(self, context: PipelineContext) -> dict:
        """Return which payment methods are enabled for the active agent."""
        try:
            from app.models import AgentInstance

            if not context.agent_instance_id:
                return {"qr": False, "physical": True}

            session_factory = get_session_factory()
            async with session_factory() as db:
                stmt = select(AgentInstance).where(AgentInstance.id == context.agent_instance_id)
                result = await db.execute(stmt)
                agent = result.scalar_one_or_none()

                if not agent or not agent.configuration:
                    return {"qr": False, "physical": True}

                sales_process = (agent.configuration or {}).get("sales_process") or {}
                bank = bank_qr.enabled_for(sales_process)
                static_qr = bool(sales_process.get("QR_payment"))
                if static_qr and not bank and not sales_process.get("QR_code"):
                    # QR switched on but no image uploaded: offering it would leave the order stuck
                    static_qr = bool(await self._get_qr_payment_url(context))
                    if not static_qr:
                        self.log_error("qr_payment_enabled_without_image",
                                       tenant_id=context.tenant_id,
                                       agent_instance_id=context.agent_instance_id)
                return {
                    # The bank QR is a QR payment too: the customer chooses "QR" either way
                    "qr": static_qr or bank,
                    "physical": bool(sales_process.get("physical_payment")),
                    "bank_qr": bank,
                }

        except Exception as e:
            self.log_error(
                "failed_to_get_payment_methods",
                tenant_id=context.tenant_id,
                agent_instance_id=context.agent_instance_id,
                error=str(e),
            )
            return {"qr": False, "physical": True}

    async def _get_qr_payment_url(self, context: PipelineContext) -> str:
        """
        Return a presigned R2 URL (valid 15 min) for the QR code attached to the active agent.
        Reads agent_instance.configuration.sales_process.QR_code (R2 object key).
        Falls back to the legacy ConfigurationTenant location for tenants that have not yet
        re-uploaded their QR via the new per-agent endpoint.
        """
        try:
            from app.core.database import get_session_factory
            from app.models import AgentInstance, ConfigurationTenant
            from app.services import r2_storage
            from sqlalchemy import select

            session_factory = get_session_factory()
            async with session_factory() as db:
                if context.agent_instance_id:
                    agent_stmt = select(AgentInstance).where(
                        AgentInstance.id == context.agent_instance_id
                    )
                    agent_result = await db.execute(agent_stmt)
                    agent = agent_result.scalar_one_or_none()

                    if agent and agent.configuration:
                        sales_process = (agent.configuration or {}).get("sales_process") or {}
                        object_key = sales_process.get("QR_code")
                        if object_key:
                            return r2_storage.get_presigned_url(object_key, expires_in=900)

                # Legacy fallback: tenant-level configuration_tenant.products.qr_object_key
                stmt = (
                    select(ConfigurationTenant)
                    .where(ConfigurationTenant.tenant_id == context.tenant_id)
                    .where(ConfigurationTenant.active == True)
                )
                result = await db.execute(stmt)
                config = result.scalar_one_or_none()

                if not config:
                    return ""

                object_key = config.get_qr_object_key()
                if object_key:
                    self.log_info(
                        "qr_legacy_fallback_used",
                        tenant_id=context.tenant_id,
                        agent_instance_id=context.agent_instance_id,
                    )
                    return r2_storage.get_presigned_url(object_key, expires_in=900)

                return config.get_qr_payment_url()

        except Exception as e:
            self.log_error(
                "failed_to_get_qr_payment_url",
                tenant_id=context.tenant_id,
                agent_instance_id=context.agent_instance_id,
                error=str(e)
            )
            return ""
    
    async def _handle_qr_payment_flow(self, context: PipelineContext):
        """
        Handle QR payment flow:
        1. Send QR code to customer
        2. Mark action as waiting for payment proof
        3. Response generator will wait for next message (payment proof)
        """
        payment_methods = await self._get_payment_methods_enabled(context)
        if payment_methods.get("bank_qr") and await self._handle_bank_qr_flow(context):
            return

        qr_url = await self._get_qr_payment_url(context)

        self.log_info(
            "qr_payment_flow_started",
            tenant_id=context.tenant_id,
            qr_enabled=True,
            qr_url_present=bool(qr_url)
        )
        
        if not qr_url:
            self.log_error(
                "qr_payment_enabled_but_no_url",
                tenant_id=context.tenant_id
            )
            await self._qr_not_sent(context, payment_methods, "QR URL not configured")
            return
        
        # Send QR to customer via NotificationService
        try:
            customer_name = context.profile_name or (
                context.lead_info.get("name") if context.lead_info else None
            )
            
            self.log_info(
                "sending_qr_code_to_customer",
                customer=context.sender_phone,
                customer_name=customer_name,
                qr_url=qr_url,
                agent=context.recipient_phone
            )
            
            await NotificationService.send_qr_payment_request(
                customer_phone=context.sender_phone,
                agent_phone=context.recipient_phone,
                qr_image_url=qr_url,
                customer_name=customer_name
            )
            
            context.action_result = {
                "action": "awaiting_payment_proof",
                "qr_sent": True,
                "stage": "payment_pending",
                "qr_url": qr_url
            }
            context.current_state = ConversationState.AWAITING_RECEIPT
            # QR message already sent via Twilio — response_generator must not send again.
            context.response_already_sent = True
            context.response_text = "📲 [QR de pago enviado al cliente]"
            
            self.log_info(
                "qr_payment_flow_initiated",
                customer=context.sender_phone,
                lead_id=context.lead_id,
                qr_url=qr_url
            )
            
        except Exception as e:
            self.log_error(
                "failed_to_send_qr_payment",
                customer=context.sender_phone,
                error=str(e),
                error_type=type(e).__name__
            )
            await self._qr_not_sent(context, payment_methods, str(e))

    async def _qr_not_sent(self, context: PipelineContext, payment_methods: dict, error: str):
        """
        The customer chose QR and no QR could be sent. The order must not stay stuck: with cash
        payment on, it goes on as a cash order; otherwise a person takes over (agent paused,
        supervisor told on WhatsApp and Telegram).
        """
        if payment_methods.get("physical"):
            await self._handle_physical_payment_flow(context)
            context.action_result = {**(context.action_result or {}), "qr_unavailable": True}
            return
        await self._handle_handoff_request(context, reason="No se pudo enviar el QR de pago al cliente")
        context.action_type = "qr_payment_failed"
        context.action_result = {**(context.action_result or {}), "qr_failed": True, "error": error}

    async def _handle_bank_qr_flow(self, context: PipelineContext, renewed: bool = False) -> bool:
        """
        Charge with a single-use bank QR for the exact cart total (SIP, see app/services/bank_qr.py).
        Returns False when it cannot (no total, unsupported currency, service down), so the
        caller falls back to the static QR image. `renewed`: the previous QR expired unpaid.
        """
        items = context.cart_contents.get("items") or []
        total = bank_qr.cart_total(items)
        if total <= 0:
            self.log_error("bank_qr_no_total", conversation_id=context.conversation_id)
            return False
        currency = await bank_qr.tenant_currency(context.tenant_id)
        if currency not in bank_qr.SUPPORTED_CURRENCIES:
            self.log_error("bank_qr_unsupported_currency", currency=currency)
            return False

        previous = bank_qr.pending_charge(context.cart_contents)
        if previous:
            # A new QR replaces the old one: it must not be payable anymore
            try:
                await bank_qr.disable_charge(previous["alias"])
            except bank_qr.BankQrError as e:
                self.log_error("bank_qr_disable_failed", alias=previous.get("alias"), error=str(e))

        try:
            charge = await bank_qr.create_charge(
                context.tenant_id, total, currency, bank_qr.glosa(context.conversation_id, context.lead_id)
            )
            object_key = f"payments/bank_qr/tenant_{context.tenant_id}/{charge['alias']}.png"
            from app.services import r2_storage
            await r2_storage.upload_bytes(object_key, bank_qr.qr_png(charge), "image/png")
            # The test chat draws its own placeholder for the QR
            qr_url = ("simulated://bank-qr" if simulation.current()
                      else r2_storage.get_presigned_url(object_key, expires_in=900))
        except Exception as e:
            self.log_error("bank_qr_create_failed", error=str(e), error_type=type(e).__name__)
            return False

        amount = bank_qr.amount_label(total, currency)
        greeting = f"¡Hola {context.profile_name}! " if context.profile_name else ""
        if renewed:
            greeting = f"{greeting}Tu QR anterior venció, así que te envío uno nuevo. "
        body = (
            f"{greeting}Tu total es de *{amount}*. 🧾\n\n"
            f"Escanea este QR con la app de cualquier banco. Es solo para este pedido y vence el "
            f"{charge.get('fechaVencimiento', '')}.\n\n"
            f"Cuando pagues, el banco nos avisa y te confirmamos al instante: no hace falta que envíes el comprobante."
        )
        try:
            from app.integrations.whatsapp.client import send_whatsapp_message
            await send_whatsapp_message(to=context.sender_phone, body=body,
                                        from_number=context.recipient_phone, media_url=qr_url)
        except Exception as e:
            self.log_error("bank_qr_send_failed", error=str(e))
            try:
                await bank_qr.disable_charge(charge["alias"])
            except bank_qr.BankQrError:
                pass
            return False

        context.cart_contents["payment_method"] = "qr"
        context.cart_contents["bank_qr"] = {
            "alias": charge["alias"],
            "amount": str(total),
            "currency": currency,
            "expires": charge.get("fechaVencimiento"),
            "status": "pending",
            "created_at": datetime.utcnow().isoformat(),
        }
        try:
            # The QR's own row: checked by the poller whatever happens to the conversation
            await bank_qr.register_charge(
                alias=charge["alias"], tenant_id=context.tenant_id, agent_instance_id=context.agent_instance_id,
                conversation_id=context.conversation_id, lead_id=context.lead_id, amount=total,
                currency=currency, cart_contents=context.cart_contents, expires=charge.get("fechaVencimiento"),
                replaces=(previous or {}).get("alias"),
            )
        except Exception as e:
            # The cart still has it: the poller adopts it from the conversation
            self.log_error("bank_qr_register_failed", alias=charge["alias"], error=str(e))
        context.current_state = ConversationState.AWAITING_RECEIPT
        context.action_type = "awaiting_bank_payment"
        context.action_result = {"action": "awaiting_bank_payment", "qr_sent": True, "amount": amount,
                                 "renewed": renewed}
        context.response_already_sent = True
        context.response_text = f"📲 [QR del banco por {amount} enviado al cliente]"
        self.log_info("bank_qr_sent", alias=charge["alias"], amount=str(total), currency=currency)
        return True

    async def _bank_qr_paid(self, context: PipelineContext, charge: dict) -> bool:
        """Ask the bank whether the pending QR was paid; if so the sale is recorded and the customer told."""
        outcome = await bank_qr.check_and_confirm(charge["alias"], source="customer_message")
        if outcome not in ("recorded", "already_recorded", "duplicate"):
            return False
        context.cart_contents["bank_qr"] = {**charge, "status": "paid"}
        context.current_state = ConversationState.ORDER_COMPLETED
        context.action_type = "bank_payment_confirmed"
        context.action_result = {"action": "bank_payment_confirmed"}
        # confirm_payment already sent the confirmation to the customer
        context.response_already_sent = True
        context.response_text = "✅ [Pago confirmado por el banco]"
        return True

    async def _is_sale_complete(self, context: PipelineContext) -> bool:
        """
        Determine if the purchase intent represents a completed sale.
        
        This can be enhanced with more sophisticated logic:
        - Check if payment confirmation was mentioned
        - Check if customer confirmed the order
        - Look for specific keywords in the message
        """
        message_lower = context.message_body.lower()
        
        # Keywords that indicate a completed sale
        completion_keywords = [
            "confirmo",
            "confirmado",
            "confirmar",
            "compro",
            "comprar",
            "acepto",
            "si, lo quiero",
            "lo quiero",
            "proceder con la compra",
            "realizar el pago",
            "hacer el pago",
            "pagar ahora",
            "enviar",
            "envío",
        ]
        
        # Check if any completion keyword is in the message
        for keyword in completion_keywords:
            if keyword in message_lower:
                # Also check if we have products in context
                if context.relevant_products:
                    return True
        
        return False

    async def _tenant_invoices(self, context: PipelineContext) -> bool:
        """Only businesses in the general tax regime invoice; for the rest nothing is collected."""
        try:
            session_factory = get_session_factory()
            async with session_factory() as db:
                regime = (await db.execute(
                    text("select tax_regime_code from tenant where id = :id"), {"id": context.tenant_id}
                )).scalar_one_or_none()
            return regime == "general"
        except Exception as e:
            self.log_error("tenant_regime_lookup_failed", error=str(e))
            return False

    async def _note_invoice_request(self, context: PipelineContext) -> None:
        """Remember that the customer asked for an invoice (or changed their mind), Y-44."""
        asked = invoice_request.mentions_invoice(context.message_body)
        if asked is None:
            return
        if asked is False:
            if context.cart_contents.pop("invoice_requested", None):
                for key in [k for k in context.checkout_data if invoice_request.is_invoice_field(k)]:
                    context.checkout_data.pop(key, None)
                context.cart_contents["checkout_data"] = context.checkout_data
                self.log_info("invoice_request_withdrawn")
            return
        if context.cart_contents.get("invoice_requested"):
            return
        if not await self._tenant_invoices(context):
            self.log_info("invoice_asked_but_tenant_does_not_invoice")
            return
        context.cart_contents["invoice_requested"] = True
        self.log_info("invoice_requested")

    def _get_checkout_requirements(self, context: PipelineContext) -> List[str]:
        """Checkout fields by delivery method (Y-58), or the agent's own list; invoice data on top."""
        return delivery.requirements(context.agent_config, context.cart_contents)

    async def _extract_checkout_fields(
        self,
        message: str,
        required_fields: List[str],
        already_collected: dict,
        context: Optional[PipelineContext] = None,
    ) -> dict:
        """Use LLM to extract checkout fields present in the user's message."""
        missing = [f for f in required_fields if not already_collected.get(f)]
        if not missing or not message.strip():
            return {}

        fields_str = ", ".join(f'"{f}"' for f in missing)
        # What the customer said earlier in the conversation (their name, address...), so it is not asked twice
        earlier = ""
        if context is not None:
            summary = (getattr(context, "conversation_summary", "") or "").strip()
            said = [str(m.get("content") or "") for m in (context.conversation_history or [])
                    if m.get("role") == "user"][-8:]
            if summary or said:
                earlier = (
                    "Earlier in the same conversation the customer said the lines below. Use a value from here when "
                    "the latest message does not give it: the customer's own name («soy Jorge Quispe») and the "
                    "address where they live or asked to receive it («vivo en la Av. Arce 2050») count for this "
                    "order unless they later said otherwise. When the latest message points back («a mi casa», "
                    "«la dirección que te di», «a mi nombre»), take the value from here. Do not use a name or an "
                    "address that belongs to somebody or something else (the shop, a product, a question):\n"
                    + (f"Summary: {summary}\n" if summary else "")
                    + "".join(f'- "{line[:300]}"\n' for line in said)
                    + "\n"
                )
        prompt = (
            f'Extract the following information if the customer explicitly provided it: {fields_str}.\n'
            f'Return a JSON object using the exact field names as keys, containing only fields clearly mentioned.\n'
            f'If a field was not mentioned, omit it. Never guess or fill a field with a placeholder.\n\n'
            + earlier
            + f'Latest customer message: "{message}"\n\n'
            f'Return only valid JSON.'
        )

        try:
            client = self._get_client()
            model = model_for("checkout_extraction")
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                extra_body=request_options(context, "checkout_extraction", max_completion_tokens=200),
                response_format={"type": "json_object"},
            )
            llm_usage.record(context, "sales.checkout_extraction", model, response)
            result = json.loads(response.choices[0].message.content.strip())
            # The model sometimes shortens a long field name («Modalidad del servicio»): map it back (Y-103)
            extracted = {}
            for key, value in result.items():
                field = delivery.match_field(str(key), missing)
                if field and value and not isinstance(value, (dict, list)):
                    extracted[field] = value
            return extracted
        except Exception as e:
            self.log_error("checkout_extraction_failed", error=str(e))
            return {}

    def _cart_catalogue(self, context: PipelineContext) -> list:
        """The products a cart operation may name: this turn's catalogue match plus what is in the cart."""
        seen = {str(p.get("id")) for p in context.relevant_products}
        return list(context.relevant_products) + [
            line for line in context.cart_contents.get("items") or [] if str(line.get("id")) not in seen
        ]

    async def _extract_cart_operations(self, context: PipelineContext) -> dict:
        """Ask the small model what this message does to the cart. The code applies it (app/services/cart.py)."""
        if not (context.message_body or "").strip():
            return {"operations": [], "cancel": False}
        products = self._cart_catalogue(context)

        products_str = "\n".join(
            f'- id={p.get("id")}, name="{p.get("name") or p.get("product_name", "")}", price={p.get("price", 0)}'
            for p in products
        ) or "(none)"
        cart_str = "\n".join(
            f'- id={line.get("id")}, name="{line.get("name")}", quantity={line.get("quantity")}'
            for line in context.cart_contents.get("items") or []
        ) or "(empty)"
        history_str = "\n".join(
            f'{"Customer" if m.get("role") == "user" else "Agent"}: {m.get("content", "")}'
            for m in (context.conversation_history or [])[-5:]
        )
        prompt = (
            "You keep the shopping cart of a customer chatting with a shop on WhatsApp (in Spanish).\n"
            "From the LATEST customer message, list the changes it makes to the cart.\n"
            'Return JSON: {"operations": [{"op": "add"|"set"|"remove", "id": <catalogue id or null>, '
            '"name": "<the product as the customer said it>", "quantity": <int>}], "cancel": <bool>}\n'
            "Rules:\n"
            '- "add": the customer wants a product or more of it; quantity = how many more (default 1).\n'
            '- "set": the customer gives the final quantity of a product already in the cart '
            '("mejor que sean 3", "solo 1"), or repeats one of them with a quantity.\n'
            '- "remove": take a product out ("quita la gorra", "ya no quiero las medias").\n'
            '- "cancel": true only when the customer drops the whole order ("cancela el pedido", "ya no quiero nada").\n'
            "- id must be one of the catalogue ids. If the customer asks for something that is not in the catalogue "
            "(another material, colour or product), use id null and the name they used. Never swap it for a different product.\n"
            "- Questions about price, stock or delivery change nothing.\n"
            "- If the latest message only agrees (si, dale, ok) to what the agent offered and the cart is empty, "
            "add the products and quantities the agent offered.\n"
            '- If nothing changes, return {"operations": [], "cancel": false}.\n\n'
            f"Catalogue:\n{products_str}\n\nCurrent cart:\n{cart_str}\n\n"
            + (f"Recent conversation:\n{history_str}\n\n" if history_str else "")
            + f'Latest customer message: "{context.message_body}"\n\nReturn only valid JSON.'
        )
        try:
            client = self._get_client()
            model = model_for("item_extraction")
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                extra_body=request_options(context, "item_extraction", max_completion_tokens=300),
                response_format={"type": "json_object"},
            )
            llm_usage.record(context, "sales.item_extraction", model, response)
            result = json.loads(response.choices[0].message.content.strip())
            operations = result.get("operations") if isinstance(result.get("operations"), list) else []
            return {"operations": [op for op in operations if isinstance(op, dict)], "cancel": bool(result.get("cancel"))}
        except Exception as e:
            self.log_error("cart_operations_extraction_failed", error=str(e))
            return {"operations": [], "cancel": False}

    async def _fill_cart(self, context: PipelineContext, confirmed: bool) -> list:
        """First products of a purchase. Returns the changes (including products not found or out of stock)."""
        extracted = await self._extract_cart_operations(context)
        items, changes = cart.apply([], extracted["operations"], self._cart_catalogue(context))
        if not items and not changes and confirmed and len(context.relevant_products) == 1:
            # Single product available and nothing named: that is the selection
            items, changes = cart.apply([], [{"op": "add", "id": context.relevant_products[0].get("id")}],
                                        context.relevant_products)
        if items:
            context.cart_contents["items"] = items
        return changes

    def _clear_cart(self, context: PipelineContext) -> None:
        for key in ("items", "checkout_data", "invoice_requested", "payment_method", "payment_proof_submitted"):
            context.cart_contents.pop(key, None)
        context.checkout_data = {}
        context.current_state = ConversationState.BROWSING

    async def _handle_cart_edit(self, context: PipelineContext) -> bool:
        """Apply what the message does to a cart in progress. False when it changes nothing."""
        extracted = await self._extract_cart_operations(context)
        currency = self._currency(context)
        if extracted["cancel"]:
            self._clear_cart(context)
            context.action_type = "order_cancelled"
            context.action_result = {"action": "order_cancelled"}
            return True

        items, changes = cart.apply(context.cart_contents.get("items") or [], extracted["operations"],
                                    self._cart_catalogue(context))
        if not changes:
            return False

        if not items:
            self._clear_cart(context)
            context.action_type = "cart_updated"
            context.action_result = {"action": "cart_updated", "cart_changes": cart.describe_changes(changes),
                                     "cart": cart.summary([], currency), "next": "cart_empty"}
            return True

        context.cart_contents["items"] = items
        if context.current_state == ConversationState.CART_BUILDING and await self._is_purchase_confirmed(context):
            # "Agrégame una gorra y confirmo": the change and the confirmation in one message
            await self._handle_purchase_intent(context)
            context.action_result = {**(context.action_result or {}), "cart_changes": cart.describe_changes(changes)}
            return True

        context.action_type = "cart_updated"
        result = {"action": "cart_updated", "cart_changes": cart.describe_changes(changes),
                  "cart": cart.summary(items, currency)}
        if context.current_state == ConversationState.FULFILLMENT_COORD:
            required = self._get_checkout_requirements(context)
            result["next"] = "collect_checkout_data"
            result["missing_fields"] = [f for f in required if not context.checkout_data.get(f)]
        elif context.current_state == ConversationState.AWAITING_PAYMENT_METHOD:
            result["next"] = "choose_payment_method"
        else:
            result["next"] = "confirm_order"
        context.action_result = result
        return True

    async def _start_new_purchase_cycle(self, context: PipelineContext) -> None:
        """Create a new lead and reset the cart for a fresh purchase cycle."""
        clean_phone = context.sender_phone.replace("whatsapp:", "")
        customer_name = context.profile_name or (
            context.lead_info.get("name") if context.lead_info else None
        )
        new_lead = Lead(
            tenant_id=context.tenant_id,
            agent_instance_id=context.agent_instance_id,
            phone=clean_phone,
            name=customer_name,
            source="whatsapp",
            status="new",
            conversation_id=context.conversation_id,
        )
        from sqlalchemy import update as sa_update
        session_factory = get_session_factory()
        async with session_factory() as db:
            new_lead.customer_id = await ensure_customer(db, context.tenant_id, clean_phone, customer_name)
            db.add(new_lead)
            await db.flush()
            await db.execute(
                sa_update(SalesConversation)
                .where(SalesConversation.id == context.conversation_id)
                .values(
                    cart_contents={},
                    current_state=ConversationState.BROWSING.value,
                )
            )
            await db.commit()
            await db.refresh(new_lead)

        context.lead_id = new_lead.id
        context.lead_info = {
            "id": new_lead.id,
            "name": new_lead.name,
            "phone": new_lead.phone,
            "status": new_lead.status,
            "score": None,
        }
        context.cart_contents = {}
        context.checkout_data = {}
        context.current_state = ConversationState.BROWSING
        self.log_info(
            "new_purchase_cycle_started",
            new_lead_id=new_lead.id,
            conversation_id=context.conversation_id,
        )

    async def _handle_checkout_collection(self, context: PipelineContext) -> None:
        """Extract any provided checkout fields and decide next step."""
        required_fields = self._get_checkout_requirements(context)
        self._fill_address_from_location(context, required_fields)

        extracted = await self._extract_checkout_fields(
            context.message_body, required_fields, context.checkout_data, context=context
        )
        # «Virtual», «en el local», «a domicilio»: the modality of a service, without the model (Y-103)
        if delivery.MODALITY_FIELD in required_fields and not context.checkout_data.get(delivery.MODALITY_FIELD) \
                and not extracted.get(delivery.MODALITY_FIELD):
            modality = delivery.detect_modality(context.message_body,
                                                home_allowed=delivery.only_services(context.cart_contents))
            if modality:
                extracted[delivery.MODALITY_FIELD] = modality
        if extracted:
            context.checkout_data.update(extracted)
            context.cart_contents["checkout_data"] = context.checkout_data
            self.log_info("checkout_fields_extracted", fields=list(extracted.keys()))

        # "Retiro en tienda" or "envío" decides whether an address is needed (Y-58)
        if delivery.only_services(context.cart_contents):
            # Services and plans are not delivered (Y-103)
            context.cart_contents.pop("delivery_method", None)
            context.checkout_data.pop(delivery.METHOD_FIELD, None)
        choice = context.checkout_data.get(delivery.METHOD_FIELD)
        if choice and not context.cart_contents.get("delivery_method") and not delivery.only_services(context.cart_contents):
            method = delivery.detect_method(choice)
            if method:
                context.cart_contents["delivery_method"] = method
            else:
                context.checkout_data.pop(delivery.METHOD_FIELD, None)
        if context.cart_contents.get("delivery_method"):
            context.checkout_data[delivery.METHOD_FIELD] = delivery.method_label(context.cart_contents["delivery_method"])
            context.cart_contents["checkout_data"] = context.checkout_data
        required_fields = self._get_checkout_requirements(context)
        self._fill_address_from_location(context, required_fields)

        missing_fields = [f for f in required_fields if not context.checkout_data.get(f)]

        if missing_fields:
            context.action_type = "collect_checkout_data"
            context.action_result = {
                "action": "collect_checkout_data",
                "required_fields": required_fields,
                "missing_fields": missing_fields,
                "collected": context.checkout_data,
            }
        else:
            # All data collected — check available payment methods
            payment_methods = await self._get_payment_methods_enabled(context)
            qr_enabled = payment_methods["qr"]
            physical_enabled = payment_methods["physical"]

            if qr_enabled and physical_enabled:
                context.current_state = ConversationState.AWAITING_PAYMENT_METHOD
                context.action_type = "awaiting_payment_method_selection"
                context.action_result = {"action": "awaiting_payment_method_selection"}
            elif qr_enabled:
                await self._handle_qr_payment_flow(context)
            else:
                await self._handle_physical_payment_flow(context)

    async def _mark_lead_as_converted(self, context: PipelineContext) -> Optional[int]:
        """Mark the lead as converted in the database."""
        
        if not context.lead_id:
            self.log_error("no_lead_to_convert", context=context)
            return None
        
        try:
            session_factory = get_session_factory()
            async with session_factory() as db:
                # Update lead status
                stmt = (
                    update(Lead)
                    .where(Lead.id == context.lead_id)
                    .values(
                        status="converted",
                        converted_at=datetime.utcnow(),
                        last_update=datetime.utcnow()
                    )
                )
                await db.execute(stmt)
                await db.commit()
                
                self.log_info(
                    "lead_converted",
                    lead_id=context.lead_id
                )
                
                return context.lead_id
                
        except Exception as e:
            self.log_error(
                "failed_to_convert_lead",
                lead_id=context.lead_id,
                error=str(e)
            )
            return None
    
    async def _notify_supervisor_sale_completed(self, context: PipelineContext):
        """Send notification to supervisor about completed sale."""
        
        # Get supervisor number from agent config
        supervisor_number = context.agent_config.get("integrations", {}).get("supervisor_number")
        
        if not supervisor_number:
            self.log_error(
                "no_supervisor_number_configured",
                agent_instance_id=context.agent_instance_id
            )
            return
        
        # Prepare customer information
        customer_name = context.profile_name or context.lead_info.get("name") if context.lead_info else None
        
        # Prepare conversation summary (last few messages)
        conversation_summary = self._create_conversation_summary(context.conversation_history)
        
        # Send notification
        try:
            products = self._order_items(context)
            await NotificationService.notify_sale_completed(
                supervisor_number=supervisor_number,
                agent_phone=context.recipient_phone,
                customer_phone=context.sender_phone,
                customer_name=customer_name,
                products=products,
                lead_info=context.lead_info,
                conversation_summary=conversation_summary,
                currency=self._currency(context),
            )
            
            self.log_info(
                "supervisor_notified_sale",
                supervisor=supervisor_number,
                customer=context.sender_phone
            )
            
        except Exception as e:
            self.log_error(
                "failed_to_notify_supervisor",
                error=str(e),
                supervisor=supervisor_number
            )
    
    def _create_conversation_summary(self, conversation_history: list) -> str:
        """Create a brief summary of the conversation."""
        
        if not conversation_history:
            return "Sin historial de conversación"
        
        # Get last 3 messages
        recent_messages = conversation_history[-3:]
        
        summary_parts = []
        for msg in recent_messages:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")[:100]  # Limit to 100 chars
            summary_parts.append(f"{role}: {content}")
        
        return "\n".join(summary_parts)
    
    async def _handle_greeting(self, context: PipelineContext):
        """Handle greeting intent."""
        context.action_type = "greeting"
        context.action_result = {
            "is_first_message": len(context.conversation_history) == 0
        }
    
    async def _handle_closing(self, context: PipelineContext):
        """Handle closing intent."""
        context.action_type = "closing"
        context.action_result = {}
    
    async def _handle_handoff_request(self, context: PipelineContext,
                                      reason: str = "Cliente solicitó hablar con una persona"):
        """
        The customer wants a person: pause the agent for this customer (Y-58) and tell the supervisor
        on WhatsApp and Telegram, where «Reanudar agente» gives the conversation back to the agent.
        """
        context.action_type = "handoff_request"
        settings_ = (context.agent_config or {}).get("conversation_settings") or {}
        # The state arrives as the enum or as the stored text, depending on where the conversation came from
        previous = getattr(context.current_state, "value", context.current_state) or "browsing"
        handoff.pause(context.cart_contents, previous, settings_.get("pause_hours"))
        context.current_state = ConversationState.PAUSED

        customer_name = context.profile_name or (context.lead_info or {}).get("name")
        summary = self._create_conversation_summary(context.conversation_history)
        notified = False

        supervisor_number = (context.agent_config.get("integrations") or {}).get("supervisor_number")
        if supervisor_number:
            try:
                notified = await NotificationService.notify_handoff_request(
                    supervisor_number=supervisor_number,
                    agent_phone=context.recipient_phone,
                    customer_phone=context.sender_phone,
                    customer_name=customer_name,
                    reason=reason,
                    conversation_context=summary,
                ) or notified
            except Exception as e:
                self.log_error("failed_to_notify_handoff", error=str(e))

        # The agent's supervisor, or else the owners and managers with Telegram
        for chat_id in await approvers.telegram_chats(context.tenant_id, context.agent_config):
            from app.services import telegram_service
            await telegram_service.send_handoff_notification(chat_id, {
                "phone": context.sender_phone,
                "name": customer_name,
                "message": context.message_body,
                "summary": summary,
                "conversation_id": str(context.conversation_id or ""),
            })
            notified = True

        if not notified:
            self.log_error("no_supervisor_for_handoff", agent_instance_id=context.agent_instance_id)
        context.action_result = {"action": "handoff", "notified": notified}

    async def _handle_payment_proof_received(self, context: PipelineContext):
        """
        Handle payment proof submission from customer.

        Flow:
        1. Download file bytes from Twilio (authenticated).
        2. Archive to private R2 bucket for permanent audit trail.
        3. Mark lead as converted and save receipt_object_key.
        4. WhatsApp supervisor notification via presigned R2 URL (valid 15 min,
           enough for Twilio to fetch it immediately).
        5. Telegram native upload — supervisor sees the file inline regardless of
           when they open their phone.
        """
        context.action_type = "payment_proof_received"

        if not context.media_urls:
            self.log_error("payment_proof_no_media", lead_id=context.lead_id)
            context.action_result = {"error": "No payment proof found", "action": "payment_proof_invalid"}
            return

        try:
            import mimetypes
            from datetime import timezone
            from app.services.media_downloader import download_whatsapp_media
            from app.services import r2_storage
            from app.services import telegram_service
            from app.services.whatsapp_connections import get_whatsapp_connection_for_phone

            proof_twilio_url = context.media_urls[0]
            connection = await get_whatsapp_connection_for_phone(context.recipient_phone)
            provider = (connection or {}).get("provider") or "evolution"

            # 1. Download from the configured WhatsApp provider
            file_bytes, content_type = await download_whatsapp_media(
                proof_twilio_url,
                provider=provider,
                agent_phone=context.recipient_phone,
            )

            # 2. Upload to R2
            ext = (mimetypes.guess_extension(content_type) or ".bin").lstrip(".")
            # mimetypes returns .jpe for image/jpeg — normalize
            if ext == "jpe":
                ext = "jpeg"
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            object_key = f"receipts/tenant_{context.tenant_id}/lead_{context.lead_id}_{timestamp}.{ext}"
            await r2_storage.upload_bytes(object_key, file_bytes, content_type)

            self.log_info("receipt_archived_to_r2", object_key=object_key, lead_id=context.lead_id)

            # 3. Mark lead as converted and persist receipt key
            lead_id = await self._mark_lead_as_converted(context)
            await self._save_receipt_object_key(lead_id, object_key)

            # 4. WhatsApp supervisor notification using a short-lived presigned URL
            supervisor_number = context.agent_config.get("integrations", {}).get("supervisor_number")
            presigned_url = r2_storage.get_presigned_url(object_key, expires_in=900)

            if supervisor_number:
                customer_name = context.profile_name or (
                    context.lead_info.get("name") if context.lead_info else None
                )
                proof_products = self._order_items(context)
                await NotificationService.forward_payment_proof_to_supervisor(
                    supervisor_number=supervisor_number,
                    agent_phone=context.recipient_phone,
                    customer_phone=context.sender_phone,
                    customer_name=customer_name,
                    products=proof_products,
                    proof_presigned_url=presigned_url,
                    lead_info=context.lead_info,
                    currency=self._currency(context),
                )

            # 5. Telegram native upload — bytes go directly, no expiry problem. To the agent's supervisor,
            # or else to the owners and managers with Telegram (approvers.py), so the order never waits on nobody.
            tg_chats = await approvers.telegram_chats(context.tenant_id, context.agent_config)
            if tg_chats:
                products = self._order_items(context)
                total = sum(
                    price * qty for price, qty in map(line, products)
                )
                sale_data = {
                    "phone": context.sender_phone,
                    "items": [
                        {
                            "name": p.get("name") or p.get("product_name", "Producto"),
                            "quantity": line(p)[1],
                            "price": line(p)[0],
                        }
                        for p in products
                    ],
                    "total_price": money(total, self._currency(context)),
                    "currency": self._currency(context),
                    "checkout_data": context.checkout_data,
                    "invoice_requested": bool(context.cart_contents.get("invoice_requested")),
                    "conversation_id": str(context.conversation_id or ""),
                }
                for tg_chat_id in tg_chats:
                    await telegram_service.send_payment_approval_request(
                        chat_id=tg_chat_id,
                        sale_data=sale_data,
                        receipt_bytes=file_bytes,
                        content_type=content_type,
                    )
            else:
                self.log_error("no_approver_for_payment_proof", agent_instance_id=context.agent_instance_id,
                               tenant_id=context.tenant_id)

            # Mark proof as submitted — keep AWAITING_RECEIPT so the Telegram
            # approve button can still transition to ORDER_COMPLETED.
            context.cart_contents["payment_proof_submitted"] = True
            context.action_result = {
                "lead_id": lead_id,
                "action": "payment_proof_forwarded",
                "supervisor_notified": bool(supervisor_number or tg_chats),
                "receipt_archived": True,
                "receipt_object_key": object_key,
                "proof_media_count": len(context.media_urls),
            }

            self.log_info(
                "payment_proof_processed",
                lead_id=lead_id,
                supervisor=supervisor_number,
                customer=context.sender_phone,
            )

        except Exception as e:
            self.log_error(
                "failed_to_process_payment_proof",
                lead_id=context.lead_id,
                error=str(e),
            )
            context.action_result = {"error": str(e), "action": "payment_proof_processing_failed"}

    async def _save_receipt_object_key(self, lead_id: Optional[int], object_key: str) -> None:
        """Persist the R2 object key of the archived receipt on the lead record."""
        if not lead_id:
            return
        try:
            session_factory = get_session_factory()
            async with session_factory() as db:
                stmt = (
                    update(Lead)
                    .where(Lead.id == lead_id)
                    .values(receipt_object_key=object_key)
                )
                await db.execute(stmt)
                await db.commit()
        except Exception as e:
            self.log_error("failed_to_save_receipt_object_key", lead_id=lead_id, error=str(e))
    
    async def _handle_general_question(self, context: PipelineContext):
        """Handle general question."""
        context.action_type = "general_question"
        context.action_result = {}

    async def _handle_payment_method_selection(self, context: PipelineContext):
        """
        Called when current_state == AWAITING_PAYMENT_METHOD.
        Detect whether the customer chose QR or physical from their reply
        and route to the appropriate payment flow.
        """
        message_lower = context.message_body.lower()

        qr_keywords = ["qr", "código qr", "codigo qr", "digital", "billetera", "escaner", "transferencia", "qr code"]
        physical_keywords = [
            "físico", "fisico", "efectivo", "presencial", "en persona",
            "contra entrega", "cash", "en efectivo", "pago físico", "pago fisico",
        ]

        chose_qr = any(kw in message_lower for kw in qr_keywords)
        chose_physical = any(kw in message_lower for kw in physical_keywords)

        if chose_qr and not chose_physical:
            self.log_info("payment_method_selected", method="qr", customer=context.sender_phone)
            await self._handle_qr_payment_flow(context)
        elif chose_physical and not chose_qr:
            self.log_info("payment_method_selected", method="physical", customer=context.sender_phone)
            await self._handle_physical_payment_flow(context)
        else:
            # Ambiguous or unrecognised — keep state and ask again
            self.log_info("payment_method_unclear", message=context.message_body[:80])
            context.action_type = "payment_method_unclear"
            context.action_result = {"action": "payment_method_unclear"}

    async def _handle_physical_payment_flow(self, context: PipelineContext):
        """
        Handle physical/cash payment:
        1. Mark lead as converted.
        2. Notify supervisor via Telegram with approve/reject buttons.
        3. Also notify via WhatsApp.
        4. Set state to AWAITING_RECEIPT (supervisor approval pending).
        """
        lead_id = await self._mark_lead_as_converted(context)

        # Record payment method so the Telegram callback can adapt its response
        context.cart_contents["payment_method"] = "physical"
        # Flag proof as submitted so the AWAITING_RECEIPT gate treats messages as "review pending"
        context.cart_contents["payment_proof_submitted"] = True

        products = self._order_items(context)
        total = sum(price * qty for price, qty in map(line, products))

        # Telegram notification with approve/reject buttons (no receipt file)
        tg_chats = await approvers.telegram_chats(context.tenant_id, context.agent_config)
        tg_notified = False
        if tg_chats:
            from app.services import telegram_service
            sale_data = {
                "phone": context.sender_phone,
                "items": [
                    {
                        "name": p.get("name") or p.get("product_name", "Producto"),
                        "quantity": line(p)[1],
                        "price": line(p)[0],
                    }
                    for p in products
                ],
                "total_price": money(total, self._currency(context)),
                "currency": self._currency(context),
                "checkout_data": context.checkout_data,
                "invoice_requested": bool(context.cart_contents.get("invoice_requested")),
                "conversation_id": str(context.conversation_id or ""),
            }
            for tg_chat_id in tg_chats:
                await telegram_service.send_purchase_intent_notification(
                    chat_id=tg_chat_id,
                    sale_data=sale_data,
                )
            tg_notified = True

        # WhatsApp supervisor notification
        await self._notify_supervisor_sale_completed(context)

        context.current_state = ConversationState.AWAITING_RECEIPT
        context.action_type = "physical_payment_initiated"
        context.action_result = {
            "lead_id": lead_id,
            "action": "physical_payment_initiated",
            "payment_method": "physical",
            "telegram_notified": tg_notified,
            "notified": True,
        }

        self.log_info(
            "physical_payment_flow_initiated",
            lead_id=lead_id,
            customer=context.sender_phone,
            telegram_notified=tg_notified,
        )
