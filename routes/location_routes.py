"""The user's devices' locations, opt-in per device (src/user_location.py).

POST   /api/location                 this device's position {device_id, lat, lon, accuracy, ts, label}
DELETE /api/location/{device_id}     forget it (the device's switch was turned off)
GET    /api/location                 the caller's own devices and home address
PUT    /api/location/home            {address}: the home address ('' clears it)

Browser sessions only (require_user): an API token never reads or writes a
location, and every call is scoped to the signed-in user.
"""
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request

from src.auth_helpers import require_user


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
        owner = require_user(request)
        b = await _body(request)
        try:
            saved = user_location.update(owner, b.get("device_id"), b.get("lat"), b.get("lon"),
                                         accuracy=b.get("accuracy"), ts=b.get("ts"), label=b.get("label") or "")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "device_id": saved["device_id"]}

    @router.delete("/api/location/{device_id}")
    async def delete_location(device_id: str, request: Request) -> Dict[str, Any]:
        from src import user_location
        owner = require_user(request)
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
