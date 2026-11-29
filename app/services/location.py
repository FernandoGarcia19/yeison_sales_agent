"""
A location the customer shares on WhatsApp (Y-72).

In Bolivia many customers send the pin instead of writing the address. The location is kept in the
cart (`cart_contents.delivery_location`) and, when the checkout asks for the delivery address, it is
filled with what WhatsApp sent (the place's name or address, if any) and the Google Maps link, so the
supervisor and the person who delivers can open it.

Evolution sends `locationMessage` / `liveLocationMessage` with degreesLatitude / degreesLongitude
(and sometimes name and address); Twilio sends Latitude, Longitude, Address and Label.
"""

from typing import Any, Dict, Optional

CART_KEY = "delivery_location"


def maps_url(latitude: float, longitude: float) -> str:
    return f"https://www.google.com/maps?q={latitude:.6f},{longitude:.6f}"


def from_coordinates(latitude: Any, longitude: Any, name: Any = None, address: Any = None) -> Optional[Dict[str, Any]]:
    """The location as the agent keeps it; None when the coordinates are missing or not on Earth."""
    try:
        lat, lng = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0):
        return None
    clean = lambda value: " ".join(str(value).split())[:200] if value else None  # noqa: E731
    return {"latitude": round(lat, 6), "longitude": round(lng, 6), "name": clean(name), "address": clean(address),
            "maps_url": maps_url(lat, lng)}


def from_evolution(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The location of an Evolution `message`, if it is one."""
    for kind in ("locationMessage", "liveLocationMessage"):
        data = message.get(kind)
        if isinstance(data, dict):
            return from_coordinates(data.get("degreesLatitude"), data.get("degreesLongitude"),
                                    data.get("name"), data.get("address"))
    return None


def place(location: Dict[str, Any]) -> str:
    """What WhatsApp said about the place, or nothing."""
    parts = [p for p in (location.get("name"), location.get("address")) if p]
    if len(parts) == 2 and parts[0] in parts[1]:
        parts = parts[1:]
    return ", ".join(parts)


def message_text(location: Dict[str, Any]) -> str:
    """The customer's message for the models and the conversation history."""
    where = place(location)
    return f"📍 Te comparto mi ubicación{': ' + where if where else ''} ({location['maps_url']})"


def address_value(location: Dict[str, Any]) -> str:
    """The delivery address the checkout keeps: the place, if WhatsApp named it, and the map link."""
    where = place(location)
    return f"{where} — {location['maps_url']}" if where else f"Ubicación compartida: {location['maps_url']}"
