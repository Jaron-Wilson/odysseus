"""The fast chat page (/fast: static/fast.html, static/js/fast/).

What matters:

  * the route exists and serves fast.html with the CSP nonce and versioned
    script URLs, like index.html, plus the mod stylesheet links;
  * the page stays small: under 100 KB of JS and CSS (gzip) on load, with no
    framework and no build step;
  * mod frames are built by the shared modPanel.js (same sandbox flags and
    referrer policy as the full app), not a copy;
  * the Markdown renderer escapes HTML, only links safe URLs, and shows
    <think> blocks and tool-call markup the way the full app does.

The browser behaviour (streaming, refresh keeping the chat, mod frames,
odysseus:open) was checked in headless Chromium against an API stub; see
the PR.
"""
import gzip
import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
FAST_JS = STATIC / "js" / "fast"


def _imports(path: Path, seen: set) -> None:
    if path in seen:
        return
    seen.add(path)
    src = path.read_text(encoding="utf-8")
    for spec in re.findall(r"""^\s*import\s[^'";]*?from\s*['"](\.[^'"]+)['"]|^\s*import\s*['"](\.[^'"]+)['"]""", src, re.M):
        s = spec[0] or spec[1]
        _imports((path.parent / s).resolve(), seen)


def test_route_serves_fast_html_with_nonce_and_versions():
    app_src = (ROOT / "app.py").read_text(encoding="utf-8")
    m = re.search(r'@app\.get\("/fast"\)\nasync def serve_fast\(request: Request\):\n(.*?)\n\n', app_src, re.S)
    assert m, "the /fast route is missing"
    body = m.group(1)
    assert "static/fast.html" in body
    assert "{{CSP_NONCE}}" in body and "stamp_html" in body and "with_links" in body
    html = (STATIC / "fast.html").read_text(encoding="utf-8")
    assert 'nonce="{{CSP_NONCE}}"' in html
    assert 'src="/static/js/fast/app.js"' in html and 'href="/static/css/fast.css"' in html
    # No service worker of its own (the site-wide /sw.js already leaves /fast to the network).
    assert "serviceWorker" not in html
    assert not any("serviceWorker" in p.read_text(encoding="utf-8") for p in FAST_JS.glob("*.js"))


def test_full_app_links_to_fast():
    assert 'href="/fast"' in (STATIC / "index.html").read_text(encoding="utf-8")


def test_load_budget_under_100kb_gzip():
    seen: set = set()
    _imports(FAST_JS / "app.js", seen)
    files = sorted(seen) + [STATIC / "css" / "fast.css"]
    total = sum(len(gzip.compress(p.read_bytes(), 6)) for p in files)
    assert total < 100 * 1024, f"{total} bytes gzip: {[p.name for p in files]}"
    # It must not pull in the full app's heavy modules.
    names = {p.name for p in seen}
    assert not names & {"chat.js", "sessions.js", "ui.js", "markdown.js", "toolPages.js", "shell.js"}, names


def test_mod_frames_come_from_modpanel():
    mods = (FAST_JS / "mods.js").read_text(encoding="utf-8")
    assert "from '../modPanel.js'" in mods
    panel = (STATIC / "js" / "modPanel.js").read_text(encoding="utf-8")
    assert "allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox allow-downloads allow-modals" in panel
    assert 'referrerpolicy="no-referrer"' in panel and 'class="mod-frame"' in panel
    # odysseus:open only from a mod frame (opaque origin), like modLinks.js.
    assert "odysseus:open" in mods and "ev.origin !== 'null'" in mods
    assert "odysseus:style-changed" in mods


def _render(cases: dict) -> dict:
    script = textwrap.dedent(
        """
        const md = await import(process.argv[1]);
        const cases = JSON.parse(process.argv[2]);
        const out = {};
        for (const [k, v] of Object.entries(cases)) out[k] = md.render(v);
        out.__plain = md.plain('<think>secret</think>Answer [TOOL_CALL]x[/TOOL_CALL]');
        console.log(JSON.stringify(out));
        """
    )
    r = subprocess.run(["node", "--input-type=module", "-e", script, (FAST_JS / "md.js").as_uri(), json.dumps(cases)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_markdown_is_safe_and_complete():
    out = _render({
        "xss": '<img src=x onerror=alert(1)> **b** [x](javascript:alert(1)) [ok](https://a.b/c)',
        "code": "```python\nprint('<hi>')\n```",
        "open_fence": "text\n```js\nlet a = 1",
        "think": "<think>hmm</think>Answer",
        "live_think": "<think>still going",
        "table": "| a | b |\n|---|---|\n| 1 | 2 |",
        "list": "- one\n- two\n\n1. x\n2. y",
        "tool_markup": "Before <tool_call>{\"x\":1}</tool_call> after",
    })
    assert "<img" not in out["xss"] and "&lt;img" in out["xss"]
    assert 'href="javascript' not in out["xss"]
    assert 'href="https://a.b/c"' in out["xss"] and "<strong>b</strong>" in out["xss"]
    assert 'class="language-python"' in out["code"] and "&lt;hi&gt;" in out["code"]
    assert 'class="language-js"' in out["open_fence"]
    assert '<details class="think">' in out["think"] and "Answer" in out["think"]
    assert "<table>" in out["table"] and "<td>2</td>" in out["table"]
    assert "<ul>" in out["list"] and "<ol>" in out["list"]
    assert "tool_call" not in out["tool_markup"] and "after" in out["tool_markup"]
    assert out["__plain"] == "Answer"
