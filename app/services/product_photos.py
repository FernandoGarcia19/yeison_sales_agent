"""
Product photos on WhatsApp (Y-72).

«¿Me mandas foto de la polera negra?»: the only image the agent used to send was the payment QR.
Now, when the customer asks to see a product, the agent sends up to PRODUCT_PHOTOS_MAX photos, each
with its name and price as the caption, before its text reply.

- The products come from this turn's catalogue match (app/services/catalog_search.py), so only the
  business's own products are candidates; a photo is sent only if its R2 key is under the business's
  folder (tenants/<tenant id>/…): a key of another business is never signed.
- The small model chooses which of those products the customer wants to see (by id); the code checks
  the ids, signs the links (PRODUCT_PHOTO_URL_SECONDS) and sends them with send_whatsapp_message.
- If none of them has a photo, the reply says so instead of promising one.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

import structlog

from app.core import simulation
from app.core.config import settings
from app.core.money import money
from app.services.purchase_confirmation import normalize

logger = structlog.get_logger()

_ASKS = re.compile(
    r"\b(foto\w*|imagen\w*|pic|pics|muestr\w*|mostr\w*|ensen\w*)\b"
    r"|\bcomo (se ve|se ven|luce|lucen|queda|quedan)\b"
    r"|\bver (el|la|los|las) (modelo|color|diseno)\w*"
)


def asks_for_photos(message: Optional[str]) -> bool:
    """«Mándame foto», «¿cómo se ve?», «muéstrame la negra», «quiero ver los modelos»."""
    return bool(_ASKS.search(normalize(message)))


def owned_key(product: Dict[str, Any], tenant_id: Optional[int]) -> Optional[str]:
    """The R2 key of the product's photo, only if it belongs to this business."""
    key = str(product.get("image") or "").strip()
    if not key or not tenant_id or not key.startswith(f"tenants/{tenant_id}/"):
        return None
    return key


def with_photo(products: List[Dict[str, Any]], tenant_id: Optional[int]) -> List[Dict[str, Any]]:
    return [p for p in products if owned_key(p, tenant_id)]


def signed_url(key: str) -> str:
    from app.services import r2_storage

    try:
        return r2_storage.get_presigned_url(key, expires_in=settings.product_photo_url_seconds)
    except Exception:
        if simulation.current():  # the test chat without R2 configured (local)
            return f"simulated://product-photo/{key}"
        raise


async def choose(context: Any, candidates: List[Dict[str, Any]], client: Any) -> List[Dict[str, Any]]:
    """Which of the candidates the customer wants to see; the model answers ids, the code checks them."""
    top = max(1, int(settings.product_photos_max))
    if len(candidates) <= 1:
        return candidates[:1]
    from app.services import llm_usage
    from app.services.pipeline.llm_models import model_for, request_options

    listing = "\n".join(f'- id={p.get("id")}, name="{p.get("name")}"' for p in candidates)
    history = "\n".join(
        f'{"Customer" if m.get("role") == "user" else "Agent"}: {m.get("content", "")}'
        for m in (context.conversation_history or [])[-4:]
    )
    prompt = (
        "A customer of a shop asks on WhatsApp (in Spanish) to see photos of products.\n"
        f"Choose which of these products they want to see, at most {top}, best match first.\n"
        'Return JSON: {"ids": [<product id>, ...]}. Use only ids from the list. If they ask generally '
        '("mándame fotos", "¿qué modelos tienes?"), choose the ones the conversation is about.\n\n'
        f"Products with a photo:\n{listing}\n\n"
        + (f"Recent conversation:\n{history}\n\n" if history else "")
        + f'Latest customer message: "{context.message_body}"\n\nReturn only valid JSON.'
    )
    by_id = {str(p.get("id")): p for p in candidates}
    try:
        model = model_for("photo_selection")
        response = await client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": prompt}], temperature=0.1,
            extra_body=request_options(context, "photo_selection", max_completion_tokens=100),
            response_format={"type": "json_object"},
        )
        llm_usage.record(context, "sales.photo_selection", model, response)
        ids = json.loads(response.choices[0].message.content.strip()).get("ids") or []
        chosen = []
        for raw in ids if isinstance(ids, list) else []:
            product = by_id.get(str(raw))
            if product and product not in chosen:
                chosen.append(product)
        return chosen[:top] or candidates[:1]
    except Exception as exc:
        logger.warning("photo_selection_failed", error=str(exc))
        return candidates[:1]  # the best catalogue match


def caption(product: Dict[str, Any], currency: Optional[str]) -> str:
    return f"*{product.get('name')}* — {money(product.get('price'), currency)}"


async def send(context: Any, products: List[Dict[str, Any]], currency: Optional[str]) -> List[Dict[str, Any]]:
    """Send each photo with its caption; returns what was sent (a failed photo is skipped)."""
    from app.integrations.whatsapp.client import send_whatsapp_message

    sent = []
    for product in products:
        key = owned_key(product, context.tenant_id)
        if not key:
            continue
        try:
            await send_whatsapp_message(to=context.sender_phone, body=caption(product, currency),
                                        from_number=context.recipient_phone, media_url=signed_url(key))
            sent.append({"id": product.get("id"), "name": product.get("name")})
        except Exception as exc:
            logger.warning("product_photo_not_sent", product_id=product.get("id"), error=str(exc))
    if sent:
        logger.info("product_photos_sent", tenant_id=context.tenant_id, count=len(sent))
    return sent
