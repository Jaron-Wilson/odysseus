"""Thinking and tools on the fast chat page (/fast).

Reported: on /fast the model's thinking ran into the answer as plain text
(no collapsible block, no muted colour), and with Tools on the agent lacked
tools the full app's Agent mode has ("how long to get from home to X" had no
web search, "check it on my phone" no shell).

Causes:

  * reasoning arrives as {delta, thinking: true} (src/llm_core.py), and the
    page appended every delta to the answer; md.js only knew literal <think>
    tags. The server also kept reasoning out of the saved reply without
    saving it anywhere, so a reopened chat had none.
  * /fast sent mode=agent without the full app's Web search / Shell switches
    (allow_web_search, allow_bash), so the server disabled web_search,
    web_fetch and bash on every /fast turn.
"""
import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FAST_JS = ROOT / "static" / "js" / "fast"


# ── Markdown: every spelling of a thinking block ──────────────────────────

def _md(cases: dict, live: bool = False) -> dict:
    script = textwrap.dedent(
        """
        const md = await import(process.argv[1]);
        const cases = JSON.parse(process.argv[2]);
        const live = process.argv[3] === '1';
        const out = {};
        for (const [k, v] of Object.entries(cases)) out[k] = { html: md.render(v, { live }), plain: md.plain(v) };
        console.log(JSON.stringify(out));
        """
    )
    r = subprocess.run(["node", "--input-type=module", "-e", script, (FAST_JS / "md.js").as_uri(),
                        json.dumps(cases), "1" if live else "0"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_thinking_tags_become_one_collapsed_block():
    out = _md({
        "think_time": '<think time="4.2">plan it</think>\n\nThe answer.',
        "thinking": "<thinking>plan it</thinking>The answer.",
        "thought": "<thought>plan it</thought>The answer.",
        "gemma": "<|channel>thought\nplan it<channel|>The answer.",
        "split": "<think>one</think><think>two</think>The answer.",
    })
    for k, v in out.items():
        assert v["html"].count('<details class="think">') == 1, k
        assert "plan it" in v["html"] or "one" in v["html"], k
        assert v["plain"] == "The answer.", k          # copy leaves the thinking out
    assert "<summary>Thought for 4.2s</summary>" in out["think_time"]["html"]
    assert "<summary>Thoughts</summary>" in out["thinking"]["html"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_unfinished_thinking_is_open_while_streaming():
    out = _md({"open": "<think>still going", "gemma": "<|channel>thought\nstill going"}, live=True)
    for k, v in out.items():
        assert '<details class="think" open><summary>Thinking</summary>' in v["html"], k
        assert v["plain"] == "", k


# ── Server: reasoning is saved with the reply ─────────────────────────────

def test_reasoning_metadata_saves_streamed_thinking():
    from routes.chat_helpers import MAX_SAVED_REASONING, reasoning_metadata
    assert reasoning_metadata("", None, None) is None
    assert reasoning_metadata("  ", {}, {"auto": {"x": 1}}) == {"auto": {"x": 1}}
    assert reasoning_metadata(" hmm ", {"model": "m"}) == {"thinking": "hmm"}
    # An agent reply with tool calls keeps it per round (round_texts) instead.
    assert reasoning_metadata("hmm", {"tool_events": [{"tool": "bash"}]}) is None
    assert len(reasoning_metadata("x" * (MAX_SAVED_REASONING + 50))["thinking"]) == MAX_SAVED_REASONING
    # How long it thought, for "Thought for Ns" when the chat is opened again.
    assert reasoning_metadata("hmm", None, None, seconds=4.23) == {"thinking": "hmm", "thinking_time": "4.2"}


def test_saved_reply_keeps_reasoning_out_of_the_text():
    from routes.chat_helpers import reasoning_metadata, save_assistant_response

    class Sess:
        model = "m"
        def __init__(self):
            self.messages = []
        def add_message(self, m):
            self.messages.append(m)

    class Mgr:
        def save_sessions(self):
            pass

    s = Sess()
    save_assistant_response(s, Mgr(), "sid", "The answer.", {"model": "m"},
                            incognito=True, extra_metadata=reasoning_metadata("let me see", {"model": "m"}))
    m = s.messages[-1]
    assert m.content == "The answer."
    assert m.metadata["thinking"] == "let me see"


def test_chat_stream_collects_reasoning_on_both_paths():
    src = (ROOT / "routes" / "chat_routes.py").read_text(encoding="utf-8")
    assert src.count('_reasoning += data["delta"]') == 2
    assert src.count("extra_metadata=reasoning_metadata(") == 2
    assert src.count("**(reasoning_metadata(_reasoning) or {})") == 2     # a stopped run keeps it too


def test_agent_round_texts_keep_each_rounds_reasoning():
    from src.agent_loop import _with_round_reasoning
    assert _with_round_reasoning("Done.", "") == "Done."
    assert _with_round_reasoning("Done.", " check the file ") == "<think>check the file</think>\n\nDone."
    assert _with_round_reasoning("", "check") == "<think>check</think>"
    # Text that already has its block is left alone.
    assert _with_round_reasoning("<think>a</think>Done.", "a") == "<think>a</think>Done."
    src = (ROOT / "src" / "agent_loop.py").read_text(encoding="utf-8")
    assert _with_round_reasoning("Done.", "x", 3.04) == '<think time="3.0">x</think>\n\nDone.'
    assert "round_texts.append(_with_round_reasoning(cleaned_round, round_reasoning," in src


# ── In the browser ─────────────────────────────────────────────────────────

BROWSER = r"""
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');
const ROOT = process.argv[1];

const sse = (events) => events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join('') + 'data: [DONE]\n\n';
const A = 'chatAAAAAAAA', B = 'chatBBBBBBBB';
const st = { forms: [] };

async function handle(route) {
  const req = route.request();
  const u = new URL(req.url());
  const p = u.pathname;
  const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
  if (p === '/fast') {
    const html = fs.readFileSync(path.join(ROOT, 'static/fast.html'), 'utf8').replace(/\{\{CSP_NONCE\}\}/g, 'n');
    return route.fulfill({ contentType: 'text/html', body: html });
  }
  if (p.startsWith('/static/')) {
    const f = path.join(ROOT, p);
    if (!fs.existsSync(f)) return route.fulfill({ status: 404, body: '' });
    const type = f.endsWith('.js') ? 'text/javascript' : f.endsWith('.css') ? 'text/css' : 'application/octet-stream';
    return route.fulfill({ contentType: type, body: fs.readFileSync(f) });
  }
  if (p === '/api/auth/status') return json({ username: 'u' });
  if (p === '/api/sessions') return json([{ id: A, name: 'A', model: 'm' }, { id: B, name: 'B', model: 'm' }]);
  if (p === '/api/mods/ui') return json({ mods: [] });
  if (p === `/api/history/${A}`) return json({ model: 'm', history: [
    { role: 'user', content: 'hi' },
    { role: 'assistant', content: 'Saved answer.', metadata: { model: 'm', thinking: 'saved reasoning', thinking_time: 3.5 } },
  ] });
  if (p === `/api/history/${B}`) return json({ model: 'm', history: [
    { role: 'user', content: 'look' },
    { role: 'assistant', content: 'Found it.', metadata: { model: 'm', round_texts: ['<think>round one reasoning</think>\n\nLooking.', 'Found it.'],
      tool_events: [{ tool: 'bash', command: 'ls', output: 'a', exit_code: 0, round: 1 }] } },
  ] });
  if (p === '/api/action_approvals') return json({ approvals: [] });
  if (p === '/api/native_plans') return json({ plans: [] });
  if (p.startsWith('/api/chat/resume/') || p.startsWith('/api/chat/stream_status/')) return json({ detail: 'none' }, 404);
  if (p === '/api/session') return json({ id: 'chatNEWNEWNE', name: 'N' });
  if (p === '/api/chat_stream') {
    const body = req.postData() || '';
    const fields = {};
    for (const m of body.matchAll(/name="([^"]+)"\r\n\r\n([^\r]*)/g)) fields[m[1]] = m[2];
    st.forms.push(fields);
    return route.fulfill({ contentType: 'text/event-stream', body: sse([
      { delta: 'Let me work out', thinking: true },
      { delta: ' the route.', thinking: true },
      { delta: 'It takes **20 minutes**.' },
    ]) });
  }
  return json({});
}

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext();
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e)));
  await page.route('**/*', handle);
  const out = {};

  // 1. A live reply whose reasoning is flagged thinking:true.
  await page.goto('http://fast.test/fast');
  await page.fill('#input', 'how long to the lot');
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => document.querySelector('#msgs').innerText.includes('20 minutes'));
  await page.waitForFunction(() => !document.querySelector('.msg.ai.live'));
  const ai = page.locator('.msg.ai').last();
  out.live = {
    blocks: await ai.locator('details.think').count(),
    open: await ai.locator('details.think').first().evaluate((d) => d.open),
    summary: await ai.locator('details.think > summary').first().innerText(),
    inside: await ai.locator('details.think .md').first().textContent(),
    answerOutside: await ai.evaluate((el) => [...el.querySelectorAll('.body > .md > p')].map((p) => p.innerText).join('|')),
    color: await ai.locator('details.think .md').first().evaluate((e) => getComputedStyle(e).color),
    answerColor: await ai.locator('.body > .md > p').last().evaluate((e) => getComputedStyle(e).color),
  };

  // 2. The request: Agent mode with the full app's Web search and Shell switches (on by default).
  out.form1 = st.forms[0];
  // Turned off in the full app: /fast follows.
  await page.evaluate(() => localStorage.setItem('odysseus-toggles', JSON.stringify({ mode: 'agent', web_agent: true, bash_agent: false })));
  await page.fill('#input', 'again');
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => document.querySelectorAll('.msg.ai').length >= 2 && !document.querySelector('.msg.ai.live'));
  out.form2 = st.forms[1];
  // Tools off: plain chat, no tool switches.
  await page.click('#tools-btn');
  await page.fill('#input', 'chat only');
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => document.querySelectorAll('.msg.ai').length >= 3 && !document.querySelector('.msg.ai.live'));
  out.form3 = st.forms[2];

  // 3. Reopened chats: thinking saved in metadata, and per agent round.
  await page.evaluate((c) => { location.hash = `#${c}`; }, A);
  await page.waitForFunction(() => document.querySelector('#msgs').innerText.includes('Saved answer.'));
  out.histA = {
    summary: await page.locator('.msg.ai details.think > summary').first().innerText(),
    open: await page.locator('.msg.ai details.think').first().evaluate((d) => d.open),
    inside: await page.locator('.msg.ai details.think .md').first().textContent(),
  };
  await page.evaluate((c) => { location.hash = `#${c}`; }, B);
  await page.waitForFunction(() => document.querySelector('#msgs').innerText.includes('Found it.'));
  out.histB = {
    blocks: await page.locator('.msg.ai details.think').count(),
    inside: await page.locator('.msg.ai details.think .md').first().textContent(),
  };
  out.errors = errors;
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _playwright_ok() -> bool:
    if shutil.which("node") is None:
        return False
    r = subprocess.run(["node", "-e", "require('playwright').chromium.launch().then((b) => b.close())"],
                       capture_output=True, text=True, timeout=60, cwd=ROOT)
    return r.returncode == 0


@pytest.mark.skipif(not _playwright_ok(), reason="Node Playwright or its Chromium not available")
def test_fast_page_thinking_and_tool_switches_in_the_browser():
    r = subprocess.run(["node", "-e", BROWSER, str(ROOT)], capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert r.returncode == 0, r.stderr + r.stdout
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["errors"] == []
    live = out["live"]
    assert live["blocks"] == 1 and live["open"] is False
    assert live["summary"].startswith("Thought for ") and live["summary"].endswith("s")
    assert "Let me work out the route." in live["inside"]
    assert "20 minutes" in live["answerOutside"] and "Let me work out" not in live["answerOutside"]
    assert live["color"] != live["answerColor"]                         # muted
    f1, f2, f3 = out["form1"], out["form2"], out["form3"]
    assert f1["mode"] == "agent" and f1.get("allow_web_search") == "true" and f1.get("allow_bash") == "true"
    assert f2["mode"] == "agent" and f2.get("allow_web_search") == "true" and "allow_bash" not in f2
    assert f3["mode"] == "chat" and "allow_web_search" not in f3 and "allow_bash" not in f3
    assert out["histA"]["summary"] == "Thought for 3.5s" and out["histA"]["open"] is False
    assert "saved reasoning" in out["histA"]["inside"]
    assert out["histB"]["blocks"] == 1 and "round one reasoning" in out["histB"]["inside"]
