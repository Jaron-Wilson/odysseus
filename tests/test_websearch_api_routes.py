"""Plain web search for programs: /api/v1/websearch (routes/websearch_api_routes.py).

A small app stands in for app.py's auth middleware, as in test_research_api_routes.py: X-Test-Token picks a token
from TOKENS; X-Test-User is a signed-in browser user. Search and fetch are fakes: nothing leaves the machine.
"""

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from core.middleware import websearch_token_fenced
from routes.api_token_routes import TOKEN_PROFILES, _normalize_scopes
from routes.websearch_api_routes import MAX_TEXT, setup_websearch_api_routes

TOKENS = {
    "alice-websearch": ("alice", ["websearch"]),
    "alice-chat": ("alice", ["chat"]),
    "orphan-websearch": ("", ["websearch"]),
}


def _app(search=None, fetch=None):
    app = FastAPI()

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        tok = request.headers.get("x-test-token")
        if tok:
            owner, scopes = TOKENS[tok]
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = owner
            request.state.api_token_scopes = scopes
        else:
            request.state.current_user = request.headers.get("x-test-user")
            request.state.api_token = False
        return await call_next(request)

    app.include_router(setup_websearch_api_routes(search=search, fetch=fetch))
    return app


def _fake_search(calls):
    def search(q, count):
        calls.append((q, count))
        return [{"title": "Sam Example, Analyst", "url": "https://www.example.test/in/sam", "snippet": "Analyst at Co"},
                {"title": "no url"},
                {"title": "Portfolio", "url": "https://sam.example.test/", "content": "Projects"}]
    return search


def test_search_returns_results_only_and_needs_the_scope():
    calls = []
    c = TestClient(_app(search=_fake_search(calls)))
    r = c.post("/api/v1/websearch", json={"query": "  Sam   Example  ", "count": 5},
               headers={"x-test-token": "alice-websearch"})
    assert r.status_code == 200
    d = r.json()
    assert d["query"] == "Sam Example" and calls == [("Sam Example", 5)]
    assert [x["url"] for x in d["results"]] == ["https://www.example.test/in/sam", "https://sam.example.test/"]
    assert d["results"][1]["snippet"] == "Projects"
    # a chat token is refused
    r = c.post("/api/v1/websearch", json={"query": "x"}, headers={"x-test-token": "alice-chat"})
    assert r.status_code == 403
    r = c.post("/api/v1/websearch", json={"query": "x"}, headers={"x-test-token": "orphan-websearch"})
    assert r.status_code == 403
    # count is bounded
    r = c.post("/api/v1/websearch", json={"query": "x", "count": 500}, headers={"x-test-token": "alice-websearch"})
    assert r.status_code == 422


def test_search_provider_error_is_a_502():
    def boom(q, n):
        raise RuntimeError("down")
    c = TestClient(_app(search=boom))
    r = c.post("/api/v1/websearch", json={"query": "x"}, headers={"x-test-token": "alice-websearch"})
    assert r.status_code == 502


def test_fetch_caps_text_and_refuses_other_schemes():
    seen = []

    def fetch(url):
        seen.append(url)
        return {"title": "Sam", "content": "a" * (MAX_TEXT + 50), "success": True}
    c = TestClient(_app(fetch=fetch))
    h = {"x-test-token": "alice-websearch"}
    r = c.post("/api/v1/websearch/fetch", json={"url": "https://sam.example.test/"}, headers=h)
    assert r.status_code == 200
    d = r.json()
    assert d["success"] and d["truncated"] and len(d["text"]) == MAX_TEXT and seen == ["https://sam.example.test/"]
    r = c.post("/api/v1/websearch/fetch", json={"url": "file:///etc/passwd"}, headers=h)
    assert r.status_code == 400
    r = c.post("/api/v1/websearch/fetch", json={"url": "https://sam.example.test/"},
               headers={"x-test-token": "alice-chat"})
    assert r.status_code == 403


def test_fetch_failure_is_reported_not_raised():
    def fetch(url):
        raise RuntimeError("blocked")
    c = TestClient(_app(fetch=fetch))
    r = c.post("/api/v1/websearch/fetch", json={"url": "https://sam.example.test/"},
               headers={"x-test-token": "alice-websearch"})
    assert r.status_code == 200 and r.json()["success"] is False


def test_browser_user_may_search():
    c = TestClient(_app(search=_fake_search([])))
    r = c.post("/api/v1/websearch", json={"query": "x"}, headers={"x-test-user": "alice"})
    assert r.status_code == 200


def test_websearch_token_is_fenced_and_a_known_scope():
    assert websearch_token_fenced(["websearch"], "/api/chats")
    assert websearch_token_fenced(["websearch"], "/api/search")
    assert not websearch_token_fenced(["websearch"], "/api/v1/websearch")
    assert not websearch_token_fenced(["websearch"], "/api/v1/websearch/fetch")
    assert not websearch_token_fenced(["websearch", "chat"], "/api/chats")
    assert _normalize_scopes("websearch") == ["websearch"]
    assert TOKEN_PROFILES["websearch"] == ["websearch"]
