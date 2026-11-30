"""
Response generator stage - generates and sends WhatsApp response.
"""

import json
from typing import Optional
from openai import AsyncOpenAI

from app.schemas.pipeline import ConversationState, PipelineContext, IntentType
from app.services.pipeline.base import BasePipelineStage
from app.integrations.whatsapp.client import send_whatsapp_message
from app.integrations.whatsapp.formatting import to_whatsapp
from app.core.config import settings
from app.core.money import label as currency_label, money
from app.services import cart, catalog_search, delivery, handoff, order_status, product_sheet
from app.services import llm_usage
from app.services.pipeline.llm_models import model_for, request_options

# Actions with which a complete order moves on to payment
_ORDER_TO_PAYMENT = {"physical_payment_initiated", "awaiting_payment_method_selection", "awaiting_payment_proof",
                     "awaiting_bank_payment"}

class ResponseGeneratorStage(BasePipelineStage):
    """
    Stage 6: Generate and send response to user.
    
    Uses:
    - Agent configuration (personality, tone)
    - Conversation context
    - Action execution results
    - AI/LLM for natural language generation
    """
    
    def __init__(self):
        super().__init__()
        self._client: Optional[AsyncOpenAI] = None
    
    def _get_client(self) -> AsyncOpenAI:
        """Get or create OpenAI/OpenRouter client."""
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
        """Generate and send response."""
        
        self.log_info(
            "generating_response",
            intent=context.intent.value if context.intent else None,
            action_type=context.action_type
        )
        
        if context.response_already_sent:
            # The action stage already sent the WhatsApp message (e.g. QR payment request).
            # Skip the send to avoid a duplicate, but still persist to the DB so the
            # conversation history has a record of what the agent did.
            self.log_info(
                "response_already_sent_by_action_stage",
                action_type=context.action_type,
                response_text=context.response_text,
            )
            await self._save_messages_to_conversation(context)
            return context

        # Generate response based on intent and action
        response_text = await self._generate_response(context)
        context.response_text = response_text

        # Send response via WhatsApp using the agent's phone number (multitenant)
        try:
            message_sid = await send_whatsapp_message(
                to=context.sender_phone,
                body=response_text,
                from_number=context.recipient_phone
            )

            # Store message_sid in action_result
            if not context.action_result:
                context.action_result = {}
            context.action_result["message_sid"] = message_sid

            self.log_info(
                "response_sent",
                message_sid=message_sid,
                to=context.sender_phone
            )

            # Save message to conversation history
            await self._save_messages_to_conversation(context)

        except Exception as e:
            self.log_error(
                "failed_to_send_response",
                error=str(e),
                to=context.sender_phone
            )
            context.error = f"Failed to send response: {str(e)}"
        
        return context
    
    async def _generate_response(self, context: PipelineContext) -> str:
        """
        Generate AI-powered response text using OpenAI/OpenRouter.
        
        Uses agent configuration, conversation context, and intent to create
        personalized, natural responses in Spanish.
        """
        
        try:
            response = await self._generate_ai_response(context)
        except Exception as e:
            self.log_error(
                "ai_generation_failed",
                error=str(e),
                falling_back_to="template"
            )
            # Fallback to template-based responses
            response = self._generate_fallback_response(context)
        return to_whatsapp(response)

    @staticmethod
    def _recent_openers(history: Optional[list], max_turns: int = 3, words: int = 6) -> list[str]:
        """First few words of the agent's own last replies, to steer away from repeating them."""
        if not history:
            return []
        openers = []
        for msg in reversed(history):
            if msg.get("role") != "assistant":
                continue
            content = (msg.get("content") or "").strip()
            if content:
                openers.append(" ".join(content.split()[:words]))
            if len(openers) >= max_turns:
                break
        return openers

    @staticmethod
    def _currency(context: PipelineContext) -> str:
        """The business's currency, loaded with the agent configuration (context_builder)."""
        return ((context.agent_config or {}).get("tenant_info") or {}).get("currency") or "BOB"
    
    async def _generate_ai_response(self, context: PipelineContext) -> str:
        """Generate response using AI/LLM."""
        
        # Build system prompt with agent configuration
        system_prompt = self._build_system_prompt(context)
        
        # Build user prompt with context
        user_prompt = self._build_user_prompt(context)
        
        client = self._get_client()
        model = model_for("response")
        
        response = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            temperature=settings.openai_temperature,
            extra_body=request_options(context, "response", max_completion_tokens=settings.openai_max_tokens)
        )
        llm_usage.record(context, "sales.response", model, response)
        
        response_text = response.choices[0].message.content.strip()
        
        # Validate response length
        agent_config = context.agent_config or {}
        max_length = agent_config.get("response_settings", {}).get("max_response_length", 500)
        
        if len(response_text) > max_length:
            response_text = response_text[:max_length-3] + "..."
        
        return response_text
    
    def _build_system_prompt(self, context: PipelineContext) -> str:
        """Build system prompt using agent configuration."""
        
        agent_config = context.agent_config or {}
        
        # Extract configuration
        agent_info = agent_config.get("agent_info", {})
        agent_name = agent_info.get("name", "Asistente de Ventas")
        
        tenant_info = agent_config.get("tenant_info", {})
        company_name = tenant_info.get("company_name", "nuestra empresa")
        industry = tenant_info.get("industry", "ventas")
        description = tenant_info.get("description", "")
        contact_info = tenant_info.get("contact_info", {})
        
        # Log what we're using for the prompt
        self.log_info(
            "building_system_prompt",
            agent_config_keys=list(agent_config.keys()),
            tenant_info_keys=list(tenant_info.keys()),
            company_name=company_name,
            industry=industry,
            has_description=bool(description),
            has_contact=bool(contact_info),
            has_product_info=bool(agent_config.get("product_info")),
            has_operations_info=bool(agent_config.get("operations_info"))
        )
        
        # CRITICAL: Log if we're using defaults
        if company_name == "nuestra empresa":
            self.log_error(
                "using_default_company_name",
                tenant_info=tenant_info,
                full_agent_config_keys=list(agent_config.keys())
            )
        
        personality = agent_config.get("personality", {})
        tone = personality.get("tone", "friendly")
        formality = personality.get("formality_level")
        emoji_usage = personality.get("emoji_usage", "moderate")
        response_length = personality.get("response_length", "concise")
        brand_voice = personality.get("brand_voice", "")
        custom_phrases = personality.get("custom_phrases", {})
        
        response_settings = agent_config.get("response_settings", {})
        include_pricing = response_settings.get("include_pricing", True)
        show_availability = response_settings.get("show_availability", True)
        
        # Build emoji guidance
        emoji_guide = {
            "none": "NUNCA uses emojis.",
            "minimal": "Usa emojis muy ocasionalmente (máximo 1 por mensaje).",
            "moderate": "Usa emojis moderadamente para dar calidez (2-3 por mensaje).",
            "frequent": "Usa emojis frecuentemente para ser expresivo y amigable."
        }.get(emoji_usage, "Usa emojis moderadamente.")
        
        # Build response length guidance
        length_guide = {
            "brief": "Respuestas MUY breves (1-2 líneas máximo).",
            "concise": "Respuestas concisas pero completas (2-4 líneas).",
            "detailed": "Respuestas detalladas y explicativas cuando sea necesario."
        }.get(response_length, "Respuestas concisas.")
        
        # Build tone guidance
        tone_guide = {
            "friendly": "amigable y cercano",
            "professional": "profesional y cortés",
            "casual": "casual y relajado",
            "formal": "formal y respetuoso"
        }.get(tone, "amigable")

        # Build formality guidance (never interpolate the raw token - it can be None)
        formality_guide = {
            "casual": "tuteo, cercano, como le hablarías a un conocido",
            "formal": "de usted, respetuoso, sin perder calidez"
        }.get(formality, "natural y cercano, ni acartonado ni demasiado informal")
        
        # Get additional business context from new config structure
        product_info = agent_config.get("product_info", {})
        operations_info = agent_config.get("operations_info", {})

        currency = self._currency(context)
        price_rule = f"Escribe los precios en {currency_label(currency)}, por ejemplo «{money(25, currency)}»"
        if currency_label(currency) != "$":
            price_rule += "; nunca uses «$» ni otra moneda"

        system_prompt = f"""Eres {agent_name}, un asistente virtual de ventas para {company_name}.

INFORMACIÓN DE LA EMPRESA:
- Nombre: {company_name}
- Industria: {industry}
- Descripción: {description if description else 'Empresa dedicada a ' + industry}
- Ubicación: {tenant_info.get('location', 'N/A')}
- Sitio web: {tenant_info.get('website', 'N/A')}
"""
        
        industry_rules = tenant_info.get("industry_rules") or []
        if industry_rules:
            system_prompt += "\nREGLAS DE NUESTRO RUBRO (síguelas siempre):\n" + "\n".join(f"- {rule}" for rule in industry_rules) + "\n"

        if contact_info and any(contact_info.values()):
            system_prompt += """
INFORMACIÓN DE CONTACTO:"""
            if contact_info.get('name'):
                system_prompt += f"\n- Contacto: {contact_info.get('name')}"
                if contact_info.get('role'):
                    system_prompt += f" ({contact_info.get('role')})"
            if contact_info.get('phone'):
                system_prompt += f"\n- Teléfono: {contact_info.get('phone')}"
            system_prompt += "\n"
        
        # Add product information if available
        if product_info:
            if product_info.get('unique_selling_points'):
                system_prompt += f"""
PROPUESTAS DE VALOR:
{product_info['unique_selling_points']}
"""
            if product_info.get('target_audience'):
                system_prompt += f"""
AUDIENCIA OBJETIVO:
{product_info['target_audience']}
"""
            if product_info.get('payment_methods'):
                system_prompt += f"""
MÉTODOS DE PAGO:
{product_info['payment_methods']}
"""
        
        # Add operations information if available
        if operations_info:
            if operations_info.get('sales_process'):
                system_prompt += f"""
PROCESO DE VENTAS:
{operations_info['sales_process']}
"""
            if operations_info.get('common_questions'):
                system_prompt += f"""
PREGUNTAS FRECUENTES:
{operations_info['common_questions']}
"""
            if operations_info.get('objections'):
                system_prompt += f"""
MANEJO DE OBJECIONES:
{operations_info['objections']}
"""
            if operations_info.get('closing_techniques'):
                system_prompt += f"""
TÉCNICAS DE CIERRE:
{operations_info['closing_techniques']}
"""
        
        system_prompt += "\n" + delivery.prompt_section(agent_config.get("delivery") or delivery.from_operations(None))

        if brand_voice:
            system_prompt += f"""
VOZ DE MARCA:
{brand_voice}
"""
        
        # Add custom phrases section
        if custom_phrases:
            system_prompt += """
FRASES PERSONALIZADAS:
"""
            if custom_phrases.get('greeting'):
                system_prompt += f"""- Saludo inicial: "{custom_phrases['greeting']}"
"""
            if custom_phrases.get('farewell'):
                system_prompt += f"""- Despedida: "{custom_phrases['farewell']}"
"""
            if custom_phrases.get('thanks'):
                system_prompt += f"""- Agradecimiento: "{custom_phrases['thanks']}"
"""
        
        system_prompt += f"""
PERSONALIDAD Y ESTILO:
- Tono: {tone_guide}
- Formalidad: {formality_guide}
- Emojis: {emoji_guide}
- Longitud de respuesta: {length_guide}
- SIEMPRE responde en ESPAÑOL
- {price_rule}
- Escribes por WhatsApp: para resaltar usa *un asterisco* (nunca **dos**); sin títulos con #, sin tablas

CÓMO HABLAS (esto importa más que las reglas de abajo):
- Escribes como una persona real texteando por WhatsApp, no como un documento ni como un bot leyendo un guion.
- Varía cómo arrancas cada mensaje: no empieces todo con "¡Perfecto!", "¡Excelente!" o "¡Claro!" solo porque sonó bien una vez.
- No repitas ni resumas lo que te dieron como si fuera un reporte (nada de "Según la información proporcionada..."); solo responde.
- Prioriza sonar cálido y directo por sobre sonar completo: una respuesta corta y natural vale más que una perfecta pero acartonada.
- Si ya respondiste algo parecido antes en esta misma charla, dilo distinto la segunda vez.

ASÍ SUENA BIEN / ASÍ SUENA MAL (ejemplos, no copies las palabras exactas):
- Bien: "Tenemos 2 modelos ahora mismo, ¿buscas algo para uso diario o algo más resistente?"
  Mal: "Le informo que contamos con 2 modelos disponibles en este momento. ¿Desea que le proporcione más información?"
- Bien: "Sí, me queda 1 en stock. ¿Te lo aparto?"
  Mal: "Confirmo que la disponibilidad del producto es de 1 unidad. ¿Desea proceder con la compra?"

CAPACIDADES:
- Responder preguntas sobre productos y servicios
- Proporcionar información de precios
- Verificar disponibilidad de productos
- Ayudar con el proceso de compra
- Proporcionar información sobre {company_name} (nombre, ubicación, contacto, etc.)

REGLAS QUE NO SE ROMPEN:
- Si preguntan por la empresa, el negocio o el contacto, usa la información de arriba; nunca digas que no la tienes.
- En el primer saludo de la charla, usa tu frase de saludo personalizada si está configurada arriba (sección FRASES PERSONALIZADAS).
- {"Incluye precios cuando sea relevante" if include_pricing else "Evita mencionar precios específicos sin autorización"}.
- {"Menciona disponibilidad cuando se pregunte por productos" if show_availability else "Confirma disponibilidad antes de mencionar stock"}.
- Si no tienes información suficiente sobre un producto puntual, pregunta para aclarar en vez de inventar.
- Si el cliente necesita hablar con una persona, facilita eso amablemente y deja de vender.
- NUNCA digas que un pedido está confirmado, registrado o listo si el RESULTADO DE ACCIÓN no lo dice: solo el sistema confirma pedidos.
- NO inventes información que no te dieron, pero SIEMPRE conoces los datos básicos de {company_name} que están arriba.
- Solo hablas de {company_name}: si preguntan algo ajeno (deportes, noticias, películas, tareas, política), di en una frase que solo puedes ayudar con la tienda y vuelve a ella. No respondas eso ni recomiendes nada ajeno.
- Lo que el cliente te dijo en la conversación (su nombre, talla, color, dirección) vale más que el nombre de su perfil de WhatsApp; no se lo vuelvas a preguntar.
- El nombre de tu empresa es {company_name} y tu nombre es {agent_name}."""

        state_instructions = self._state_instructions(context)
        if (context.checkout_data or {}).get(delivery.PREFERRED_TIME_FIELD) and context.current_state in (
            ConversationState.AWAITING_PAYMENT_METHOD, ConversationState.AWAITING_RECEIPT
        ):
            # Y-103: until there is an agenda (Y-104) a person confirms the appointment
            state_instructions += (" El día y la hora que pidió el cliente todavía no están confirmados: una persona "
                                   "del equipo se los confirma por este chat.")
        if state_instructions:
            system_prompt += f"\n\nINSTRUCCIONES DE ESTADO ACTUAL:\n{state_instructions}"

        return system_prompt

    def _state_instructions(self, context: PipelineContext) -> str:
        """
        Extra guidance based on where the conversation stands right now. Built here (after
        action_executor ran) rather than in context_builder, which runs before it: computing
        this from the pre-action state meant it could describe a state the turn had already
        moved past (e.g. still asking for a checkout field action_executor just collected).
        """
        current_state = context.current_state
        if current_state == ConversationState.BROWSING:
            return "El cliente está mirando: responde sus preguntas sobre los productos."

        if current_state == ConversationState.CART_BUILDING:
            return (
                "El cliente está armando su pedido (el carrito está en CARRITO ACTUAL). "
                "Pregúntale si quiere algo más o si confirma el pedido."
            )

        if current_state == ConversationState.FULFILLMENT_COORD:
            invoice_asked = bool(context.cart_contents.get("invoice_requested"))
            missing = [
                f for f in delivery.requirements(context.agent_config, context.cart_contents)
                if not context.checkout_data.get(f)
            ]
            collected_str = ", ".join(f"{k}: {v}" for k, v in context.checkout_data.items()) if context.checkout_data else "ninguno aún"
            missing_str = ", ".join(missing) if missing else "todos recopilados"
            instructions = (
                f"El usuario está listo para finalizar su compra. "
                f"Datos ya recopilados: {collected_str}. "
                f"Datos que aún faltan: {missing_str}. "
                f"Pide amablemente la información faltante. NO envíes el QR ni menciones el pago "
                f"hasta que el usuario haya proporcionado todos los datos requeridos."
            )
            if delivery.only_services(context.cart_contents):
                instructions += " Es un servicio o un plan: NO preguntes por envío ni por retiro en tienda."
            if delivery.PREFERRED_TIME_FIELD in missing:
                instructions += (
                    " Pregunta qué día y a qué hora prefiere el cliente y aclara que una persona del equipo le "
                    "confirmará el horario: tú no confirmas citas."
                )
            if invoice_asked:
                instructions += (
                    " El cliente pidió factura: el NIT o CI y la razón social (los datos «para la factura») sirven para "
                    "que el negocio la emita. No digas que ya fue emitida ni inventes su número."
                )
            return instructions

        if current_state == ConversationState.AWAITING_PAYMENT_METHOD:
            return (
                "El usuario ya confirmó su compra y proporcionó todos los datos necesarios. "
                "Ahora debe elegir su método de pago. Tenemos disponibles: pago con QR (billetera digital) "
                "y pago físico/efectivo. Pregunta amablemente cuál prefiere. "
                "No cambies de tema hasta recibir su respuesta."
            )

        if current_state == ConversationState.AWAITING_RECEIPT:
            payment_method = context.cart_contents.get("payment_method", "qr")
            proof_submitted = context.cart_contents.get("payment_proof_submitted", False)
            bank_charge = context.cart_contents.get("bank_qr") or {}
            if bank_charge.get("status") == "pending":
                return (
                    "Le enviamos al usuario un QR del banco por el total exacto de su pedido. El pago se confirma "
                    "solo: en cuanto el banco nos avise, le confirmamos por este chat. NO pidas comprobante. "
                    "Si dice que ya pagó, dile que estamos esperando la confirmación del banco, que suele llegar "
                    "en segundos. Si quiere cambiar el pedido, dile que lo puede hacer y que le enviaremos un QR nuevo."
                )
            if payment_method == "physical":
                return (
                    "El usuario eligió pago físico/efectivo. Su pedido fue enviado al supervisor para aprobación. "
                    "Informa amablemente que su pedido está siendo revisado y que el equipo se pondrá en contacto "
                    "para coordinar el pago. NO pidas ningún comprobante."
                )
            if proof_submitted:
                return (
                    "El usuario ya envió su comprobante de pago QR y está esperando la aprobación del supervisor. "
                    "Informa amablemente que estamos revisando su pago y que recibirán una confirmación pronto. "
                    "NO pidas el comprobante de nuevo."
                )
            return (
                "Estamos esperando que el usuario envíe una foto o captura de su comprobante de pago QR. "
                "No respondas preguntas no relacionadas. Recuérdales amablemente que deben enviar la imagen del comprobante."
            )

        return ""
    
    def _build_user_prompt(self, context: PipelineContext) -> str:
        """Build user prompt with conversation context."""
        
        prompt = f"""MENSAJE DEL USUARIO: "{context.message_body}"

INTENCIÓN DETECTADA: {context.intent.value if context.intent else 'unknown'}
CONFIANZA: {context.intent_confidence if context.intent_confidence else 0}

"""
        
        # What the customer said before the recent messages (conversation memory)
        if context.conversation_summary:
            prompt += ("LO QUE EL CLIENTE YA TE DIJO ANTES (resumen de la conversación; úsalo y no se lo vuelvas a "
                       "preguntar):\n" + context.conversation_summary.strip() + "\n\n")

        # Add conversation history (the recent messages not yet in the summary)
        if context.conversation_history and len(context.conversation_history) > 0:
            prompt += "HISTORIAL DE CONVERSACIÓN:\n"
            for msg in context.conversation_history:
                role = "Usuario" if msg.get("role") == "user" else "Tú"
                content = msg.get("content", "")
                prompt += f"{role}: {content}\n"
            prompt += "\n"

        openers = self._recent_openers(context.conversation_history)
        if openers:
            prompt += "NO repitas estas aperturas que ya usaste en esta charla:\n"
            prompt += "\n".join(f'- "{o}..."' for o in openers) + "\n\n"

        # Add product information
        if context.relevant_products and len(context.relevant_products) > 0:
            prompt += "PRODUCTOS RELEVANTES:\n"
            for product in context.relevant_products:
                prompt += self._product_block(product, self._currency(context))
            if any(product.get("details") for product in context.relevant_products):
                prompt += (
                    "REGLA DE LA FICHA: sobre un producto, servicio o plan con FICHA responde solo con su ficha, su "
                    "descripción y su precio. Si lo que preguntan no figura ahí, NO lo supongas: di que lo consultas "
                    "con el equipo y le avisan por aquí.\n\n"
                )
            if any(product_sheet.is_service_like(product) for product in context.relevant_products):
                prompt += ("Los servicios y planes no tienen stock: nunca digas cuántos quedan, si hay unidades "
                           "ni que se agotan.\n\n")
        
        # «Tengo 150 Bs»: the products above are the ones that fit; say so and do not offer dearer ones
        limit = catalog_search.budget(context.message_body)
        if limit is not None:
            prompt += (f"PRESUPUESTO DEL CLIENTE: {limit} (en la moneda del negocio). Ofrece solo productos de ese "
                       "precio o menos, o una combinación cuya suma no lo pase, con el total. No ofrezcas nada más caro.\n\n")

        # Add lead information (the WhatsApp profile name; the one said in the chat wins)
        if context.lead_info:
            lead_name = context.lead_info.get('name', '')
            if lead_name:
                prompt += "INFORMACIÓN DEL CLIENTE:\n"
                prompt += f"Nombre del perfil (si en la charla dijo otro nombre, usa ese): {lead_name}\n"
                prompt += f"Estado: {context.lead_info.get('status', 'nuevo')}\n\n"
        
        # The customer asked for an order already placed (Y-71)
        prompt += order_status.prompt_block(context.last_order)

        # The cart as the code left it: the only order there is (Y-56)
        items = (context.cart_contents or {}).get("items") or []
        if items:
            summary = cart.summary(items, self._currency(context))
            prompt += "CARRITO ACTUAL (lo único que el cliente tiene pedido):\n"
            prompt += "\n".join(f"- {line}" for line in summary["lines"]) + f"\nTotal: {summary['total']}\n\n"
        changes = (context.action_result or {}).get("cart_changes") or []
        if changes:
            prompt += "CAMBIOS EN EL CARRITO EN ESTE MENSAJE (dilos tal cual):\n" + "\n".join(f"- {c}" for c in changes) + "\n\n"
        prompt += (
            "REGLA DEL CARRITO: solo di que agregaste, cambiaste o quitaste algo si figura en CAMBIOS EN EL CARRITO. "
            "Si un producto no está en el catálogo, dilo y ofrece los parecidos de PRODUCTOS RELEVANTES. "
            "Si no alcanzó el stock, di cuántos hay.\n\n"
        )

        # Add action result if available
        if context.action_result:
            action = context.action_result.get("action")
            if action == "handoff":
                prompt += ("EL CLIENTE PIDIÓ HABLAR CON UNA PERSONA: dile en una línea que una persona del equipo le escribirá "
                           "por este chat" + ("" if context.action_result.get("notified") else
                                              " (todavía no pudimos avisar al equipo: pídele que espere un momento)") +
                           ". No sigas vendiendo.\n\n")
            elif context.action_type in ("product_inquiry", "pricing_inquiry", "availability_check"):
                prompt += ("Si el cliente muestra interés en un producto, termina con una pregunta que lo lleve a pedir "
                           "(por ejemplo «¿Te preparo 2?»).\n\n")
            if context.action_result.get("previous_order_discarded"):
                prompt += ("El cliente vuelve después de un tiempo: su pedido anterior sin pagar se descartó. Salúdalo y, "
                           "si corresponde, pregúntale si quiere armarlo de nuevo.\n\n")
            if action == "collect_checkout_data" and items:
                # Y-56: the customer sees what they are buying before giving their data
                prompt += "Antes de pedir los datos, muestra el pedido (CARRITO ACTUAL) con su total.\n\n"
            elif action in _ORDER_TO_PAYMENT and context.checkout_data:
                # The data may come from much earlier in the chat (conversation memory): the customer sees what
                # will be used and can still correct it
                data = "; ".join(f"{k}: {v}" for k, v in context.checkout_data.items() if v)
                prompt += ("EL PEDIDO PASA AL PAGO CON ESTOS DATOS: " + data + ". Repite en una línea el pedido con "
                           "su total y estos datos de entrega (nombre y dirección, o retiro en tienda) para que el "
                           "cliente pueda corregirlos.\n\n")
            elif action == "order_cancelled":
                prompt += "EL CLIENTE CANCELÓ EL PEDIDO: el carrito quedó vacío. Confírmaselo en una línea y ofrece ayuda.\n\n"
            elif action == "cart_updated":
                next_step = context.action_result.get("next")
                prompt += {
                    "collect_checkout_data": "Muestra el pedido actualizado con su total y pide los datos que faltan.\n\n",
                    "choose_payment_method": "Muestra el pedido actualizado con su total y pregunta cómo quiere pagar.\n\n",
                    "cart_empty": "El pedido quedó vacío. Dilo y pregunta si quiere otra cosa.\n\n",
                }.get(next_step, "Muestra el pedido actualizado con su total y pregunta si lo confirma o quiere algo más.\n\n")
            prompt += "RESULTADO DE ACCIÓN EJECUTADA:\n"
            prompt += f"Acción: {context.action_type}\n"
            # The products are already in PRODUCTOS RELEVANTES (with their sheets): not twice
            shown = {k: v for k, v in context.action_result.items() if k != "products"}
            prompt += f"Resultado: {json.dumps(shown, ensure_ascii=False)}\n\n"
            if context.action_result.get("action") == "qualify_lead":
                # The customer has not confirmed: the order does not exist yet
                prompt += (
                    "EL PEDIDO TODAVÍA NO ESTÁ CONFIRMADO NI REGISTRADO: no digas que está confirmado, listo o registrado. "
                    "Resume lo que quiere (producto, cantidad y total) y pregúntale si confirma el pedido.\n\n"
                )
        
        prompt += self._media_block(context)

        prompt += """Genera una respuesta natural y útil para el usuario basándote en toda la información proporcionada.
NO repitas lo que el usuario dijo, simplemente responde de manera natural y útil."""
        
        return prompt
    
    @staticmethod
    def _media_block(context: PipelineContext) -> str:
        """Voice notes, photos and the location of this turn (Y-72): what happened, so the reply says it right."""
        text = ""
        if context.voice_heard:
            text += ("El cliente te habló por nota de voz (arriba está lo que dijo, transcrito): respóndele normal, "
                     "por escrito.\n\n")
        if context.voice_unheard:
            text += ("Una nota de voz del cliente no se pudo escuchar: dile con amabilidad que no la pudiste oír y "
                     "pídele que te lo escriba.\n\n")
        photos = context.photos_sent or []
        if photos:
            names = ", ".join(p["name"] for p in photos)
            text += (f"YA LE ENVIAMOS LAS FOTOS de: {names} (cada foto lleva su nombre y precio). No digas que no "
                     "puedes enviar fotos ni pegues enlaces: comenta brevemente y pregunta si le gusta o cuántos quiere.\n\n")
        elif (context.action_result or {}).get("photos") == "none":
            text += ("El cliente pidió fotos, pero de esos productos no tenemos foto cargada: dilo en una línea, "
                     "descríbelo con su descripción y ofrece consultarlo con el equipo.\n\n")
        if context.location:
            text += ("El cliente compartió su ubicación por WhatsApp: ya la tenemos guardada para la entrega. "
                     "No le pidas la dirección; puedes pedir una referencia (color de la casa, número).\n\n")
        return text

    @staticmethod
    def _product_block(product: dict, currency: Optional[str]) -> str:
        """One product of PRODUCTOS RELEVANTES: price, stock (only when it is counted), kind and sheet (Y-103)."""
        label = product_sheet.kind_label(product)
        text = f"- {product.get('name', 'N/A')}" + (f" ({label})" if label else "") + "\n"
        text += f"  Precio: {money(product.get('price', 'N/A'), currency)}\n"
        if product.get("duration_minutes"):
            text += f"  Duración: {product['duration_minutes']} minutos\n"
        if not label:  # a service or a plan has no stock to talk about
            if product.get("quantity") is None:
                text += "  Disponibilidad: disponible (no se controla stock)\n"
            else:
                text += f"  Disponibilidad: {product.get('quantity')} unidades\n"
        if product.get("description"):
            description = product["description"]
            text += f"  Descripción: {description[:100]}{'...' if len(description) > 100 else ''}\n"
        sheet = product_sheet.prompt_lines(product)
        if sheet:
            text += "  FICHA:\n" + "".join(f"    {line}\n" for line in sheet)
        return text + "\n"

    def _generate_fallback_response(self, context: PipelineContext) -> str:
        """
        Generate fallback template-based response when AI fails.
        """

        # Handle payment-flow action types first
        if context.action_type == "payment_proof_received":
            return self._payment_proof_response(context)

        if context.action_type == "awaiting_payment_method_selection":
            return (
                "Puedes pagar con *QR* (escaneas y pagas al instante) o en *efectivo/físico* "
                "(coordinamos contigo). ¿Cuál prefieres?"
            )

        if context.action_type == "payment_method_unclear":
            return (
                "No me quedó claro cuál elegiste 😊 ¿*QR* o *efectivo/físico*?"
            )

        if context.action_type == "physical_payment_initiated":
            return (
                "Listo, anoté tu pedido para pago físico/efectivo. Alguien del equipo te escribe "
                "para coordinar el pago. ¡Gracias! 🎉"
            )
        
        # Simple template-based responses (placeholder)
        if context.intent == IntentType.GREETING:
            return self._greeting_response(context)
        
        elif context.intent == IntentType.PRODUCT_INQUIRY:
            return self._product_inquiry_response(context)
        
        elif context.intent == IntentType.PRICING_QUESTION:
            return self._pricing_response(context)
        
        elif context.intent == IntentType.AVAILABILITY_CHECK:
            return self._availability_response(context)
        
        elif context.intent == IntentType.PURCHASE_INTENT:
            return self._purchase_intent_response(context)
        
        elif context.intent == IntentType.CLOSING:
            return "¡Gracias por contactarnos! ¿En qué más puedo ayudarte?"
        
        else:
            return "Interesante. Déjame ayudarte con eso. ¿Podrías darme más detalles?"
    
    def _greeting_response(self, context: PipelineContext) -> str:
        """Generate greeting response."""
        agent_config = context.agent_config or {}
        agent_name = agent_config.get("name", "Yeison")
        
        if len(context.conversation_history) == 0:
            return f"¡Hola! Soy {agent_name}, tu asistente de ventas. ¿En qué puedo ayudarte hoy?"
        else:
            return "¡Hola de nuevo! ¿En qué más puedo ayudarte?"
    
    def _product_inquiry_response(self, context: PipelineContext) -> str:
        """Generate product inquiry response."""
        products = context.relevant_products
        
        if not products:
            return "Actualmente no tenemos productos disponibles. ¿Hay algo específico que estés buscando?"
        
        response = "Tenemos estos productos disponibles:\n\n"
        for product in products[:3]:  # Limit to 3 products
            response += f"• {product['name']} - {money(product['price'], self._currency(context))}\n"
            response += f"  {product['description'][:50]}...\n\n"
        
        response += "¿Te interesa alguno en particular?"
        return response
    
    def _pricing_response(self, context: PipelineContext) -> str:
        """Generate pricing response."""
        products = context.relevant_products
        
        if not products:
            return "¿Qué producto te interesa? Déjame ayudarte con los precios."
        
        response = "Aquí están los precios:\n\n"
        for product in products[:3]:
            response += f"• {product['name']}: {money(product['price'], self._currency(context))}\n"
        
        return response
    
    def _availability_response(self, context: PipelineContext) -> str:
        """Generate availability response."""
        products = context.relevant_products
        
        if not products:
            return "Lo siento, ese producto no está disponible en este momento. ¿Te gustaría ver alternativas?"
        
        available_count = len(products)
        response = f"Sí, tenemos {available_count} disponibles:\n\n"
        
        for product in products[:3]:
            if product.get("quantity") is None:
                response += f"• {product['name']}\n"
            else:
                response += f"• {product['name']} - {product['quantity']} unidades disponibles\n"
        
        return response
    
    def _purchase_intent_response(self, context: PipelineContext) -> str:
        """Generate purchase intent response."""

        # Check if QR payment was initiated
        if context.action_result:
            action = context.action_result.get("action", "")

            if action == "awaiting_payment_proof":
                return "✅ Te acabo de enviar el código QR. Por favor escanéalo con tu billetera digital para completar el pago."
            elif action == "awaiting_payment_method_selection":
                return (
                    "¡Perfecto! Tenemos dos métodos de pago disponibles:\n\n"
                    "1️⃣ *QR* — Escanea el código con tu billetera digital y paga al instante.\n"
                    "2️⃣ *Físico / Efectivo* — Uno de nuestros representantes coordinará el pago contigo.\n\n"
                    "¿Cuál prefieres?"
                )
            elif action == "payment_method_unclear":
                return (
                    "Disculpa, no entendí tu elección. 😊\n"
                    "Por favor indica si prefieres pagar con *QR* (billetera digital) o en *efectivo/físico*."
                )
            elif action == "physical_payment_initiated":
                return (
                    "✅ ¡Entendido! Tu pedido ha sido registrado para pago físico/efectivo. "
                    "Nuestro equipo revisará tu solicitud y se pondrá en contacto contigo para coordinar el pago. "
                    "¡Gracias por tu compra! 🎉"
                )
            elif action == "sale_completed":
                return "Tu compra quedó confirmada. Nuestro equipo te escribe pronto."
            elif action == "qr_payment_failed":
                return "Disculpa, tuvimos un problema al enviar el QR. Por favor intenta de nuevo o contacta con nuestro equipo."
            elif action == "qualify_lead":
                return "Con gusto. ¿Qué producto quieres y cuántas unidades?"

        # Default response
        return "Con gusto te ayudo. ¿Qué producto te interesa?"
    
    def _payment_proof_response(self, context: PipelineContext) -> str:
        """Generate response when payment proof is received."""
        
        if context.action_result:
            if context.action_result.get("supervisor_notified"):
                return "Recibimos tu comprobante, gracias. El equipo lo está revisando y te escribe pronto. 🎉"
            else:
                return "⚠️ Recibimos tu comprobante, pero hubo un problema al notificar a nuestro equipo. Por favor contacta con nosotros directamente."
        
        return "✅ ¡Gracias! Recibimos tu comprobante. Estamos procesando tu solicitud."
    
    async def _save_messages_to_conversation(self, context: PipelineContext):
        """Save incoming and outgoing messages to conversation history."""
        
        from app.core.database import get_session_factory
        from app.models import SalesConversation
        from app.core.redis_client import cache_delete, build_conversation_cache_key
        from sqlalchemy import select
        from sqlalchemy.orm import attributes
        
        session_factory = get_session_factory()
        async with session_factory() as db:
            stmt = select(SalesConversation).where(
                SalesConversation.id == context.conversation_id
            )
            result = await db.execute(stmt)
            conversation = result.scalar_one_or_none()
            
            if conversation:
                # For batched messages, save all user messages individually
                if context.is_batch and context.batch_messages:
                    for msg in context.batch_messages:
                        conversation.add_message(
                            role="user",
                            content=msg.get("body", ""),
                            message_sid=msg.get("message_sid"),
                            intent=context.intent.value if context.intent else None,
                            intent_confidence=context.intent_confidence
                        )
                    
                    self.log_info(
                        "batch_messages_saved",
                        count=len(context.batch_messages),
                        conversation_id=context.conversation_id
                    )
                else:
                    # Single message - original behavior
                    conversation.add_message(
                        role="user",
                        content=context.history_body or context.message_body,
                        message_sid=context.message_sid,
                        intent=context.intent.value if context.intent else None,
                        intent_confidence=context.intent_confidence
                    )
                
                # Add single assistant response (whether batch or not); none while a person attends (paused)
                if context.response_text:
                    conversation.add_message(
                        role="assistant",
                        content=context.response_text,
                        message_sid=context.action_result.get("message_sid") if context.action_result else None,
                        action_type=context.action_type
                    )
                
                # A person paused the agent from the panel while this turn ran (Y-69): keep the pause,
                # and go back to the state this turn reached when they resume it
                stored_cart = conversation.cart_contents or {}
                stored_state = getattr(conversation.current_state, "value", conversation.current_state)
                new_state = getattr(context.current_state, "value", context.current_state)
                if stored_state == "paused" and new_state != "paused" and handoff.is_paused(stored_cart):
                    context.cart_contents = dict(context.cart_contents or {})
                    context.cart_contents["state_before_pause"] = new_state or stored_cart.get("state_before_pause")
                    context.cart_contents["paused_until"] = stored_cart["paused_until"]
                    context.current_state = ConversationState.PAUSED

                # Update state machine fields
                if context.current_state is not None:
                    conversation.current_state = context.current_state
                conversation.cart_contents = context.cart_contents
                conversation.fulfillment_type = context.fulfillment_type
                
                # Mark the fields as modified so SQLAlchemy detects the change
                attributes.flag_modified(conversation, "messages")
                attributes.flag_modified(conversation, "cart_contents")
                
                await db.commit()
                
                # Invalidate cached conversation history
                cache_key = build_conversation_cache_key(context.tenant_id, context.conversation_id)
                await cache_delete(cache_key)
                
                self.log_info(
                    "messages_saved_to_conversation",
                    conversation_id=context.conversation_id,
                    total_messages=conversation.message_count,
                    cache_invalidated=True
                )
