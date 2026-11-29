"""Boot request sharing (static/js/sharedGet.js) and per-frame stream rendering.

Reported 2026-11-29: a page load made ~87 API calls, many of them the same GET
asked by several modules (notes 4x, agent jobs 4x, auth settings 3x, version
3x). sharedGet.js is the first module the page runs and lets identical plain
GETs to an allowlist share one request; writes drop the shared answers of
their area so nothing read after a change is stale.

The same report found the chat re-rendering the whole reply on every token;
chat.js now draws at most once per animation frame and flushes on every end.
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"


def test_shared_get_is_the_first_module_on_the_page():
    html = (STATIC / "index.html").read_text()
    modules = re.findall(r'<script type="module" src="([^"]+)"', html)
    assert modules[0] == "/static/js/sharedGet.js"
    # The classic inline script no longer fetches /api/version on its own.
    assert "fetch('/api/version')" not in html
    app = (STATIC / "app.js").read_text()
    assert "import './js/sharedGet.js'" in app
    assert "_SHARED_GET" not in app   # one copy of the logic, in sharedGet.js


def test_stream_tokens_render_once_per_frame():
    js = (STATIC / "js" / "chat.js").read_text()
    # The hot token path queues a frame instead of rendering on every token.
    normal = js[js.index("// Normal streaming: coalesced"):][:300]
    assert "_renderStreamSoon()" in normal and "_renderStream()" not in normal
    assert "requestAnimationFrame(() => { _streamFrameId = 0; _flushStreamFrame(); })" in js
    # A direct render (done / stop / error / tool round) flushes what's queued.
    direct = js[js.index("      _renderStream = () => {"):][:200]
    assert "_flushStreamFrame()" in direct and "_renderStreamNow()" in direct
    # The live thinking box is coalesced too, and flushed before its length is read.
    assert "_onStreamFrame('think'" in js
    end = js[js.index("} else if (!hasUnclosedThink && isThinking) {"):][:300]
    assert "_flushStreamFrame()" in end


playwright_api = pytest.importorskip("playwright.sync_api", reason="playwright not installed")


@pytest.fixture(scope="module")
def browser():
    with playwright_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # pragma: no cover - no browser in this env
            pytest.skip(f"chromium unavailable: {e}")
        yield b
        b.close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.hits = []

    def route(r):
        url = r.request.url
        path = url.split("example.test", 1)[-1]
        if path in ("", "/"):
            r.fulfill(body="<!doctype html><html><body></body></html>", content_type="text/html")
        elif path.startswith("/static/"):
            f = STATIC / path[len("/static/"):].split("?", 1)[0]
            r.fulfill(body=f.read_text(), content_type="text/javascript")
        elif path.startswith("/api/"):
            pg.hits.append((r.request.method, path))
            status = 500 if path.startswith("/api/version") else 200
            r.fulfill(status=status, body=json.dumps({"n": len(pg.hits)}), content_type="application/json")
        else:
            r.fulfill(status=404, body="")

    ctx.route("**/*", route)
    pg.goto("https://example.test/")
    pg.evaluate("() => import('/static/js/sharedGet.js').then(m => { window.__sg = m; })")
    yield pg
    ctx.close()


def test_identical_gets_share_one_request(page):
    out = page.evaluate("""async () => {
      const a = fetch('/api/notes'), b = fetch(location.origin + '/api/notes');
      const [ra, rb] = await Promise.all([a, b]);
      const late = await (await fetch('/api/notes', { credentials: 'same-origin' })).json();
      return [await ra.json(), await rb.json(), late];
    }""")
    # Relative and absolute spellings, in flight and moments later: one request.
    assert out[0] == out[1] == out[2]
    assert page.hits == [("GET", "/api/notes")]


def test_writes_drop_their_area_only(page):
    page.evaluate("""async () => {
      await fetch('/api/notes'); await fetch('/api/prefs/theme');
      await fetch('/api/notes/1', { method: 'PUT', body: '{}' });
      await fetch('/api/notes'); await fetch('/api/prefs/theme');
    }""")
    assert page.hits == [("GET", "/api/notes"), ("GET", "/api/prefs/theme"),
                         ("PUT", "/api/notes/1"), ("GET", "/api/notes")]


def test_not_shared_other_paths_queries_errors_and_options(page):
    page.evaluate("""async () => {
      await fetch('/api/whats-new/unseen'); await fetch('/api/whats-new/unseen');
      await fetch('/api/email/list?filter=a'); await fetch('/api/email/list?filter=b');
      await fetch('/api/version'); await fetch('/api/version');
      await fetch('/api/skills', { headers: { 'X-A': '1' } }); await fetch('/api/skills');
    }""")
    assert page.hits == [
        ("GET", "/api/whats-new/unseen"), ("GET", "/api/whats-new/unseen"),
        ("GET", "/api/email/list?filter=a"), ("GET", "/api/email/list?filter=b"),
        ("GET", "/api/version"), ("GET", "/api/version"),   # 500s are never kept
        ("GET", "/api/skills"), ("GET", "/api/skills"),       # custom headers opt out
    ]


def test_answers_expire_after_a_few_seconds(page):
    page.evaluate("""async () => {
      await fetch('/api/memory');
      await new Promise(r => setTimeout(r, window.__sg.SHARED_TTL_MS + 200));
      await fetch('/api/memory');
    }""")
    assert page.hits == [("GET", "/api/memory"), ("GET", "/api/memory")]
