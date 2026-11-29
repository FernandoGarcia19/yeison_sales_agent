"""
Stage after the usage gate: the customer's voice notes become text before the classifier (Y-72).

If the turn was only voice notes and none could be heard, the agent asks the customer, kindly, to
write it, and the turn ends there (the models would have nothing to answer). While a person attends
the conversation (paused) nothing is sent: the text is only kept for the inbox.
"""

from app.integrations.whatsapp.client import send_whatsapp_message
from app.schemas.pipeline import ConversationState, PipelineContext
from app.services import handoff, transcription
from app.services.pipeline.base import BasePipelineStage


class TranscriptionStage(BasePipelineStage):
    async def process(self, context: PipelineContext) -> PipelineContext:
        if context.error or context.halted or not context.voice_notes or not context.tenant_id:
            return context
        await transcription.apply(context)
        self.log_info("voice_notes_transcribed", heard=context.voice_heard, unheard=context.voice_unheard)

        paused = context.current_state == ConversationState.PAUSED and handoff.is_paused(context.cart_contents)
        if context.voice_heard or not context.voice_unheard or (context.message_body or "").strip() \
                or context.media_urls or paused:
            return context

        context.halted = "voice_unheard"
        context.action_type = "voice_unheard"
        context.response_text = transcription.ASK_TO_WRITE
        try:
            message_sid = await send_whatsapp_message(to=context.sender_phone, body=transcription.ASK_TO_WRITE,
                                                      from_number=context.recipient_phone)
            context.action_result = {"action": "voice_unheard", "message_sid": message_sid}
        except Exception as exc:
            self.log_error("voice_unheard_message_failed", error=str(exc))
            context.response_text = None
        try:
            from app.services.pipeline.stages.response_generator import ResponseGeneratorStage

            await ResponseGeneratorStage()._save_messages_to_conversation(context)
        except Exception as exc:
            self.log_error("voice_unheard_not_saved", error=str(exc))
        return context
