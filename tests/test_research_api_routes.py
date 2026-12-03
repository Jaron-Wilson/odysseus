"""Deep research for LLM agents: /api/v1/research (routes/research_api_routes.py).

A small app stands in for app.py's auth middleware: the X-Test-Token header
picks one of TOKENS and sets request.state the way AuthMiddleware does for a
bearer ody_ token (current_user "api", api_token_owner, api_token_scopes);
X-Test-User is a signed-in browser user. The research worker is the real
ResearchHandler with only its search-and-write step (call_research_service)
replaced, so start, background run, save to disk, status, report and cancel
all go through the real code.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import routes.research_routes as research_routes
import src.research_handler as rh
from core.middleware import research_token_fenced
from routes.api_token_routes import TOKEN_PROFILES, _normalize_scopes
from routes.research_api_routes import setup_research_api_routes

TOKENS = {
    "alice-research": ("alice", ["research"]),
    "alice-chat": ("alice", ["chat"]),
    "bob-research": ("bob", ["research"]),
    "carol-research": ("carol", ["research"]),   # carol may not use research
    "ghost-research": ("ghost", ["research"]),   # owner deleted
}


class _AuthManager:
    is_configured = True
    users = {"alice": {}, "bob": {}, "carol": {}}

    def get_privileges(self, username):
        return {"can_use_research": username != "carol"}


def _app(handler, data_dir):
    app = FastAPI()
    app.state.auth_manager = _AuthManager()

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        tok = request.headers.get("x-test-token")
        user = request.headers.get("x-test-user")
        if tok:
            owner, scopes = TOKENS[tok]
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = owner
            request.state.api_token_scopes = scopes
        else:
            request.state.current_user = user
            request.state.api_token = False
        return await call_next(request)

    app.include_router(setup_research_api_routes(handler, data_dir=str(data_dir)))
    return app


@pytest.fixture
def env(tmp_path, monkeypatch):
    data_dir = tmp_path / "deep_research"
    data_dir.mkdir()
    monkeypatch.setattr(rh, "RESEARCH_DATA_DIR", data_dir)
    # The owner's research model: no real endpoint is ever called.
    calls = []

    def fake_resolve(role, owner=None, **kw):
        calls.append((role, owner))
        return ("http://model.invalid/v1/chat/completions", f"{owner}-model", {})

    monkeypatch.setattr(research_routes, "resolve_endpoint", fake_resolve)

    handler = rh.ResearchHandler()
    gate = {"event": None}

    async def fake_service(self, query, llm_endpoint, llm_model, **kw):
        entry = kw["_task_entry"]
        entry["researcher"] = SimpleNamespace(
            findings=[{"url": "https://example.org/a", "title": "Source A",
                       "summary": "A clear finding about the question."}],
            evolving_report="partial", cancel=lambda: None)
        if gate["event"] is not None:
            await gate["event"].wait()
        return f"# Report\n\nAnswer to {query} by {llm_model}."

    monkeypatch.setattr(rh.ResearchHandler, "call_research_service", fake_service)
    client = TestClient(_app(handler, data_dir))
    with client:
        yield SimpleNamespace(client=client, handler=handler, data_dir=data_dir,
                              calls=calls, gate=gate)


def _h(token=None, user=None):
    return {"X-Test-Token": token} if token else {"X-Test-User": user}


def _start(env, token="alice-research", **body):
    body.setdefault("query", "what is odysseus")
    return env.client.post("/api/v1/research", json=body, headers=_h(token))


# ── auth ─────────────────────────────────────────────────────────────────

def test_token_without_research_scope_gets_403_everywhere(env):
    h = _h("alice-chat")
    assert _start(env, token="alice-chat").status_code == 403
    for path in ("/api/v1/research", "/api/v1/research/tools.json",
                 "/api/v1/research/rp-abc", "/api/v1/research/rp-abc/report"):
        r = env.client.get(path, headers=h)
        assert r.status_code == 403, path
        assert "research" in r.json()["detail"]
    assert env.client.post("/api/v1/research/rp-abc/cancel", headers=h).status_code == 403
    assert env.handler._active_tasks == {}


def test_token_owner_without_privilege_cannot_start(env):
    r = _start(env, token="carol-research")
    assert r.status_code == 403
    assert env.handler._active_tasks == {}


def test_token_whose_owner_is_gone_gets_nothing(env):
    assert _start(env, token="ghost-research").status_code == 403
    assert env.client.get("/api/v1/research", headers=_h("ghost-research")).status_code == 403


def test_run_belongs_to_token_owner_and_is_invisible_to_others(env):
    r = _start(env)
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    # Started as alice, on alice's model.
    assert env.handler._active_tasks[rid]["owner"] == "alice"
    assert r.json()["model"] == "alice-model"
    assert all(owner == "alice" for _, owner in env.calls)

    done = env.client.get(f"/api/v1/research/{rid}/report?wait=10", headers=_h("alice-research"))
    assert done.status_code == 200
    assert json.loads((env.data_dir / f"{rid}.json").read_text())["owner"] == "alice"

    # Bob (token or browser) sees none of it: 404, not 403.
    for headers in (_h("bob-research"), _h(user="bob")):
        assert env.client.get(f"/api/v1/research/{rid}", headers=headers).status_code == 404
        assert env.client.get(f"/api/v1/research/{rid}/report", headers=headers).status_code == 404
        assert env.client.post(f"/api/v1/research/{rid}/cancel", headers=headers).status_code == 404
        listed = env.client.get("/api/v1/research", headers=headers).json()
        assert listed == {"research": [], "total": 0}

    # Alice's browser session sees the same run as her token.
    mine = env.client.get("/api/v1/research", headers=_h(user="alice")).json()
    assert [x["id"] for x in mine["research"]] == [rid]


def test_other_users_saved_runs_and_ownerless_runs_stay_hidden(env):
    for rid, owner in (("rp-bob1", "bob"), ("rp-legacy", None)):
        data = {"query": "secret", "status": "done", "result": "secret report",
                "sources": [], "started_at": 1, "completed_at": 2}
        if owner:
            data["owner"] = owner
        (env.data_dir / f"{rid}.json").write_text(json.dumps(data))
    h = _h("alice-research")
    assert env.client.get("/api/v1/research", headers=h).json()["total"] == 0
    for rid in ("rp-bob1", "rp-legacy"):
        assert env.client.get(f"/api/v1/research/{rid}", headers=h).status_code == 404
        assert env.client.get(f"/api/v1/research/{rid}/report", headers=h).status_code == 404
    # Bob still has his.
    assert env.client.get("/api/v1/research/rp-bob1", headers=_h("bob-research")).status_code == 200


def test_bad_ids_are_404(env):
    h = _h("alice-research")
    for rid in ("..%2Fsecret", "a.b", "x" * 200):
        assert env.client.get(f"/api/v1/research/{rid}", headers=h).status_code == 404


def test_research_only_token_is_fenced_to_its_routes():
    assert research_token_fenced(["research"], "/api/sessions")
    assert research_token_fenced(["research"], "/api/research/library")
    assert research_token_fenced(["research"], "/v1/chat/completions")
    assert research_token_fenced(["research"], "/api/v1/researchX")
    assert not research_token_fenced(["research"], "/api/v1/research")
    assert not research_token_fenced(["research"], "/api/v1/research/rp-1/report")
    # Tokens with more scopes are judged by those scopes' own gates.
    assert not research_token_fenced(["research", "chat"], "/v1/chat/completions")
    assert not research_token_fenced(["chat"], "/api/sessions")


def test_research_scope_and_profile_are_accepted():
    assert _normalize_scopes("research") == ["research"]
    assert _normalize_scopes(None, "deep_research") == ["research"]
    assert TOKEN_PROFILES["deep_research"] == ["research"]


# ── the flow ─────────────────────────────────────────────────────────────

def test_start_status_report_list_flow(env):
    h = _h("alice-research")
    r = _start(env, rounds=3)
    assert r.status_code == 200
    body = r.json()
    rid = body["id"]
    assert rid.startswith("rp-") and body["status"] == "running" and body["rounds"] == 3
    assert body["report_url"] == f"/api/v1/research/{rid}/report"

    rep = env.client.get(f"/api/v1/research/{rid}/report?wait=10", headers=h)
    assert rep.status_code == 200
    out = rep.json()
    assert out["status"] == "done"
    assert out["report"].startswith("# Report")
    assert "alice-model" in out["report"]
    assert out["sources"] == [{"url": "https://example.org/a", "title": "Source A"}]

    md = env.client.get(f"/api/v1/research/{rid}/report?format=markdown", headers=h)
    assert md.status_code == 200
    assert md.headers["content-type"].startswith("text/markdown")
    assert md.text.startswith("# Report")

    st = env.client.get(f"/api/v1/research/{rid}", headers=h).json()
    assert st["status"] == "done" and st["source_count"] == 1 and st["query"] == "what is odysseus"

    listed = env.client.get("/api/v1/research", headers=h).json()
    assert [x["id"] for x in listed["research"]] == [rid]
    assert env.client.get("/api/v1/research?status=running", headers=h).json()["total"] == 0

    # Reading the report does not consume it (the chat flow's result call does).
    assert "consumed" not in json.loads((env.data_dir / f"{rid}.json").read_text())


def test_rounds_auto_and_bounds(env):
    seen = []
    orig = env.handler.start_research

    def spy(**kw):
        seen.append(kw["max_rounds"])
        return orig(**kw)

    env.handler.start_research = spy
    assert _start(env, rounds="auto").json()["rounds"] == "auto"
    assert _start(env).json()["rounds"] == "auto"
    assert _start(env, rounds=20).status_code == 200
    assert seen == [20, 20, 20]  # auto runs with the 20-round safety cap
    for bad in (0, 21, -1, "lots"):
        assert _start(env, rounds=bad).status_code == 422, bad
    assert _start(env, query="   ").status_code == 422


def test_running_report_is_202_then_cancel(env):
    env.gate["event"] = asyncio.Event()  # the worker waits on this forever
    h = _h("alice-research")
    rid = _start(env).json()["id"]

    st = env.client.get(f"/api/v1/research/{rid}", headers=h).json()
    assert st["status"] == "running"
    running = env.client.get(f"/api/v1/research/{rid}/report?wait=0", headers=h)
    assert running.status_code == 202
    assert running.json()["report"] is None
    assert env.client.get("/api/v1/research?status=running", headers=h).json()["total"] == 1

    c = env.client.post(f"/api/v1/research/{rid}/cancel", headers=h)
    assert c.json() == {"id": rid, "cancelled": True}
    assert env.client.get(f"/api/v1/research/{rid}", headers=h).json()["status"] == "cancelled"
    # A second cancel is a no-op.
    assert env.client.post(f"/api/v1/research/{rid}/cancel", headers=h).json()["cancelled"] is False


def test_tools_json_is_openai_function_schema(env):
    out = env.client.get("/api/v1/research/tools.json", headers=_h("alice-research")).json()
    names = [t["function"]["name"] for t in out["tools"]]
    assert names == ["deep_research_start", "deep_research_status", "deep_research_report",
                     "deep_research_list", "deep_research_cancel"]
    for t in out["tools"]:
        assert t["type"] == "function"
        assert t["function"]["parameters"]["type"] == "object"
        assert t["function"]["name"] in out["routes"]
