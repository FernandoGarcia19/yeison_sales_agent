"""
Stage after identification: the plan limit and rate limit of the business (Y-17).

A halted turn skips the rest of the pipeline and the model:
- over the per-customer rate limit (spam, a loop between bots) the turn gets no answer;
- over the business limit per hour the customer gets a fixed «we are busy» message (once that
  hour) and the supervisor is told (once that hour);
- past the plan limit the customer gets the fixed handoff message and the supervisor is told
  (both once every few hours per customer).
"""

import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.integrations.whatsapp.client import send_whatsapp_message
from app.schemas.pipeline import PipelineContext
from app.services import usage_gate
from app.services.notification_service import NotificationService
from app.services.pipeline.base import BasePipelineStage


class UsageGateStage(BasePipelineStage):
    async def process(self, context: PipelineContext) -> PipelineContext:
        if context.error or not context.tenant_id or context.halted:
            return context
        over = await usage_gate.limited(context.tenant_id, context.agent_instance_id, context.sender_phone)
        if over:
            context.halted = "rate_limited"
            if over == "business":
                await self._busy(context)
            return context
        if await usage_gate.plan_state(context.tenant_id) != "blocked":
            return context

        context.halted = "plan_limit"
        if not await usage_gate.first_handoff(context.agent_instance_id, context.sender_phone):
            self.log_info("plan_limit_turn_skipped", tenant_id=context.tenant_id, customer=context.sender_phone)
            return context
        try:
            context.response_text = usage_gate.PLAN_LIMIT_MESSAGE
            await send_whatsapp_message(to=context.sender_phone, body=usage_gate.PLAN_LIMIT_MESSAGE,
                                        from_number=context.recipient_phone)
        except Exception as exc:
            self.log_error("plan_limit_message_failed", error=str(exc))
        supervisor = ((context.agent_config or {}).get("integrations") or {}).get("supervisor_number")
        if supervisor:
            try:
                await NotificationService.notify_handoff_request(
                    supervisor_number=supervisor, agent_phone=context.recipient_phone,
                    customer_phone=context.sender_phone, customer_name=context.profile_name,
                    reason="Se alcanzó el límite mensual del plan: el agente ya no responde con IA. Atiende a este cliente.",
                    conversation_context=context.message_body)
            except Exception as exc:
                self.log_error("plan_limit_handoff_failed", error=str(exc))
        self.log_info("plan_limit_handoff", tenant_id=context.tenant_id, customer=context.sender_phone)
        return context

    async def _busy(self, context: PipelineContext) -> None:
        """The business passed its turns for this hour: nobody is left waiting without knowing."""
        if await usage_gate.first_busy_reply(context.agent_instance_id, context.sender_phone):
            try:
                context.response_text = usage_gate.BUSY_MESSAGE
                await send_whatsapp_message(to=context.sender_phone, body=usage_gate.BUSY_MESSAGE,
                                            from_number=context.recipient_phone)
            except Exception as exc:
                self.log_error("busy_message_failed", error=str(exc))
        if not await usage_gate.first_busy_alert(context.tenant_id):
            return
        limit, window = usage_gate.tenant_limit()
        tz = ((context.agent_config or {}).get("business_hours") or {}).get("timezone") or "America/La_Paz"
        try:
            zone = ZoneInfo(tz)
        except Exception:
            zone = timezone(timedelta(hours=-4))  # La Paz, when the image has no time zone data
        until = datetime.fromtimestamp(int(time.time()) // window * window + window, timezone.utc).astimezone(zone)
        until = until.strftime("%H:%M")
        integrations = (context.agent_config or {}).get("integrations") or {}
        telegram = integrations.get("telegram") or {}
        try:
            if settings.telegram_bot_token and telegram.get("enabled") and telegram.get("supervisor_chat_id"):
                from app.services import telegram_service
                await telegram_service.send_busy_notification(telegram["supervisor_chat_id"],
                                                              {"limit": limit, "until": until})
            elif integrations.get("supervisor_number"):
                await NotificationService.notify_handoff_request(
                    supervisor_number=integrations["supervisor_number"], agent_phone=context.recipient_phone,
                    customer_phone=context.sender_phone, customer_name=context.profile_name,
                    reason=(f"Tu agente pasó el límite de {limit} mensajes por hora: hasta las {until} los "
                            f"clientes reciben un mensaje fijo. Atiéndelos por WhatsApp."),
                    conversation_context=context.message_body)
        except Exception as exc:
            self.log_error("busy_alert_failed", error=str(exc))
        self.log_info("busy_alert", tenant_id=context.tenant_id, limit=limit)
