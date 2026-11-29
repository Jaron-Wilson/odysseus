"""GET /api/history/{sid} pages on request (routes/history_routes.py).

Profiled 2026-11-29: the largest chats' history is 1 to 5 MB, sent whole each
time one is opened. ``?limit=&before=`` returns only a page (the newest first,
then older with ``before=start``); without them the response is the whole
history as before, so older clients see no change.
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.models import ChatMessage
from routes import history_routes


def _history(n):
    out = []
    for i in range(n):
        out.append(ChatMessage(role="user" if i % 2 == 0 else "assistant", content=f"m{i}"))
        if i == 3:      # a compaction summary: kept for the model, never shown
            out.append(ChatMessage(role="system", content="summary", metadata={"hidden": True}))
    return out


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(history_routes, "_verify_session_owner", lambda request, sid: None)
    sess = SimpleNamespace(history=_history(10), model="m", endpoint_url="http://e", name="Chat")

    class Manager:
        def get_session(self, sid):
            if sid != "s1":
                raise KeyError(sid)
            return sess

    app = FastAPI()
    app.include_router(history_routes.setup_history_routes(Manager()))
    return TestClient(app)


def _contents(r):
    return [m["content"] for m in r.json()["history"]]


def test_without_paging_the_whole_visible_history_comes_back_as_before(client):
    r = client.get("/api/history/s1")
    assert r.status_code == 200
    body = r.json()
    assert _contents(r) == [f"m{i}" for i in range(10)]
    assert "start" not in body and "total" not in body and "has_more" not in body
    assert body["model"] == "m" and body["name"] == "Chat"


def test_limit_gives_the_newest_page_and_before_pages_back(client):
    r = client.get("/api/history/s1", params={"limit": 4})
    body = r.json()
    assert _contents(r) == ["m6", "m7", "m8", "m9"]
    assert (body["start"], body["total"], body["has_more"]) == (6, 10, True)

    r = client.get("/api/history/s1", params={"limit": 4, "before": body["start"]})
    body = r.json()
    assert _contents(r) == ["m2", "m3", "m4", "m5"]          # the hidden summary is not counted
    assert (body["start"], body["has_more"]) == (2, True)

    r = client.get("/api/history/s1", params={"limit": 4, "before": body["start"]})
    body = r.json()
    assert _contents(r) == ["m0", "m1"]
    assert (body["start"], body["has_more"]) == (0, False)


def test_paging_is_bounded_and_validated(client):
    r = client.get("/api/history/s1", params={"limit": 50})
    assert _contents(r) == [f"m{i}" for i in range(10)] and r.json()["has_more"] is False
    r = client.get("/api/history/s1", params={"before": 99})
    assert len(_contents(r)) == 10 and r.json()["start"] == 0
    assert client.get("/api/history/s1", params={"limit": 0}).status_code == 422
    assert client.get("/api/history/s1", params={"before": -1}).status_code == 422
    assert client.get("/api/history/nope").status_code == 404
