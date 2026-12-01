"""The "Ask Odysseus" browser extension's side panel (routes/ext_routes.py).

The panel calls /api/ext/* from a chrome-extension:// page with an API token
scoped "ext". These cover the token's scope and fence, CORS for the panel's
origin, the panel's chats (list, new, rename, pinned instructions, messages),
the event stream of a turn, and reading a Google Doc with the page as the
fallback. No model, Google or real chat database is reached: the web app's
/api/chat_stream is stood in for by a fake that streams a run's events.
"""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

import routes.ext_routes as X
from core.models import ChatMessage

EXT_ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"


# ── scope ────────────────────────────────────────────────────────────────

def test_ext_scope_is_mintable():
    from routes.api_token_routes import ALLOWED_SCOPES, _normalize_scopes
    assert "ext" in ALLOWED_SCOPES
    assert _normalize_scopes("ext") == ["ext"]
    assert _normalize_scopes("chat, ext") == ["chat", "ext"]


def test_an_ext_only_token_is_fenced_to_api_ext():
    from core.middleware import ext_token_fenced
    assert ext_token_fenced(["ext"], "/api/sessions") is True
    assert ext_token_fenced(["ext"], "/api/chat_stream") is True
    assert ext_token_fenced(["ext"], "/v1/chat/completions") is True
    assert ext_token_fenced(["ext"], "/api/extras") is True          # a prefix lookalike
    assert ext_token_fenced(["ext"], "/api/ext/ask") is False
    for voice in ("/api/ext/voices", "/api/ext/tts", "/api/ext/stt"):   # part C's voice routes
        assert ext_token_fenced(["ext"], voice) is False
    assert ext_token_fenced(["chat"], "/api/sessions") is False       # other tokens: their own rules
    assert ext_token_fenced(["ext", "chat"], "/api/sessions") is False


def test_the_fence_is_wired_in_the_auth_middleware_and_the_admin_hint():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    app_src = (root / "app.py").read_text(encoding="utf-8")
    assert "if ext_token_fenced(matched_scopes, path):" in app_src
    assert '"/api/ext/",' in app_src                                   # SSE: no 45 s request timeout
    assert "setup_ext_routes(upload_handler)" in app_src
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    i = html.index('id="adm-tokenScopes"')
    assert "ext (the Ask Odysseus browser extension" in html[i:i + 600]


# ── a test app: the ext routes, a fake chat_stream, token auth faked ─────

class Sess:
    def __init__(self, sid, name, owner, model="qwen", history=None, archived=False, parent=None):
        self.id, self.name, self.owner, self.model = sid, name, owner, model
        self.archived, self.parent_session_id = archived, parent
        self.history = history or []
        self.endpoint_url, self.headers = "http://llm", {}


class Mgr:
    def __init__(self):
        self.sessions = {}

    def get_sessions_for_user(self, user=None):
        return {k: s for k, s in self.sessions.items() if user is None or s.owner == user}

    def get_session(self, sid):
        return self.sessions.get(sid)

    def update_session_name(self, sid, name):
        self.sessions[sid].name = name


@pytest.fixture
def env(monkeypatch, tmp_path):
    from src import ai_interaction, chat_prefs, private_chats
    from src.mods import host_api
    mgr = Mgr()
    monkeypatch.setattr(ai_interaction, "get_session_manager", lambda: mgr)
    monkeypatch.setattr(chat_prefs, "PREFS_FILE", str(tmp_path / "chat_prefs.json"))
    monkeypatch.setattr(private_chats, "private_ids", lambda db=None: set(private_chats._flagged()))
    monkeypatch.setattr(private_chats, "_db_row", lambda sid: None)

    def recent(scope):
        rows = [(sid, s, getattr(s, "_last", None)) for sid, s in mgr.get_sessions_for_user(scope).items()
                if not s.archived]
        return sorted(rows, key=lambda r: r[2] or __import__("datetime").datetime.min, reverse=True)
    monkeypatch.setattr(host_api, "recent_chats", recent)

    import routes.model_routes as MR
    monkeypatch.setattr(MR, "resolve_default_chat", lambda u="", a=False: {"model": "qwen", "endpoint_id": "ep1"})
    monkeypatch.setattr(host_api, "available_models", lambda owner, admin: [
        {"model": "qwen", "name": "Qwen", "endpoint_id": "ep1", "url": "http://llm", "endpoint_name": "Local"},
        {"model": "gemma", "name": "Gemma", "endpoint_id": "ep1", "url": "http://llm", "endpoint_name": "Local"}])
    import routes.session_routes as SR
    made = []

    def create_direct_chat(sm, owner, model, endpoint_id, name=""):
        sid = f"new{len(made)}"
        sm.sessions[sid] = Sess(sid, name, owner, model)
        made.append(sid)
        return sid, sm.sessions[sid]
    monkeypatch.setattr(SR, "create_direct_chat", create_direct_chat)
    switched = []
    monkeypatch.setattr(SR, "switch_session_model",
                        lambda s, sid, model, url, ep, user: (switched.append((sid, model)), setattr(s, "model", model)))

    app = FastAPI()
    calls = []
    run_events = [
        {"type": "attachments", "data": []},
        {"delta": "Let me look.", "thinking": True},
        {"type": "tool_start", "tool": "web_search", "command": "q", "round": 1},
        {"type": "tool_output", "tool": "web_search", "output": "...", "exit_code": 0},
        {"type": "tool_start", "tool": "mod__google__google_doc_edit", "round": 1},
        {"type": "tool_output", "tool": "mod__google__google_doc_edit", "action_approval_id": "aa-1"},
        {"delta": "Here is "},
        {"delta": "the answer."},
        {"type": "metrics", "data": {}},
        {"type": "message_saved", "id": "msg-42"},
    ]

    async def fake_chat_stream(request: Request):
        form = await request.form()
        calls.append({"form": dict(form), "user": request.state.current_user,
                      "api_token": request.state.api_token,
                      "turn_context": getattr(request.state, "turn_context", None),
                      "auth": request.headers.get("authorization")})

        async def run():
            for ev in run_events:
                yield f"data: {json.dumps(ev)}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(run(), media_type="text/event-stream")
    from routes import chat_routes
    monkeypatch.setitem(chat_routes.HANDLERS, "chat_stream", fake_chat_stream)

    token = {"scopes": ["ext"], "owner": "ann"}

    @app.middleware("http")
    async def as_token(request: Request, call_next):
        if request.headers.get("authorization", "").startswith("Bearer ody_"):
            request.state.api_token = True
            request.state.api_token_owner = token["owner"]
            request.state.api_token_scopes = token["scopes"]
            request.state.current_user = "api"
        else:
            request.state.api_token = False
            request.state.current_user = None
        return await call_next(request)

    from src import action_approvals as AA
    monkeypatch.setattr(AA, "get", lambda aid: {"title": "Google Docs: edit the doc"} if aid == "aa-1" else None)

    uploads = []

    class Uploads:
        def save_upload(self, u, client_ip, owner=None, session_id=None):
            uploads.append({"name": u.filename, "mime": u.content_type, "bytes": u.file.read(),
                            "owner": owner, "session_id": session_id})
            return {"id": "up-1"}

    app.include_router(X.setup_ext_routes(Uploads()))
    return SimpleNamespace(c=TestClient(app), mgr=mgr, calls=calls, token=token, made=made,
                           switched=switched, uploads=uploads, events=run_events)


AUTH = {"Authorization": "Bearer ody_testtoken123"}


def _events(r):
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    out = []
    for block in r.text.split("\n\n"):
        if block.strip():
            assert block.startswith("data: ") and "\n" not in block, block
            out.append(json.loads(block[6:]))
    return out


def test_a_token_needs_the_ext_scope_and_an_owner(env):
    env.token["scopes"] = ["chat"]
    r = env.c.get("/api/ext/me", headers=AUTH)
    assert r.status_code == 403 and "ext" in r.json()["detail"]
    env.token.update(scopes=["ext"], owner=None)
    assert env.c.get("/api/ext/me", headers=AUTH).status_code == 403
    env.token["owner"] = "ann"
    r = env.c.get("/api/ext/me", headers=AUTH)
    assert r.status_code == 200
    me = r.json()
    assert me["user"] == "ann" and me["default_model"] == "qwen" and me["default_endpoint_id"] == "ep1"
    assert me["models"][0] == {"id": "qwen", "name": "Qwen", "endpoint_id": "ep1", "endpoint_name": "Local"}


# ── CORS ─────────────────────────────────────────────────────────────────

@pytest.fixture
def cors_client():
    from core.middleware import ModAwareCORSMiddleware
    app = FastAPI()

    @app.post("/api/ext/ask")
    async def ask():
        return {"ok": True}

    @app.get("/api/ext/sessions")
    async def sessions():
        return []

    @app.get("/api/sessions")
    async def web_sessions():
        return []

    app.add_middleware(ModAwareCORSMiddleware, allow_origins=["http://localhost"], allow_credentials=True,
                       allow_methods=["GET", "POST", "PUT", "DELETE"], allow_headers=["Authorization"])
    return TestClient(app)


def test_cors_preflight_from_an_extension_on_api_ext(cors_client):
    r = cors_client.options("/api/ext/ask", headers={
        "Origin": EXT_ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization, content-type"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == EXT_ORIGIN
    assert "POST" in r.headers["access-control-allow-methods"]
    assert "authorization" in r.headers["access-control-allow-headers"].lower()
    assert "access-control-allow-credentials" not in r.headers            # a Bearer token, never cookies
    r = cors_client.options("/api/ext/sessions", headers={"Origin": EXT_ORIGIN,
                                                          "Access-Control-Request-Method": "PATCH"})
    assert r.status_code == 200 and "PATCH" in r.headers["access-control-allow-methods"]
    # Part C's voice routes: the multipart STT upload and the TTS POST.
    for path, hdrs in (("/api/ext/stt", "authorization"), ("/api/ext/tts", "authorization, content-type"),
                       ("/api/ext/voices", "authorization")):
        r = cors_client.options(path, headers={"Origin": EXT_ORIGIN, "Access-Control-Request-Method": "POST",
                                               "Access-Control-Request-Headers": hdrs})
        assert r.status_code == 200 and r.headers["access-control-allow-origin"] == EXT_ORIGIN, path


def test_cors_answers_the_extension_on_api_ext_only(cors_client):
    r = cors_client.get("/api/ext/sessions", headers={"Origin": EXT_ORIGIN})
    assert r.headers.get("access-control-allow-origin") == EXT_ORIGIN
    # The rest of the API does not answer an extension's origin...
    r = cors_client.get("/api/sessions", headers={"Origin": EXT_ORIGIN})
    assert "access-control-allow-origin" not in r.headers
    r = cors_client.options("/api/sessions", headers={"Origin": EXT_ORIGIN, "Access-Control-Request-Method": "GET"})
    assert r.status_code == 400
    # ...and /api/ext/* does not answer a web origin that is not allowed.
    r = cors_client.get("/api/ext/sessions", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    r = cors_client.get("/api/ext/sessions", headers={"Origin": "chrome-extension://bad/../x"})
    assert "access-control-allow-origin" not in r.headers
    # The configured web origins keep their own CORS.
    r = cors_client.get("/api/sessions", headers={"Origin": "http://localhost"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost"


# ── chats ────────────────────────────────────────────────────────────────

def _chats(env):
    from src import chat_prefs
    m = env.mgr.sessions
    for sid, name, owner, last, kw in [
        ("old", "Old chat", "ann", 1, {}),
        ("new", "New chat", "ann", 3, {}),
        ("mid", "Middle", "ann", 2, {}),
        ("arch", "Archived", "ann", 4, {"archived": True}),
        ("thr", "A side thread", "ann", 5, {"parent": "new"}),
        ("nob", "Nobody", "ann", 6, {}),
        ("priv", "Company texts", "ann", 7, {}),
        ("bob", "Bob's", "bob", 8, {}),
    ]:
        s = Sess(sid, name, owner, **kw)
        s._last = __import__("datetime").datetime(2026, 11, last)
        m[sid] = s
    chat_prefs.set_pref("priv", "private", True)


def test_session_list_new_rename_and_instructions(env):
    _chats(env)
    r = env.c.get("/api/ext/sessions", headers=AUTH)
    assert r.status_code == 200
    rows = r.json()
    assert [x["id"] for x in rows] == ["new", "mid", "old"]           # newest first; others left out
    assert rows[0] == {"id": "new", "title": "New chat", "updated_at": "2026-11-03T00:00:00+00:00",
                       "has_instructions": False}

    r = env.c.post("/api/ext/sessions", headers=AUTH,
                   json={"title": "  Paper   coach ", "instructions": "Never rewrite my sentences."})
    assert r.status_code == 200
    sid = r.json()["id"]
    assert r.json() == {"id": sid, "title": "Paper coach"}
    assert env.mgr.sessions[sid].owner == "ann"
    from src import chat_prefs, private_chats
    assert chat_prefs.instructions(sid) == "Never rewrite my sentences."
    assert not private_chats.is_private(sid)                          # the panel never makes a private chat
    listed = {x["id"]: x for x in env.c.get("/api/ext/sessions", headers=AUTH).json()}
    assert listed[sid]["has_instructions"] is True

    r = env.c.patch(f"/api/ext/sessions/{sid}", headers=AUTH, json={"title": "Coach"})
    assert r.status_code == 200 and r.json()["title"] == "Coach"
    assert chat_prefs.instructions(sid) == "Never rewrite my sentences."   # a rename keeps them
    r = env.c.patch(f"/api/ext/sessions/{sid}", headers=AUTH, json={"instructions": ""})
    assert r.status_code == 200 and r.json()["instructions"] == ""
    assert chat_prefs.instructions(sid) == ""
    assert env.c.patch(f"/api/ext/sessions/{sid}", headers=AUTH, json={"title": "  "}).status_code == 400
    too_long = "x" * (chat_prefs.INSTRUCTIONS_MAX + 1)
    assert env.c.patch(f"/api/ext/sessions/{sid}", headers=AUTH, json={"instructions": too_long}).status_code == 400
    assert env.c.patch(f"/api/ext/sessions/{sid}", headers=AUTH, json={"instructions": 5}).status_code == 400


def test_another_users_chat_is_not_found_and_a_private_one_is_refused(env):
    _chats(env)
    for path in ("/api/ext/sessions/bob/messages",):
        assert env.c.get(path, headers=AUTH).status_code == 404
    assert env.c.patch("/api/ext/sessions/bob", headers=AUTH, json={"title": "mine"}).status_code == 404
    assert env.mgr.sessions["bob"].name == "Bob's"
    assert env.c.post("/api/ext/ask", headers=AUTH, json={"session_id": "bob", "message": "hi"}).status_code == 404
    # A private chat is never read, changed or sent to a model from the panel.
    assert env.c.get("/api/ext/sessions/priv/messages", headers=AUTH).status_code == 403
    assert env.c.patch("/api/ext/sessions/priv", headers=AUTH, json={"instructions": "x"}).status_code == 403
    r = env.c.post("/api/ext/ask", headers=AUTH, json={"session_id": "priv", "message": "hi", "mode": "chat"})
    assert r.status_code == 403
    assert env.calls == []
    from src import chat_prefs
    assert chat_prefs.instructions("priv") == ""


def test_messages_view(env):
    hist = [
        ChatMessage("user", "What does this page say?", {"timestamp": "2026-11-30T10:00:00+00:00"}),
        ChatMessage("user", "<untrusted>page</untrusted>", {"trusted": False, "source": "browser page"}),
        ChatMessage("assistant", "<think>read it</think>\n\nIt says hi.",
                    {"timestamp": "2026-11-30T10:00:05+00:00"}),
        ChatMessage("assistant", "Done.", {"thinking": "saved reasoning", "timestamp": "t3"}),
        ChatMessage("user", "/setup", {"source": "slash"}),
        ChatMessage("tool", "x", {}),
        ChatMessage("user", [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "x"}}], {}),
    ]
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann", history=hist)
    r = env.c.get("/api/ext/sessions/s1/messages", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == [
        {"role": "user", "text": "What does this page say?", "ts": "2026-11-30T10:00:00+00:00"},
        {"role": "assistant", "text": "It says hi.", "thinking": "read it", "ts": "2026-11-30T10:00:05+00:00"},
        {"role": "assistant", "text": "Done.", "thinking": "saved reasoning", "ts": "t3"},
        {"role": "user", "text": "look", "ts": None},
    ]


# ── a turn ───────────────────────────────────────────────────────────────

def test_ask_streams_exactly_the_contract_events(env):
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    r = env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "Summarize this", "mode": "agent",
        "page": {"url": "https://example.com/a", "title": "Example", "selection": "the bit", "text": "Full text."}})
    evs = _events(r)
    assert evs == [
        {"type": "thinking", "text": "Let me look."},
        {"type": "tool", "name": "web_search", "status": "start"},
        {"type": "tool", "name": "web_search", "status": "done"},
        {"type": "tool", "name": "mod__google__google_doc_edit", "status": "start"},
        {"type": "tool", "name": "mod__google__google_doc_edit", "status": "done"},
        {"type": "approval", "id": "aa-1", "summary": "Google Docs: edit the doc", "url": "http://testserver/#s1"},
        {"type": "delta", "text": "Here is "},
        {"type": "delta", "text": "the answer."},
        {"type": "done", "message_id": "msg-42"},
    ]
    allowed = {"delta": {"text"}, "thinking": {"text"}, "tool": {"name", "status"}, "approval": {"id", "summary", "url"},
               "done": {"message_id"}, "error": {"message"}}
    for e in evs:
        assert set(e) - {"type"} == allowed[e["type"]]
    # It ran the web app's turn as the token's owner, never as an API token.
    call = env.calls[0]
    assert call["user"] == "ann" and call["api_token"] is False and call["auth"] is None
    assert call["form"]["message"] == "Summarize this"                 # the page is not in the saved message
    assert call["form"]["session"] == "s1" and call["form"]["mode"] == "agent"
    assert call["form"]["allow_web_search"] == "true" and call["form"]["allow_bash"] == "true"
    ctx = call["turn_context"]
    assert len(ctx) == 1 and ctx[0]["role"] == "user" and ctx[0]["metadata"]["trusted"] is False
    body = ctx[0]["content"]
    assert "URL: https://example.com/a" in body and "Selected text:\nthe bit" in body and "Page text:\nFull text." in body


def test_ask_chat_mode_screenshot_model_and_other_run_events(env):
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    env.events[:] = [
        {"type": "tool_output", "tool": "propose_plan", "native_plan_id": "np-1"},
        {"ui_event": "screen_control_request", "request_id": "sc-1", "server_name": "pc"},
        {"type": "queued", "queue": []},
    ]
    import base64
    png = b"\x89PNG\r\n\x1a\nfake"
    r = env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "What is this?", "mode": "chat", "model": "gemma",
        "image": "data:image/png;base64," + base64.b64encode(png).decode()})
    evs = _events(r)
    assert [e["type"] for e in evs] == ["tool", "approval", "approval", "error", "done"]
    link = {"url": "http://testserver/#s1"}
    assert evs[1] == {"type": "approval", "id": "np-1", "summary": "A plan is waiting for your approval", **link}
    assert evs[2] == {"type": "approval", "id": "sc-1", "summary": "Screen control of pc", **link}
    assert evs[-1] == {"type": "done", "message_id": None}
    call = env.calls[0]
    assert call["form"]["mode"] == "chat" and "allow_bash" not in call["form"]
    assert json.loads(call["form"]["attachments"]) == ["up-1"]
    assert env.uploads == [{"name": "screenshot.png", "mime": "image/png", "bytes": png,
                            "owner": "ann", "session_id": "s1"}]
    assert env.switched == [("s1", "gemma")]
    assert call["turn_context"] == []                                 # no page, nothing added


def test_ask_validates_its_body(env):
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    post = lambda body: env.c.post("/api/ext/ask", headers=AUTH, json=body)  # noqa: E731
    assert post({"message": "hi"}).status_code == 400
    assert post({"session_id": "s1", "message": " "}).status_code == 400
    assert post({"session_id": "s1", "message": "hi", "mode": "research"}).status_code == 400
    assert post({"session_id": "s1", "message": "hi", "model": "not-mine"}).status_code == 400
    assert post({"session_id": "s1", "message": "hi", "image": "http://x/y.png"}).status_code == 400
    assert env.calls == []


def test_a_refused_turn_is_an_error_event(env, monkeypatch):
    from fastapi import HTTPException
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")

    async def refused(*a, **k):
        raise HTTPException(400, "No model selected for this chat.")
    monkeypatch.setattr(X, "start_chat_turn", refused)
    evs = _events(env.c.post("/api/ext/ask", headers=AUTH, json={"session_id": "s1", "message": "hi"}))
    assert evs == [{"type": "error", "message": "No model selected for this chat."}]


def test_run_errors_become_error_events():
    import asyncio

    async def chunks():
        yield 'event: error\ndata: {"error": "Upstream 500", "status": 500}\n\n'
        yield 'data: {"delta": "partial"}\n\n'
        yield "data: [DONE]\n\n"
        yield 'data: {"delta": "after done is ignored"}\n\n'

    async def collect():
        return [e async for e in X.translate(chunks())]
    assert asyncio.run(collect()) == [{"type": "error", "message": "Upstream 500"},
                                      {"type": "delta", "text": "partial"},
                                      {"type": "done", "message_id": None}]


# ── the page: a Google Doc, or the page text ─────────────────────────────

def _doc_tool(monkeypatch, text=None, error=None, title="Thesis"):
    calls = []

    async def execute(tool, content, owner, session_id):
        args = json.loads(content)
        calls.append((tool, args, owner, session_id))
        if error:
            return "x", {"error": error, "exit_code": 1}
        # The Google add-on's window(): a slice and a note when there is more.
        start, size = args["offset"], args["max_chars"]
        part = text[start:start + size]
        end = start + len(part)
        note = ""
        if end < len(text):
            note = f"[Showing characters {start}-{end} of {len(text)}. Call google_doc_read again with offset={end} for more.]"
        elif start:
            note = f"[Showing characters {start}-{end} of {len(text)}: the end.]"
        head = f"# {title}  (id {args['document']}, https://docs.google.com/document/d/x/edit)\n\n"
        return "mod: Google google_doc_read", {"output": head + (part or "(The document is empty.)")
                                               + ("\n" + note if note else ""), "exit_code": 0}
    from src.mods import tools as mod_tools
    monkeypatch.setattr(mod_tools, "execute", execute)
    monkeypatch.setattr(X, "_google_docs_usable", lambda owner: True)
    return calls


DOC_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz_0123456789"


def test_a_short_doc_is_read_whole(monkeypatch):
    import asyncio
    calls = _doc_tool(monkeypatch, text="Para one.\n\nPara two.")
    doc = asyncio.run(X.fetch_google_doc("ann", DOC_ID, "s1"))
    assert doc == {"title": "Thesis", "text": "Para one.\n\nPara two.", "trimmed": False, "total": None}
    assert calls[0][0] == "mod__google__google_doc_read" and calls[0][2] == "ann"
    ctx = X.page_context({"url": "https://docs.google.com/document/d/x/edit", "text": "page junk",
                          "doc_id": DOC_ID}, doc)
    assert 'Google Doc "Thesis" text (read from Google Docs):\nPara one.\n\nPara two.' in ctx
    assert "page junk" not in ctx and "trimmed" not in ctx


def test_a_long_doc_is_read_in_windows_and_trimmed_to_60k(monkeypatch):
    import asyncio
    text = "".join(f"{i:07d}\n" for i in range(10000))               # 80,000 chars
    calls = _doc_tool(monkeypatch, text=text)
    doc = asyncio.run(X.fetch_google_doc("ann", DOC_ID, "s1"))
    assert doc["text"] == text[:X.DOC_CHARS]                         # windows join without gaps
    assert doc["trimmed"] is True and doc["total"] == 80000
    assert all(c[1]["max_chars"] <= X.DOC_STEP for c in calls)
    ctx = X.page_context({"doc_id": DOC_ID}, doc)
    assert "[Document trimmed: only the first 60000 of 80000 characters are included.]" in ctx
    # Just over one window, read to the end: not trimmed.
    text = "y" * (X.DOC_STEP + 5)
    _doc_tool(monkeypatch, text=text)
    doc = asyncio.run(X.fetch_google_doc("ann", DOC_ID, "s1"))
    assert doc["text"] == text and doc["trimmed"] is False


def test_no_docs_access_falls_back_to_the_page(monkeypatch, env):
    import asyncio
    _doc_tool(monkeypatch, error="Google Docs is not connected. Connect it in the Google add-on's settings.")
    assert asyncio.run(X.fetch_google_doc("ann", DOC_ID, "s1")) is None
    # Without the add-on the tool is never called.
    calls = _doc_tool(monkeypatch, text="secret")
    monkeypatch.setattr(X, "_google_docs_usable", lambda owner: False)
    assert asyncio.run(X.fetch_google_doc("ann", DOC_ID, "s1")) is None
    assert calls == []
    assert asyncio.run(X.fetch_google_doc("ann", "../../etc", "s1")) is None
    # Through /ask: a tool start/done for the read, then the page text and selection are the context.
    _doc_tool(monkeypatch, error="not connected")
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    big = "z" * (X.PAGE_CHARS + 10)
    evs = _events(env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "Check my thesis", "mode": "chat",
        "page": {"url": "https://docs.google.com/document/d/x/edit", "title": "Thesis - Google Docs",
                 "selection": "my claim", "text": big, "doc_id": DOC_ID}}))
    assert evs[:2] == [{"type": "tool", "name": "google_doc_read", "status": "start"},
                       {"type": "tool", "name": "google_doc_read", "status": "done"}]
    body = env.calls[0]["turn_context"][0]["content"]
    assert "Selected text:\nmy claim" in body and "read from Google Docs" not in body
    assert f"[Page text trimmed: only the first {X.PAGE_CHARS} of {len(big)} characters are included.]" in body


# ── pinned instructions reach every turn ─────────────────────────────────

def test_instructions_join_the_system_message(monkeypatch, tmp_path):
    from src import chat_prefs
    monkeypatch.setattr(chat_prefs, "PREFS_FILE", str(tmp_path / "p.json"))
    msgs = [{"role": "system", "content": "You are Odysseus."}, {"role": "user", "content": "hi"}]
    chat_prefs.apply_instructions(msgs, "c1")
    assert msgs[0]["content"] == "You are Odysseus."                 # none set: unchanged
    chat_prefs.set_pref("c1", "instructions", "  Be a strict coach.  ")
    assert chat_prefs.get("c1")["instructions"] == "Be a strict coach."
    chat_prefs.apply_instructions(msgs, "c1")
    chat_prefs.apply_instructions(msgs, "c1")                        # once only
    assert msgs[0]["content"].count("Be a strict coach.") == 1
    assert msgs[0]["content"].startswith("You are Odysseus.\n\n" + chat_prefs.INSTRUCTIONS_HEADER)
    bare = [{"role": "user", "content": "hi"}]
    chat_prefs.apply_instructions(bare, "c1")
    assert bare[0]["role"] == "system" and "Be a strict coach." in bare[0]["content"]
    # Clearing them puts the chat back to the defaults.
    assert chat_prefs.set_pref("c1", "instructions", "") == chat_prefs.DEFAULTS


def test_the_web_handlers_are_registered_for_the_panel():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "routes" / "chat_routes.py").read_text(encoding="utf-8")
    assert 'HANDLERS["chat_stream"] = chat_stream' in src and 'HANDLERS["chat_stop"] = chat_stop' in src


def test_every_turn_path_applies_instructions_and_the_panel_context():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    helpers = (root / "routes" / "chat_helpers.py").read_text(encoding="utf-8")
    assert "_chat_prefs.apply_instructions(messages, session_id)" in helpers
    assert 'getattr(getattr(request, "state", None), "turn_context", None)' in helpers
    queue = (root / "src" / "chat_queue.py").read_text(encoding="utf-8")
    assert "chat_prefs.apply_instructions(context, session_id)" in queue


# ── additions asked for by the extension (CHANGES-A) ─────────────────────

def test_read_one_session_and_stop(env, monkeypatch):
    _chats(env)
    from src import chat_prefs
    chat_prefs.set_pref("new", "instructions", "Be brief.")
    r = env.c.get("/api/ext/sessions/new", headers=AUTH)
    assert r.json() == {"id": "new", "title": "New chat", "instructions": "Be brief."}
    assert env.c.get("/api/ext/sessions/bob", headers=AUTH).status_code == 404
    assert env.c.get("/api/ext/sessions/priv", headers=AUTH).status_code == 403
    seen = []

    async def stop(request, owner, sid):
        seen.append((owner, sid))
        return {"stopped": True, "screen_control_revoked": 0}
    monkeypatch.setattr(X, "stop_chat_turn", stop)
    assert env.c.post("/api/ext/sessions/new/stop", headers=AUTH).json() == {"ok": True, "stopped": True}
    assert env.c.post("/api/ext/sessions/bob/stop", headers=AUTH).status_code == 404
    assert seen == [("ann", "new")]


def test_stop_runs_the_web_apps_stop_as_the_owner(monkeypatch):
    import asyncio
    from routes import chat_routes
    got = []

    async def chat_stop(request: Request, session_id: str):
        got.append((request.state.current_user, request.state.api_token, session_id, request.url.path,
                    request.headers.get("authorization")))
        return {"stopped": True}
    monkeypatch.setitem(chat_routes.HANDLERS, "chat_stop", chat_stop)
    scope = {"type": "http", "method": "POST", "path": "/api/ext/sessions/s1/stop", "headers": [
        (b"authorization", b"Bearer ody_x")], "query_string": b"", "client": ("1.2.3.4", 1)}
    out = asyncio.run(X.stop_chat_turn(Request(scope), "ann", "s1"))
    assert out == {"stopped": True} and got == [("ann", False, "s1", "/api/chat/stop/s1", None)]


def test_approvals_link_to_the_chat():
    import asyncio

    async def chunks():
        yield 'data: {"type": "tool_output", "tool": "x", "native_plan_id": "np-1"}\n\n'
        yield "data: [DONE]\n\n"

    async def collect(url):
        return [e async for e in X.translate(chunks(), url)]
    assert asyncio.run(collect("https://ody.example/#s1"))[1] == {
        "type": "approval", "id": "np-1", "summary": "A plan is waiting for your approval",
        "url": "https://ody.example/#s1"}
    assert "url" not in asyncio.run(collect(""))[1]


def test_quiet_streams_get_pings():
    import asyncio

    async def slow():
        yield {"type": "delta", "text": "a"}
        await asyncio.sleep(0.25)
        yield {"type": "done", "message_id": None}

    async def collect():
        return [e async for e in X.with_pings(slow(), every=0.05)]
    out = asyncio.run(collect())
    assert out[0] == {"type": "delta", "text": "a"} and out[-1]["type"] == "done"
    assert out.count(None) >= 2                                       # ": ping" while it was quiet
    assert X.PING == ": ping\n\n"


def test_auth_errors_on_api_ext_carry_detail_and_cors():
    from core.middleware import auth_error_response
    scope = {"type": "http", "method": "GET", "path": "/api/ext/me", "query_string": b"",
             "headers": [(b"origin", EXT_ORIGIN.encode())]}
    r = auth_error_response(Request(scope), 401, "Invalid API token")
    assert r.status_code == 401 and json.loads(r.body) == {"error": "Invalid API token", "detail": "Invalid API token"}
    assert r.headers["access-control-allow-origin"] == EXT_ORIGIN
    scope.update(path="/api/sessions")
    r = auth_error_response(Request(scope), 401, "Not authenticated")
    assert json.loads(r.body) == {"error": "Not authenticated"} and "access-control-allow-origin" not in r.headers
    scope.update(path="/api/ext/me", headers=[(b"origin", b"https://evil.example")])
    assert "access-control-allow-origin" not in auth_error_response(Request(scope), 401, "x").headers


# ── GitHub pages, several tabs, attached files ───────────────────────────

GH_URL = "https://github.com/ann/secret/blob/master/docs/guide.pdf"


def _gh(monkeypatch, admin=True):
    seen = []

    async def fetch(url):
        seen.append(url)
        if "pic.png" in url:
            return {"ok": True, "kind": "image", "title": "ann/secret/pic.png @ master", "text": "(an image, 4 bytes)",
                    "url": url, "image": {"bytes": b"\x89PNG", "mime": "image/png", "name": "pic.png"}}
        if "nope" in url:
            return {"ok": False, "error": "not found, or the server's GitHub login cannot see it"}
        return {"ok": True, "kind": "pdf", "title": "ann/secret/docs/guide.pdf @ master",
                "text": "CSCN345 guide text", "url": url, "trimmed": False, "total": 18, "image": None}
    monkeypatch.setattr(X, "fetch_github", fetch)
    monkeypatch.setattr(X, "_is_admin", lambda request, owner: admin)
    return seen


def test_a_github_page_is_read_for_the_admin(env, monkeypatch):
    seen = _gh(monkeypatch)
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    r = env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "What is this?",
        "page": {"url": GH_URL, "title": "guide.pdf", "text": "This repository is private"}})
    evs = _events(r)
    assert evs[:2] == [{"type": "tool", "name": "github_read", "status": "start"},
                       {"type": "tool", "name": "github_read", "status": "done"}]
    assert seen == [GH_URL]
    ctx = env.calls[0]["turn_context"]
    assert ctx[0]["metadata"]["trusted"] is False and "UNTRUSTED" in ctx[0]["content"]
    assert "CSCN345 guide text" in ctx[0]["content"] and "This repository is private" not in ctx[0]["content"]


def test_a_github_image_is_attached_and_a_refusal_is_noted(env, monkeypatch):
    _gh(monkeypatch)
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "?", "page": {"url": "https://github.com/ann/secret/blob/master/pic.png"}})
    assert env.uploads[0]["name"] == "pic.png" and env.uploads[0]["mime"] == "image/png"
    assert json.loads(env.calls[0]["form"]["attachments"]) == ["up-1"]
    env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "?", "page": {"url": "https://github.com/x/nope/blob/m/a", "text": "page"}})
    body = env.calls[1]["turn_context"][0]["content"]
    assert "Reading this from GitHub failed" in body and "Page text:\npage" in body


def test_github_is_not_read_for_a_non_admin(env, monkeypatch):
    seen = _gh(monkeypatch, admin=False)
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    evs = _events(env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "?", "page": {"url": GH_URL, "text": "the page"}}))
    assert seen == [] and all(e.get("name") != "github_read" for e in evs)
    assert "Page text:\nthe page" in env.calls[0]["turn_context"][0]["content"]


def test_several_shared_tabs_each_get_a_header_and_page_is_not_doubled(env, monkeypatch):
    seen = _gh(monkeypatch)
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    r = env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "Compare",
        "page": {"url": "https://a.example/", "title": "A", "text": "alpha"},
        "pages": [{"url": "https://a.example/", "title": "A", "text": "alpha"},
                  {"url": "https://b.example/", "title": "B", "text": "beta " * 40000},
                  {"url": GH_URL, "title": "guide"}]})
    _events(r)
    ctx = env.calls[0]["turn_context"]
    assert len(ctx) == 1 and ctx[0]["metadata"]["trusted"] is False
    body = ctx[0]["content"]
    assert "shared 3 browser tabs" in body
    assert body.count("===== Shared tab") == 3 and body.count("alpha") == 1
    assert "CSCN345 guide text" in body and seen == [GH_URL]
    assert "This tab's context trimmed" in body
    assert len(body) < X.PAGES_CHARS + 5000


def test_page_not_in_pages_is_added_first(env):
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "?", "page": {"url": "https://a.example/", "text": "alpha"},
        "pages": [{"url": "https://b.example/", "text": "beta"}]})
    body = env.calls[0]["turn_context"][0]["content"]
    assert body.index("alpha") < body.index("beta")
    r = env.c.post("/api/ext/ask", headers=AUTH, json={"session_id": "s1", "message": "?", "pages": "nope"})
    assert r.status_code == 400


def _file(name, mime, raw):
    import base64
    return {"name": name, "mime": mime, "data": f"data:{mime};base64," + base64.b64encode(raw).decode()}


def test_files_are_saved_as_uploads_and_attached(env):
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")
    pdf = b"%PDF-1.4 fake"
    r = env.c.post("/api/ext/ask", headers=AUTH, json={
        "session_id": "s1", "message": "Read these",
        "files": [_file("notes.pdf", "application/pdf", pdf), _file("a.txt", "text/plain", b"hello")]})
    _events(r)
    assert [(u["name"], u["mime"], u["bytes"], u["owner"], u["session_id"]) for u in env.uploads] == [
        ("notes.pdf", "application/pdf", pdf, "ann", "s1"), ("a.txt", "text/plain", b"hello", "ann", "s1")]
    assert json.loads(env.calls[0]["form"]["attachments"]) == ["up-1", "up-1"]


def test_bad_files_are_refused_before_anything_runs(env, monkeypatch):
    env.mgr.sessions["s1"] = Sess("s1", "Chat", "ann")

    def ask(files):
        return env.c.post("/api/ext/ask", headers=AUTH, json={"session_id": "s1", "message": "?", "files": files})
    ok = _file("a.txt", "text/plain", b"x")
    r = ask([ok] * 6)
    assert r.status_code == 400 and "at most 5" in r.json()["detail"]
    assert ask([_file("setup.exe", "application/pdf", b"%PDF")]).status_code == 400
    assert ask([_file("run.sh", "text/plain", b"echo")]).status_code == 400
    assert ask([_file("x.pdf", "application/pdf", b"MZ\x90\x00")]).status_code == 400
    assert ask([_file("x.bin", "application/x-msdownload", b"abc")]).status_code == 400
    assert ask([_file("x.html", "text/html", b"<script>")]).status_code == 400
    assert ask([{"name": "a.txt", "mime": "text/plain", "data": "not a data url"}]).status_code == 400
    assert ask([dict(_file("a.txt", "text/plain", b"x"), mime="image/png")]).status_code == 400
    monkeypatch.setattr(X, "MAX_FILE_BYTES", 10)
    r = ask([_file("big.txt", "text/plain", b"y" * 11)])
    assert r.status_code == 413 and "detail" in r.json()
    assert env.uploads == [] and env.calls == []


# ── a screenshot sent to a text-only model ──────────────────────────────

class _ShotUploads:
    def __init__(self, path):
        self.path = path

    def resolve_upload(self, fid, owner=None):
        return {"id": fid, "name": "screenshot.jpg", "mime": "image/jpeg", "path": self.path, "size": 1}

    def is_image_file(self, name, mime=""):
        return True


@pytest.mark.asyncio
async def test_a_panel_screenshot_for_a_text_only_model_is_described_by_the_gateway_describer(monkeypatch, tmp_path):
    """The panel's screenshot is an upload the web app's turn reads
    (src/chat_handler.py). With no vision model set and a text-only chat
    model, the gateway auto model's describer reads it, for the question."""
    from src import chat_handler, document_processor as dp, gateway_router, openai_gateway, settings
    shot = tmp_path / "screenshot.jpg"
    shot.write_bytes(b"\xff\xd8not-really-a-jpeg")
    monkeypatch.setattr(chat_handler, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(chat_handler, "model_supports_vision", lambda *a, **k: False)
    monkeypatch.setattr(settings, "get_setting", lambda k, d=None: {"vision_enabled": True, "vision_model": ""}.get(k, d))
    monkeypatch.setattr(dp, "_load_vl_settings", lambda: {"vision_enabled": True, "vision_model": ""})
    monkeypatch.setattr(gateway_router, "config", lambda: {"describer": "desk:qwen2.5vl:7b", "disabled": []})
    monkeypatch.setattr(openai_gateway, "resolve",
                        lambda m, o: ("http://desk.test/v1/chat/completions", {}, "qwen2.5vl:7b", False))
    from src import endpoint_resolver
    monkeypatch.setattr(endpoint_resolver, "resolve_vision_fallback_candidates", lambda owner=None: [])
    calls = []
    monkeypatch.setattr(dp, "llm_call", lambda url, model, messages, headers=None, timeout=None:
                        calls.append((model, messages[0]["content"][0]["text"])) or "Outline: Intro, Methods")
    monkeypatch.setattr(chat_handler, "build_user_content", lambda text, *a, **k: text)
    h = chat_handler.ChatHandler(session_manager=None, memory_manager=None, chat_processor=None,
                                 research_handler=None, preset_manager=None, upload_handler=_ShotUploads(str(shot)))
    sess = SimpleNamespace(model="qwen3.8:27b", endpoint_url="", owner="jaron", id="s1")
    enhanced, _uc, _t, _yt, meta = await h.preprocess_message("im section 1", ["shot1.jpg"], sess,
                                                             auto_opened_docs=[])
    assert calls and calls[0][0] == "qwen2.5vl:7b" and "im section 1" in calls[0][1]
    assert "Outline: Intro, Methods" in enhanced and "No vision model configured" not in enhanced
    assert meta[0]["vision_model"] == "qwen2.5vl:7b"
