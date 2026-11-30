"""
Which products of the catalogue the agent works with on this turn.

The agent used to see the first 5 active products, whatever the customer asked: a business with
more could not sell the sixth. Now the whole catalogue is ranked by the words of the message and,
with less weight, of the last messages (so "sí" or "quiero 2" keep the product being discussed).
The sheet of a service or plan counts like its description (Y-103): «¿cuál incluye lavado?» finds it.
"""

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

from app.services import product_sheet
from app.services.purchase_confirmation import normalize

# «Tengo 150 Bs», «mi presupuesto es de 300», «hasta 200 bolivianos», «máximo Bs 100»: what the customer can spend.
# Only when the message talks about money (Bs, bolivianos, presupuesto, plata), so «quiero 2» is not a budget.
_BUDGET = re.compile(
    r"(?:presupuesto(?:\s+es)?(?:\s+de)?|tengo|cuento\s+con|hasta|maximo|no\s+mas\s+de|menos\s+de|solo|gastar)"
    r"\s*(?:bs\.?|bob)?\s*(\d{1,6}(?:[.,]\d{1,2})?)"
)
_MONEY = re.compile(r"\b(?:bs|bob|bolivianos?|presupuesto|plata|dinero|gastar)\b")


def budget(message: Optional[str]) -> Optional[Decimal]:
    """The most the customer says they can spend in this message, or None."""
    text = normalize(message)
    if not _MONEY.search(text):
        return None
    match = _BUDGET.search(text)
    if not match:
        return None
    try:
        value = Decimal(match.group(1).replace(",", "."))
    except InvalidOperation:
        return None
    return value if value > 0 else None


def _price(product: Dict[str, Any]) -> Optional[Decimal]:
    try:
        return Decimal(str(product.get("price")))
    except (InvalidOperation, TypeError):
        return None


def _within_budget(products: List[Dict[str, Any]], message: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """With a budget, the products that fit it, dearest first (so the agent can also suggest combinations)."""
    limit = budget(message)
    if limit is None:
        return None
    fits = [p for p in products if (price := _price(p)) is not None and price <= limit]
    return sorted(fits, key=lambda p: _price(p) or Decimal(0), reverse=True)

# Products shown to the models on one turn (prompt size)
TOP = 8
# Most products read from the database for one business
MAX_CATALOGUE = 500
_HISTORY_MESSAGES = 4
_STOPWORDS = {
    "que", "con", "por", "para", "los", "las", "una", "uno", "unos", "unas", "del", "como", "cuanto",
    "cuanta", "cuantos", "cuantas", "tienen", "tiene", "tienes", "hay", "quiero", "quisiera", "precio",
    "cuesta", "cuestan", "esta", "estan", "son", "mas", "muy", "hola", "buenas", "buenos", "dias", "tardes",
    "noches", "gracias", "favor", "porfa", "pedido", "pedir", "comprar", "venden", "vende", "disponible",
    "disponibles", "producto", "productos", "algo", "este", "esta", "eso", "esa", "ese", "ustedes", "tambien",
}


def _stem(word: str) -> str:
    # "galletas" ~ "galleta", "pantalones" ~ "pantalon", then "tejida" ~ "tejido", "blanca" ~ "blanco"
    for suffix in ("es", "s"):
        if len(word) > 4 and word.endswith(suffix):
            word = word[: -len(suffix)]
            break
    if len(word) > 4 and word[-1] in "ao":
        word = word[:-1]
    return word


def words(text: Optional[str]) -> set:
    return {_stem(w) for w in normalize(text).split() if len(w) >= 3 and w not in _STOPWORDS}


def catalogue_item(product: Any) -> Dict[str, Any]:
    """An inventory_tenant row as the agent works with it. `quantity` is the stock, None when there is none
    to count (a service, a plan, or a product the business does not count)."""
    details = product_sheet.clean(getattr(product, "details", None))
    item = {
        "id": product.id,
        "name": product.product_name,
        "price": str(product.price),
        "quantity": product.quantity if product.tracks_stock else None,
        "description": product.description,
        "kind": product_sheet.kind({"kind": getattr(product, "kind", None)}),
    }
    if getattr(product, "duration_minutes", None):
        item["duration_minutes"] = product.duration_minutes
    if getattr(product, "image", None):
        item["image"] = product.image  # R2 key of its photo (Y-72), sent by app/services/product_photos.py
    if details["fields"] or details["faq"]:
        item["details"] = details
    return item


def _score(product: Dict[str, Any], asked: set, earlier: set) -> int:
    name = words(product.get("name"))
    description = words(product.get("description")) | words(product_sheet.text(product.get("details")))
    return 4 * len(name & asked) + len(description & asked) + 2 * len(name & earlier)


def _earlier(history: Optional[List[Dict[str, Any]]]) -> set:
    return set().union(*(words(m.get("content")) for m in (history or [])[-_HISTORY_MESSAGES:])) if history else set()


def rank(products: List[Dict[str, Any]], message: Optional[str],
         history: Optional[List[Dict[str, Any]]] = None, top: int = TOP) -> List[Dict[str, Any]]:
    """The products the conversation is about, best first; a sample of the catalogue if it names none.
    With a budget («tengo 150 Bs») only what fits it: what it names first, else the dearest that fit."""
    asked, earlier = words(message), _earlier(history)
    fits = _within_budget(products, message)
    if fits is not None:
        asked = {w for w in asked if not w.isdigit()}  # the amount is not a product word
        named_fits = [p for p in fits if _score(p, asked, set())]
        return (named_fits or fits)[:top]
    scored = []
    for position, product in enumerate(products):
        score = _score(product, asked, earlier)
        if score:
            scored.append((-score, position, product))
    if not scored:
        return products[:top]
    return [product for _, _, product in sorted(scored, key=lambda item: item[:2])[:top]]


def named(products: List[Dict[str, Any]], message: Optional[str],
          history: Optional[List[Dict[str, Any]]] = None, top: int = TOP) -> List[Dict[str, Any]]:
    """Only the products the conversation names (no sample of the catalogue), best first. With a budget the
    customer is asking what to buy, so it works like `rank`."""
    if budget(message) is not None:
        return rank(products, message, history, top)
    asked, earlier = words(message), _earlier(history)
    scored = [(-score, position, product) for position, product in enumerate(products)
              if (score := _score(product, asked, earlier))]
    return [product for _, _, product in sorted(scored, key=lambda item: item[:2])[:top]]


def with_sheets_of_the_turn(products: List[Dict[str, Any]], message: Optional[str],
                            history: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """The ranked products, keeping the sheet only of those the conversation names: the sample of a
    catalogue the customer did not name goes without sheets (they cost tokens and answer nothing)."""
    asked, earlier = words(message), _earlier(history)
    result = []
    for product in products:
        if product.get("details") and not _score(product, asked, earlier):
            product = {k: v for k, v in product.items() if k != "details"}
        result.append(product)
    return result
