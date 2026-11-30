"""Where the user is, for "how long from here to X": opt-in, per device.

A browser (the full app or /fast) whose "Share this device's location" switch
is on sends its position now and then (static/js/deviceLocation.js,
POST /api/location). Only the newest position of each of the user's devices
is kept, never a history, and only for that user: nothing here is ever read
for anyone else. The switch is off by default and turning it off deletes the
device's position.

`resolve()` answers "where is the user", in this order:

  1. the device the chat message came from, if its position is fresh;
  2. the user's other devices, freshest first;
  3. the user's saved home address;
  4. failing all of those, the newest position there is, however old.

Each answer says where it came from and how old it is ("phone, 3 min ago"),
and the agent's my_location tool repeats that to the user. A private chat
(src/private_chats.py) never uses any of it.

Other sources (a mod that knows where the phone is, say) can add their
positions with `update(..., source="mod:<id>")`: they are one more device of
the user's, so there is one store and one answer, not two.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

from src.constants import DATA_DIR

STORE_FILE = os.path.join(DATA_DIR, "user_location.json")
# A position older than this is not "here" any more: the next source is tried.
FRESH_SECONDS = 2 * 3600
# Which device each chat's latest message came from (chat id -> owner, device).
# In memory only: a restart forgets it and "here" falls back to the freshest device.
_REQUEST_DEVICE: Dict[str, Dict[str, str]] = {}
_MAX_REQUEST_DEVICES = 2000
_LOCK = threading.Lock()
_ID_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_:.")


def _key(owner: Optional[str]) -> str:
    return owner or ""


def _clean_id(device_id: Any) -> str:
    d = str(device_id or "").strip()[:64]
    return d if d and all(c in _ID_OK for c in d) else ""


def _load() -> Dict[str, Any]:
    try:
        with open(STORE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, PermissionError):
        return {}


def _save(data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STORE_FILE), prefix=".user_location.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, STORE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _user(data: Dict[str, Any], owner: Optional[str]) -> Dict[str, Any]:
    u = data.setdefault(_key(owner), {})
    u.setdefault("devices", {})
    return u


# ── Positions ─────────────────────────────────────────────────────────────

def update(owner: Optional[str], device_id: str, lat: Any, lon: Any, accuracy: Any = None,
           ts: Any = None, label: str = "", source: str = "browser",
           now: Optional[float] = None) -> Dict[str, Any]:
    """Keep this as the device's one position (the previous one is replaced).
    Raises ValueError on a bad id or coordinates."""
    did = _clean_id(device_id)
    if not did:
        raise ValueError("device_id is required (letters, digits, - _ : .)")
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError):
        raise ValueError("lat and lon must be numbers")
    if not (math.isfinite(lat_f) and math.isfinite(lon_f) and -90 <= lat_f <= 90 and -180 <= lon_f <= 180):
        raise ValueError("lat/lon out of range")
    now = time.time() if now is None else now
    try:
        acc = float(accuracy) if accuracy is not None else None
        if acc is not None and (not math.isfinite(acc) or acc < 0):
            acc = None
    except (TypeError, ValueError):
        acc = None
    try:
        at = float(ts) if ts is not None else now
        if at > 1e12:           # milliseconds (the browser's Date.now())
            at /= 1000.0
    except (TypeError, ValueError):
        at = now
    at = min(at, now)           # never "in the future"
    entry = {"lat": round(lat_f, 6), "lon": round(lon_f, 6), "accuracy": round(acc) if acc is not None else None,
             "ts": at, "label": (str(label or "").strip()[:40] or "device"), "source": str(source or "browser")[:40]}
    with _LOCK:
        data = _load()
        _user(data, owner)["devices"][did] = entry
        _save(data)
    return {"device_id": did, **entry}


def forget(owner: Optional[str], device_id: str) -> bool:
    """Delete a device's position (its switch was turned off)."""
    did = _clean_id(device_id)
    with _LOCK:
        data = _load()
        devs = _user(data, owner)["devices"]
        if did not in devs:
            return False
        devs.pop(did, None)
        _save(data)
    return True


def devices(owner: Optional[str]) -> Dict[str, Dict[str, Any]]:
    return dict((_load().get(_key(owner)) or {}).get("devices") or {})


# ── Home ──────────────────────────────────────────────────────────────────

def set_home(owner: Optional[str], address: str, lat: Any = None, lon: Any = None) -> Dict[str, Any]:
    """The user's home address ('' clears it). lat/lon when already known
    (geocoded once, on first use, otherwise)."""
    address = str(address or "").strip()[:300]
    with _LOCK:
        data = _load()
        u = _user(data, owner)
        if not address:
            u.pop("home", None)
        else:
            home: Dict[str, Any] = {"address": address}
            try:
                if lat is not None and lon is not None:
                    home["lat"], home["lon"] = float(lat), float(lon)
            except (TypeError, ValueError):
                pass
            u["home"] = home
        _save(data)
        return dict(u.get("home") or {})


def home(owner: Optional[str]) -> Dict[str, Any]:
    return dict((_load().get(_key(owner)) or {}).get("home") or {})


# ── Which device a chat message came from ─────────────────────────────────

def note_request_device(session_id: Optional[str], owner: Optional[str], device_id: Any) -> None:
    """Remember the device the chat's latest message was sent from."""
    did = _clean_id(device_id)
    if not session_id or not did:
        return
    with _LOCK:
        if len(_REQUEST_DEVICE) >= _MAX_REQUEST_DEVICES:
            for k in list(_REQUEST_DEVICE)[: _MAX_REQUEST_DEVICES // 2]:
                _REQUEST_DEVICE.pop(k, None)
        _REQUEST_DEVICE[str(session_id)] = {"owner": _key(owner), "device": did}


def request_device(session_id: Optional[str], owner: Optional[str]) -> str:
    hit = _REQUEST_DEVICE.get(str(session_id or ""))
    return hit["device"] if hit and hit["owner"] == _key(owner) else ""


# ── The answer ────────────────────────────────────────────────────────────

def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        h = s // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = s // 86400
    return f"{d} day{'s' if d != 1 else ''} ago"


def _as_answer(did: str, e: Dict[str, Any], now: float, kind: str) -> Dict[str, Any]:
    age = max(0.0, now - float(e.get("ts") or 0))
    label = e.get("label") or "device"
    return {"kind": kind, "device_id": did, "label": label, "lat": e["lat"], "lon": e["lon"],
            "accuracy": e.get("accuracy"), "age_seconds": int(age),
            "source": f"{label}, {ago(age)}", "fresh": age <= FRESH_SECONDS}


def resolve(owner: Optional[str], session_id: Optional[str] = None, device_id: str = "",
            now: Optional[float] = None, fresh_seconds: float = FRESH_SECONDS) -> Optional[Dict[str, Any]]:
    """Where the user is, best source first (see the module doc), or None
    when there is nothing at all. Never for a private chat."""
    if session_id:
        try:
            from src.private_chats import is_private
            if is_private(session_id):
                return None
        except Exception:
            pass
    now = time.time() if now is None else now
    u = _load().get(_key(owner)) or {}
    devs: Dict[str, Dict[str, Any]] = u.get("devices") or {}
    here = _clean_id(device_id) or request_device(session_id, owner)

    def age(e):
        return now - float(e.get("ts") or 0)

    if here and here in devs and age(devs[here]) <= fresh_seconds:
        return _as_answer(here, devs[here], now, "this_device")
    others: List = sorted(((d, e) for d, e in devs.items() if d != here), key=lambda de: age(de[1]))
    if others and age(others[0][1]) <= fresh_seconds:
        d, e = others[0]
        return _as_answer(d, e, now, "other_device")
    h = u.get("home") or {}
    if h.get("address"):
        return {"kind": "home", "address": h["address"], "lat": h.get("lat"), "lon": h.get("lon"),
                "source": "saved home address", "fresh": True}
    if devs:
        d, e = min(devs.items(), key=lambda de: age(de[1]))
        return _as_answer(d, e, now, "stale")
    return None
