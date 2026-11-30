"""my_location: where the user is, and how long it takes to get somewhere.

Positions come from src/user_location.py: the device the message was sent
from, then the user's other devices, then their saved home address. Every
answer names its source and age ("phone, 3 min ago") so the reply can say it.

The drive time is a road route without live traffic: OpenStreetMap's
geocoder (Nominatim) finds the place, OSRM routes it. Both are public
services that get the start and end coordinates; an admin can point them at
their own servers with the settings `location_geocode_url` and
`location_routing_url`. The answer also has a Google Maps directions link
the agent can open on the user's phone (manage_devices control open_url).
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

from src import user_location

logger = logging.getLogger(__name__)

GEOCODE_URL = "https://nominatim.openstreetmap.org"
ROUTING_URL = "https://router.project-osrm.org"
UA = "Odysseus/1.0 (self-hosted assistant)"
TIMEOUT = 12


def _setting(name: str, default: str) -> str:
    try:
        from src.settings import get_setting
        v = get_setting(name, default)
        return str(v or default).rstrip("/")
    except Exception:
        return default


def _args(content: str) -> Dict[str, Any]:
    raw = (content or "").strip()
    if raw.startswith("{"):
        try:
            v = json.loads(raw)
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            pass
    if not raw or raw.lower() in ("where", "here", "location"):
        return {"action": "where"}
    return {"action": "eta", "to": raw}


async def _get_json(url: str, params: Dict[str, Any]) -> Any:
    import httpx
    async with httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": UA}) as c:
        r = await c.get(url, params=params)
        r.raise_for_status()
        return r.json()


async def geocode(query: str, near: Optional[Tuple[float, float]] = None) -> Optional[Dict[str, Any]]:
    params: Dict[str, Any] = {"q": query, "format": "jsonv2", "limit": 1}
    if near:
        lat, lon = near
        # Prefer places near the user (not bounded: a far city still matches).
        params["viewbox"] = f"{lon - 0.6},{lat + 0.6},{lon + 0.6},{lat - 0.6}"
    hits = await _get_json(_setting("location_geocode_url", GEOCODE_URL) + "/search", params)
    if not hits:
        return None
    h = hits[0]
    return {"lat": float(h["lat"]), "lon": float(h["lon"]), "name": h.get("display_name") or query}


async def route(a: Tuple[float, float], b: Tuple[float, float]) -> Optional[Dict[str, float]]:
    base = _setting("location_routing_url", ROUTING_URL)
    url = f"{base}/route/v1/driving/{a[1]},{a[0]};{b[1]},{b[0]}"
    data = await _get_json(url, {"overview": "false"})
    routes = (data or {}).get("routes") or []
    if not routes:
        return None
    return {"seconds": float(routes[0]["duration"]), "meters": float(routes[0]["distance"])}


def _dur(seconds: float) -> str:
    m = max(1, round(seconds / 60))
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if m else f"{h} h"


def _dist(meters: float) -> str:
    miles = meters / 1609.344
    return f"{miles:.1f} mi ({meters / 1000:.1f} km)"


def maps_link(origin: str, destination: str) -> str:
    return ("https://www.google.com/maps/dir/?api=1&origin=" + quote(origin, safe="")
            + "&destination=" + quote(destination, safe=""))


async def _start(owner: Optional[str], session_id: Optional[str], frm: str) -> Tuple[Optional[Dict], str]:
    """The start point: 'here' (default), 'home', or an address."""
    frm = (frm or "here").strip()
    if frm.lower() in ("here", "me", "current", "current location", "my location", ""):
        loc = user_location.resolve(owner, session_id=session_id)
        if not loc:
            return None, ("No location for the user: no device shares its location and no home "
                          "address is saved. They can turn on 'Share this device's location' or "
                          "save a home address in Settings > Devices > Location.")
    elif frm.lower() in ("home", "my home", "my house"):
        h = user_location.home(owner)
        if not h.get("address"):
            return None, "No home address is saved. The user can add it in Settings > Devices > Location."
        loc = {"kind": "home", "address": h["address"], "lat": h.get("lat"), "lon": h.get("lon"),
               "source": "saved home address", "fresh": True}
    else:
        loc = {"kind": "address", "address": frm, "lat": None, "lon": None, "source": "the address given"}
    if loc.get("lat") is None:
        hit = await geocode(loc["address"])
        if not hit:
            return None, f"Could not find {loc['address']!r} on the map."
        loc["lat"], loc["lon"] = hit["lat"], hit["lon"]
        if loc["kind"] == "home":
            try:
                user_location.set_home(owner, loc["address"], hit["lat"], hit["lon"])
            except Exception:
                pass
    return loc, ""


def _where_text(loc: Dict[str, Any]) -> str:
    if loc.get("kind") == "home":
        return f"Home: {loc['address']} (source: saved home address; no device is sharing a recent position)."
    acc = f", within about {loc['accuracy']} m" if loc.get("accuracy") else ""
    stale = "" if loc.get("fresh") else " This is old: no device has sent a position recently."
    return (f"At {loc['lat']:.5f}, {loc['lon']:.5f}{acc} (source: {loc['source']}).{stale} "
            f"Map: https://www.google.com/maps/search/?api=1&query={loc['lat']},{loc['lon']}")


class MyLocationTool:
    async def execute(self, content: str, ctx: dict) -> Dict:
        owner = (ctx or {}).get("owner")
        session_id = (ctx or {}).get("session_id")
        try:
            from src.private_chats import is_private
            if session_id and is_private(session_id):
                return {"error": "This is a private chat: the user's location is never used here.", "exit_code": 1}
        except Exception:
            pass
        args = _args(content)
        action = str(args.get("action") or ("eta" if args.get("to") else "where")).lower()
        try:
            if action == "where":
                loc = user_location.resolve(owner, session_id=session_id)
                if not loc:
                    return {"output": ("No location for the user: no device shares its location and no home "
                                       "address is saved. They can turn on 'Share this device's location' or "
                                       "save a home address in Settings > Devices > Location."), "exit_code": 0}
                return {"output": _where_text(loc), "location": loc, "exit_code": 0}
            if action != "eta":
                return {"error": "action must be 'where' or 'eta'", "exit_code": 1}
            to = str(args.get("to") or "").strip()
            if not to:
                return {"error": "eta needs 'to': the place to go", "exit_code": 1}
            start, why = await _start(owner, session_id, str(args.get("from") or "here"))
            if not start:
                return {"output": why, "exit_code": 0}
            a = (float(start["lat"]), float(start["lon"]))
            dest = await geocode(to, near=a)
            if not dest:
                return {"output": f"Could not find {to!r} on the map. Ask the user for a fuller address.", "exit_code": 0}
            r = await route(a, (dest["lat"], dest["lon"]))
            link = maps_link(f"{a[0]},{a[1]}", f"{dest['lat']},{dest['lon']}")
            if not r:
                return {"output": f"No road route found to {dest['name']}. Directions: {link}", "exit_code": 0}
            out = (f"About {_dur(r['seconds'])} by car, {_dist(r['meters'])}, to {dest['name']}. "
                   f"Typical road time without live traffic. "
                   f"Start: {start.get('address') or f'{a[0]:.5f}, {a[1]:.5f}'} (source: {start['source']}). "
                   f"Directions (Google Maps, with live traffic): {link}")
            if start.get("kind") == "stale":
                out += " The start position is old: say so."
            return {"output": out, "exit_code": 0,
                    "eta": {"seconds": round(r["seconds"]), "meters": round(r["meters"]), "to": dest["name"],
                            "source": start["source"], "maps_url": link}}
        except Exception as e:
            logger.warning("my_location failed: %s", e, exc_info=True)
            return {"error": f"my_location: {type(e).__name__}: {e}"[:300], "exit_code": 1}
