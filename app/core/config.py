from pydantic_settings import BaseSettings
from typing import Optional

class Settings(BaseSettings):
    # App settings
    app_name: str = "Yeison Sales Agent"
    version: str = "1.0.0"
    debug: bool = False
    
    # WhatsApp provider settings
    whatsapp_provider_default: str = "evolution"
    whatsapp_verify_token: Optional[str] = None
    whatsapp_access_token: Optional[str] = None

    # Legacy Twilio settings (deprecated; keep for rollback only)
    twilio_account_sid: Optional[str] = None
    twilio_auth_token: Optional[str] = None
    twilio_phone_number: Optional[str] = None

    # Evolution API settings
    evolution_api_url: Optional[str] = None
    evolution_api_key: Optional[str] = None
    evolution_webhook_secret: Optional[str] = None
    evolution_send_text_path: str = "/message/sendText/{instance}"
    evolution_send_media_path: str = "/message/sendMedia/{instance}"
    
    # Database settings
    database_url: Optional[str] = None
    database_pool_size: int = 5
    database_max_overflow: int = 10
    database_pool_timeout: int = 30
    
    # Redis settings  
    redis_url: Optional[str] = None
    redis_ttl: int = 3600  # 1 hour default TTL for cached data
    
    # Message batching settings
    batch_enabled: bool = True  # Enable/disable message batching
    batch_window_seconds: float = 3  # Silence after the last message before answering
    batch_max_wait_seconds: float = 10  # Longest wait from the first message of a batch
    batch_max_messages: int = 5  # Maximum messages per batch (fire early if reached)
    batch_run_timeout_seconds: int = 180  # How long a batch waits for the previous one of the same customer
    
    # AI/LLM settings
    openai_api_key: Optional[str] = None
    # gpt-4-turbo costs ~USD 10/30 per 1M tokens (in/out); gpt-5.4-mini ~USD 0.75/4.50
    openai_model: str = "gpt-5.4-mini"
    # Small model for the internal steps (classification, decision, extraction), e.g. gpt-5.4-nano;
    # empty = openai_model for everything. The reply the customer reads always uses openai_model (Y-16).
    openai_small_model: Optional[str] = None
    # reasoning_effort sent to the model (none, low, medium...). Empty = the model's default. The newer
    # models (gpt-6-*) reason by default and then only take temperature 1: "none" keeps the answer fast,
    # cheap and with our temperature. OPENAI_REASONING_EFFORT for the reply, the SMALL one for internal steps.
    openai_reasoning_effort: Optional[str] = None
    openai_small_reasoning_effort: Optional[str] = None
    # prompt_cache_key per agent and step, so OpenAI reuses the cached prompt prefixes (Y-16)
    prompt_cache_enabled: bool = True
    # USD per 1M tokens for models not in app/services/llm_usage.KNOWN_PRICES, as JSON (Y-15)
    llm_prices: Optional[str] = None
    # Voice notes (Y-72): OpenAI speech to text (always OpenAI, also with OpenRouter on), the longest and
    # heaviest note it takes, and its price per minute for llm_usage (gpt-4o-mini-transcribe: USD 0.003)
    transcription_model: str = "gpt-4o-mini-transcribe"
    transcription_usd_per_minute: float = 0.003
    voice_max_seconds: int = 180
    voice_max_bytes: int = 4 * 1024 * 1024
    # Product photos the agent sends at most per message, and how long their signed links last
    product_photos_max: int = 3
    product_photo_url_seconds: int = 3600
    openai_temperature: float = 0.7
    openai_max_tokens: int = 500
    
    # OpenRouter settings (for testing, compatible with OpenAI SDK)
    use_openrouter: bool = False  # Set to True to use OpenRouter instead of OpenAI
    openrouter_api_key: Optional[str] = None
    openrouter_model: str = "openai/gpt-3.5-turbo"  # Model to use with OpenRouter
    
    # Main Backend API settings (for mutations)
    backend_api_url: Optional[str] = None
    backend_api_key: Optional[str] = None
    backend_api_timeout: int = 30
    
    # Most WhatsApp turns of one business per hour (usage_gate). Over it the customers get a fixed message and
    # the supervisor is told; the per-customer limit is what stops spam and loops between bots.
    sales_rate_per_tenant_hour: int = 1500

    # Cart and payment reminders (Y-73): how often the due ones are looked for; 0 stops sending them.
    # Each agent turns them on in conversation_settings.followup (off by default).
    followup_poll_seconds: int = 60

    # Telegram settings
    telegram_bot_token: Optional[str] = None
    # telegram_webhook_secret: inbound updates must carry X-Telegram-Bot-Api-Secret-Token matching this
    # value; without it the webhook refuses everything except in debug (Y-96).
    telegram_webhook_secret: Optional[str] = None

    # Token encryption — must match the key used by yeison_panel_backend
    # (same Fernet key, 32-byte urlsafe base64-encoded)
    encryption_key: Optional[str] = None

    # Cloudflare R2 Storage
    r2_endpoint_url: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = "yeison-storage"

    # Bank QR through SIP (BMSCYeisonQRGenerator): URL and x-api-key of that service. Empty = off,
    # agents keep the static QR image. bank_qr_notify_key is the key that service sends with its
    # payment notices (its PAYMENT_NOTIFY_KEY).
    bank_qr_api_url: Optional[str] = None
    bank_qr_api_key: Optional[str] = None
    bank_qr_notify_key: Optional[str] = None
    bank_qr_timeout_seconds: float = 25.0
    bank_qr_poll_seconds: int = 60

    class Config:
        env_file = ".env"
        case_sensitive = False
        extra = "ignore"

# Global settings instance
settings = Settings()