"""The user's devices' locations, opt-in per device (src/user_location.py).

POST   /api/location                 this device's position {device_id, lat, lon, accuracy, ts, label}
DELETE /api/location/{device_id}     forget it (the device's switch was turned off)
GET    /api/location                 the caller's own devices and home address
PUT    /api/location/home            {address}: the home address ('' clears it)

Every call is scoped to the signed-in user. GET and PUT are browser sessions
only (require_user). POST and DELETE also take an API token with the
"location" scope, for a device that is not a browser (the car's logging app
reports where the car is): the position is the token owner's, a token can
only forget positions that a token wrote, and no token ever reads one.
"""
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request

from src.auth_helpers import require_user

TOKEN_SOURCE = "api token"


def _is_token(request: Request) -> bool:
    return bool(getattr(request.state, "api_token", False))


def _writer(request: Request) -> str:
    """Who a POST/DELETE writes for: the signed-in user, or the owner of an
    API token that has the "location" scope."""
    if not _is_token(request):
        return require_user(request)
    if "location" not in (getattr(request.state, "api_token_scopes", None) or []):
        raise HTTPException(403, "API token missing required scope: location")
    owner = getattr(request.state, "api_token_owner", None)
    if not owner:
        raise HTTPException(403, "API token has no owner")
    return owner


def setup_location_routes() -> APIRouter:
    router = APIRouter(tags=["location"])

    async def _body(request: Request) -> Dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "JSON object expected")
        return body

    @router.post("/api/location")
    async def post_location(request: Request) -> Dict[str, Any]:
        from src import user_location
        owner = _writer(request)
        b = await _body(request)
        if _is_token(request):
            prev = user_location.devices(owner).get(str(b.get("device_id") or "")) or {}
            if prev and prev.get("source") != TOKEN_SOURCE:
                raise HTTPException(403, "That device id belongs to a browser; use another one")
        try:
            saved = user_location.update(owner, b.get("device_id"), b.get("lat"), b.get("lon"),
                                         accuracy=b.get("accuracy"), ts=b.get("ts"), label=b.get("label") or "",
                                         source=TOKEN_SOURCE if _is_token(request) else "browser")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "device_id": saved["device_id"]}

    @router.delete("/api/location/{device_id}")
    async def delete_location(device_id: str, request: Request) -> Dict[str, Any]:
        from src import user_location
        owner = _writer(request)
        if _is_token(request):
            mine = user_location.devices(owner).get(device_id) or {}
            if mine.get("source") != TOKEN_SOURCE:
                return {"ok": True, "removed": False}
        return {"ok": True, "removed": user_location.forget(owner, device_id)}

    @router.get("/api/location")
    async def get_location(request: Request) -> Dict[str, Any]:
        import time
        from src import user_location
        owner = require_user(request)
        now = time.time()
        devs = [{"device_id": d, "label": e.get("label"), "age": user_location.ago(now - float(e.get("ts") or 0)),
                 "accuracy": e.get("accuracy"), "source": e.get("source")}
                for d, e in sorted(user_location.devices(owner).items(), key=lambda de: -float(de[1].get("ts") or 0))]
        return {"devices": devs, "home": {"address": user_location.home(owner).get("address", "")}}

    @router.put("/api/location/home")
    async def put_home(request: Request) -> Dict[str, Any]:
        from src import user_location
        owner = require_user(request)
        b = await _body(request)
        return {"home": {"address": user_location.set_home(owner, str(b.get("address") or "")).get("address", "")}}

    return router
