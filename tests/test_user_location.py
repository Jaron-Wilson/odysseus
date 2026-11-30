"""Opt-in per-device location (src/user_location.py) and the my_location tool.

Asked for: a per-device switch, off by default; while on, the page sends its
position now and then; only the newest position per user and device is
kept; "from here" is the device the message came from, then the user's other
devices, then the saved home address; the answer says which and how old
("phone, 3 min ago"); never another user's; never in a private chat.
"""
import asyncio
import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_800_000_000.0


@pytest.fixture
def loc(tmp_path, monkeypatch):
    from src import user_location as L
    monkeypatch.setattr(L, "STORE_FILE", str(tmp_path / "user_location.json"))
    monkeypatch.setattr(L, "_REQUEST_DEVICE", {})
    import src.private_chats as pc
    monkeypatch.setattr(pc, "is_private", lambda sid, *a, **k: sid == "private-chat")
    return L


# ── Store ──────────────────────────────────────────────────────────────────

def test_only_the_newest_position_per_device_is_kept(loc):
    loc.update("ann", "web-phone", 37.1, -79.1, accuracy=12, ts=NOW - 600, label="phone", now=NOW)
    loc.update("ann", "web-phone", 37.2, -79.2, accuracy=9, ts=(NOW - 60) * 1000, label="phone", now=NOW)
    raw = json.loads(Path(loc.STORE_FILE).read_text())
    assert list(raw) == ["ann"]
    devs = raw["ann"]["devices"]
    assert list(devs) == ["web-phone"]                       # one entry, no history
    assert devs["web-phone"]["lat"] == 37.2 and devs["web-phone"]["ts"] == NOW - 60   # ms timestamps read as such
    assert "37.1" not in Path(loc.STORE_FILE).read_text()
    assert oct(Path(loc.STORE_FILE).stat().st_mode & 0o777) == "0o600"


def test_bad_input_is_refused(loc):
    for args in [("", 1, 1), ("../x", 1, 1), ("d", 91, 0), ("d", 0, 181), ("d", "nan", 0), ("d", None, 0)]:
        with pytest.raises(ValueError):
            loc.update("ann", *args)
    # A timestamp from the future is "now".
    e = loc.update("ann", "d", 1, 1, ts=NOW + 9999, now=NOW)
    assert e["ts"] == NOW


def test_forget_deletes_the_position(loc):
    loc.update("ann", "web-phone", 1, 1, now=NOW)
    assert loc.forget("ann", "web-phone") is True
    assert loc.devices("ann") == {}
    assert loc.forget("ann", "web-phone") is False


# ── Fallback order ─────────────────────────────────────────────────────────

def test_from_here_is_the_device_the_message_came_from(loc):
    loc.update("ann", "web-laptop", 40.0, -75.0, ts=NOW - 30, label="computer", now=NOW)
    loc.update("ann", "web-phone", 37.0, -79.0, ts=NOW - 180, label="phone", now=NOW)
    loc.note_request_device("chat1", "ann", "web-phone")
    r = loc.resolve("ann", session_id="chat1", now=NOW)
    assert r["kind"] == "this_device" and r["device_id"] == "web-phone"
    assert r["source"] == "phone, 3 min ago"


def test_then_the_freshest_other_device(loc):
    loc.update("ann", "web-phone", 37.0, -79.0, ts=NOW - 5 * 3600, label="phone", now=NOW)      # stale
    loc.update("ann", "web-laptop", 40.0, -75.0, ts=NOW - 600, label="computer", now=NOW)
    loc.update("ann", "web-tab", 41.0, -75.0, ts=NOW - 1800, label="tablet", now=NOW)
    r = loc.resolve("ann", device_id="web-phone", now=NOW)
    assert r["kind"] == "other_device" and r["source"] == "computer, 10 min ago"
    # A message from a device that never shared: also the freshest one.
    assert loc.resolve("ann", device_id="web-new", now=NOW)["device_id"] == "web-laptop"


def test_then_home_then_the_newest_however_old(loc):
    loc.update("ann", "web-phone", 37.0, -79.0, ts=NOW - 3 * 86400, label="phone", now=NOW)
    loc.set_home("ann", "1 Main St, Lynchburg, VA")
    r = loc.resolve("ann", device_id="web-phone", now=NOW)
    assert r["kind"] == "home" and r["source"] == "saved home address" and r["address"].startswith("1 Main St")
    loc.set_home("ann", "")
    r = loc.resolve("ann", device_id="web-phone", now=NOW)
    assert r["kind"] == "stale" and r["fresh"] is False and r["source"] == "phone, 3 days ago"


def test_nothing_and_other_users(loc):
    assert loc.resolve("ann", now=NOW) is None
    loc.update("bob", "web-bob", 10, 10, ts=NOW, label="phone", now=NOW)
    loc.set_home("bob", "Bob's house")
    assert loc.resolve("ann", now=NOW) is None                 # never another user's
    # A chat's device is remembered per owner: bob cannot point ann's chat at his device.
    loc.note_request_device("chat1", "bob", "web-bob")
    assert loc.request_device("chat1", "ann") == ""


def test_private_chats_never_use_it(loc):
    loc.update("ann", "web-phone", 37.0, -79.0, ts=NOW, label="phone", now=NOW)
    assert loc.resolve("ann", session_id="private-chat", now=NOW) is None
    assert loc.resolve("ann", session_id="normal", now=NOW) is not None


def test_ago_wording(loc):
    assert [loc.ago(s) for s in (5, 59, 60, 3 * 60, 3600, 7200, 86400, 3 * 86400)] == [
        "just now", "just now", "1 min ago", "3 min ago", "1 hour ago", "2 hours ago", "1 day ago", "3 days ago"]


# ── The agent tool ─────────────────────────────────────────────────────────

def _run(content, owner="ann", session_id="chat1"):
    from src.agent_tools.location_tool import MyLocationTool
    return asyncio.run(MyLocationTool().execute(content, {"owner": owner, "session_id": session_id}))


def test_tool_eta_states_source_and_age(loc, monkeypatch):
    from src.agent_tools import location_tool as T
    import time as _t
    monkeypatch.setattr(_t, "time", lambda: NOW)
    loc.update("ann", "web-phone", 37.35, -79.17, ts=NOW - 180, label="phone", now=NOW)
    loc.note_request_device("chat1", "ann", "web-phone")
    calls = {}

    async def geocode(q, near=None):
        calls["geocode"] = (q, near)
        return {"lat": 37.35, "lon": -79.18, "name": "Speakman lot"}

    async def route(a, b):
        calls["route"] = (a, b)
        return {"seconds": 14 * 60, "meters": 6000}

    monkeypatch.setattr(T, "geocode", geocode)
    monkeypatch.setattr(T, "route", route)
    r = _run('{"action": "eta", "to": "Speakman parking lot"}')
    assert r["exit_code"] == 0
    assert "About 14 min by car" in r["output"] and "source: phone, 3 min ago" in r["output"]
    assert "google.com/maps/dir/" in r["output"]
    assert calls["geocode"] == ("Speakman parking lot", (37.35, -79.17))      # searched near the user
    assert r["eta"]["source"] == "phone, 3 min ago"


def test_tool_eta_from_home_geocodes_and_keeps_it(loc, monkeypatch):
    from src.agent_tools import location_tool as T
    loc.set_home("ann", "1 Main St")
    seen = []

    async def geocode(q, near=None):
        seen.append(q)
        return {"lat": 1.0, "lon": 2.0, "name": q}

    async def route(a, b):
        return {"seconds": 3600 + 300, "meters": 100000}

    monkeypatch.setattr(T, "geocode", geocode)
    monkeypatch.setattr(T, "route", route)
    r = _run('{"action": "eta", "to": "the beach", "from": "home"}')
    assert "About 1 h 5 min" in r["output"] and "source: saved home address" in r["output"]
    assert seen == ["1 Main St", "the beach"]
    assert loc.home("ann") == {"address": "1 Main St", "lat": 1.0, "lon": 2.0}      # geocoded once


def test_tool_without_a_location_says_how_to_set_one(loc):
    r = _run('{"action": "where"}')
    assert r["exit_code"] == 0 and "Settings > Devices > Location" in r["output"]
    r = _run('{"action": "eta", "to": "x", "from": "home"}')
    assert "No home address is saved" in r["output"]


def test_tool_refuses_in_a_private_chat(loc):
    loc.update("ann", "web-phone", 1, 1, ts=NOW, now=NOW)
    r = _run('{"action": "where"}', session_id="private-chat")
    assert r["exit_code"] == 1 and "private chat" in r["error"]


def test_tool_is_registered_everywhere():
    import src.agent_tools as AT
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS as TOOL_DESCRIPTIONS, ToolIndex
    from src.agent_loop import TOOL_SECTIONS
    assert "my_location" in AT.TOOL_HANDLERS and "my_location" in AT.TOOL_TAGS
    assert any(s["function"]["name"] == "my_location" for s in FUNCTION_TOOL_SCHEMAS)
    assert "my_location" in TOOL_DESCRIPTIONS and "my_location" in TOOL_SECTIONS
    assert any("my_location" in tools and "eta" in kws for kws, tools in ToolIndex._KEYWORD_HINTS.items())
    ex = (ROOT / "src" / "tool_execution.py").read_text(encoding="utf-8")
    assert '{"owner": owner, "session_id": session_id}' in ex
    routes = (ROOT / "routes" / "chat_routes.py").read_text(encoding="utf-8")
    assert '"my_location",        # where the user\'s devices are' in routes        # incognito: off
    assert 'user_location.note_request_device(session, _user, form_data.get("device_id"))' in routes


# ── Routes ─────────────────────────────────────────────────────────────────

def test_routes_are_scoped_to_the_signed_in_user(loc, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routes.location_routes as R
    who = {"u": "ann"}
    monkeypatch.setattr(R, "require_user", lambda request: who["u"])
    app = FastAPI()
    app.include_router(R.setup_location_routes())
    c = TestClient(app)
    assert c.post("/api/location", json={"device_id": "web-a", "lat": 37, "lon": -79, "label": "phone"}).status_code == 200
    assert c.post("/api/location", json={"device_id": "web-a", "lat": 99, "lon": 0}).status_code == 400
    assert c.put("/api/location/home", json={"address": "1 Main St"}).json() == {"home": {"address": "1 Main St"}}
    got = c.get("/api/location").json()
    assert [d["device_id"] for d in got["devices"]] == ["web-a"] and got["home"]["address"] == "1 Main St"
    assert "lat" not in json.dumps(got)                                     # the page never gets coordinates back
    who["u"] = "bob"
    assert c.get("/api/location").json() == {"devices": [], "home": {"address": ""}}
    assert c.delete("/api/location/web-a").json()["removed"] is False      # bob cannot delete ann's
    who["u"] = "ann"
    assert c.delete("/api/location/web-a").json()["removed"] is True


def test_route_is_registered_and_geolocation_allowed_for_the_app_only():
    app_src = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "app.include_router(setup_location_routes())" in app_src
    mw = (ROOT / "core" / "middleware.py").read_text(encoding="utf-8")
    assert "geolocation=(self)" in mw


# ── The page side ──────────────────────────────────────────────────────────

@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_device_location_js_throttle_and_labels():
    script = textwrap.dedent(
        """
        const m = await import(process.argv[1]);
        const t0 = 1_000_000;
        const p = { lat: 37.0, lon: -79.0, t: t0 };
        console.log(JSON.stringify({
          first: m.due(null, p, t0),
          soon: m.due(p, { lat: 37.0001, lon: -79.0 }, t0 + 60_000),
          moved: m.due(p, { lat: 37.01, lon: -79.0 }, t0 + 60_000),
          later: m.due(p, { lat: 37.0, lon: -79.0 }, t0 + 3 * 60_000),
          phone: m.deviceLabel('Mozilla/5.0 (Linux; Android 15; SM-S938U) Mobile Safari'),
          tablet: m.deviceLabel('Mozilla/5.0 (Linux; Android 15; SM-X230) Safari'),
          pc: m.deviceLabel('Mozilla/5.0 (Windows NT 10.0; Win64; x64)'),
        }));
        """
    )
    r = subprocess.run(["node", "--input-type=module", "-e", script, (ROOT / "static" / "js" / "deviceLocation.js").as_uri()],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out == {"first": True, "soon": False, "moved": True, "later": True,
                   "phone": "phone", "tablet": "tablet", "pc": "computer"}


def test_pages_send_the_device_and_default_off():
    js = (ROOT / "static" / "js" / "deviceLocation.js").read_text(encoding="utf-8")
    assert "getItem(ON_KEY) === '1'" in js                    # off unless turned on
    assert "watchPosition" in js and "visibilitychange" in js
    assert "method: 'DELETE'" in js
    fast = (ROOT / "static" / "js" / "fast" / "app.js").read_text(encoding="utf-8")
    assert "...Loc.fields()," in fast and "$('loc-btn')" in fast
    chat = (ROOT / "static" / "js" / "chat.js").read_text(encoding="utf-8")
    assert "fd.append('device_id', deviceLocation.deviceId())" in chat
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="set-loc-toggle"' in html and "/static/js/deviceLocation.js" in html


# ── A non-browser device (the car's logging app) with an API token ─────────

def _token_client(loc, monkeypatch, scopes, owner="ann"):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    import routes.location_routes as R
    real = R.require_user                       # refuses any API token outright
    monkeypatch.setattr(R, "require_user",
                        lambda request: real(request) if getattr(request.state, "api_token", False) else "ann")
    app = FastAPI()

    @app.middleware("http")
    async def as_token(request: Request, call_next):
        if request.headers.get("x-test-token"):
            request.state.api_token = True
            request.state.api_token_owner = owner
            request.state.api_token_scopes = scopes
            request.state.current_user = "api"
        return await call_next(request)

    app.include_router(R.setup_location_routes())
    return TestClient(app)


def test_a_location_token_writes_its_owners_position_and_never_reads(loc, monkeypatch):
    c = _token_client(loc, monkeypatch, ["location"])
    tok = {"x-test-token": "1"}
    r = c.post("/api/location", headers=tok, json={"device_id": "car", "lat": 37.2, "lon": -79.2,
                                                    "accuracy": 5, "label": "car"})
    assert r.status_code == 200 and r.json()["device_id"] == "car"
    car = loc.devices("ann")["car"]
    assert car["label"] == "car" and car["source"] == "api token" and car["lat"] == 37.2
    assert loc.devices("api") == {}                                          # the owner's, not the "api" pseudo-user's
    assert c.get("/api/location", headers=tok).status_code == 403           # a token never reads
    assert c.put("/api/location/home", headers=tok, json={"address": "x"}).status_code == 403
    # It cannot overwrite or forget a browser's position, only its own.
    c.post("/api/location", json={"device_id": "web-a", "lat": 37, "lon": -79, "label": "phone"})
    assert c.post("/api/location", headers=tok, json={"device_id": "web-a", "lat": 1, "lon": 1}).status_code == 403
    assert c.delete("/api/location/web-a", headers=tok).json()["removed"] is False
    assert loc.devices("ann")["web-a"]["lat"] == 37
    assert c.delete("/api/location/car", headers=tok).json()["removed"] is True
    assert "car" not in loc.devices("ann")


def test_a_token_without_the_location_scope_is_refused(loc, monkeypatch):
    c = _token_client(loc, monkeypatch, ["chat"])
    r = c.post("/api/location", headers={"x-test-token": "1"}, json={"device_id": "car", "lat": 1, "lon": 1})
    assert r.status_code == 403 and loc.devices("ann") == {}
    c = _token_client(loc, monkeypatch, ["location"], owner=None)
    assert c.post("/api/location", headers={"x-test-token": "1"},
                  json={"device_id": "car", "lat": 1, "lon": 1}).status_code == 403


def test_the_car_answers_where_am_i_when_it_is_the_freshest(loc):
    loc.update("ann", "web-phone", 37.1, -79.1, ts=NOW - 3000, label="phone", now=NOW)
    loc.update("ann", "car", 37.3, -79.3, ts=NOW - 60, label="car", source="api token", now=NOW)
    got = loc.resolve("ann", None, now=NOW)
    assert got["lat"] == 37.3 and "car" in json.dumps(got)


def test_location_scope_is_mintable_and_fenced_to_the_location_routes():
    from routes.api_token_routes import _normalize_scopes
    assert _normalize_scopes("location") == ["location"]
    app_src = (ROOT / "app.py").read_text(encoding="utf-8")
    assert 'set(matched_scopes) == {"location"} and not (' in app_src
    assert 'path == "/api/location" or path.startswith("/api/location/"))' in app_src
