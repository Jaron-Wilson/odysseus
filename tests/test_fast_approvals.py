"""Held tool approvals, plans and ask_user on the fast chat page (/fast).

Reported: on /fast a Gmail call ("Mark as read 4 emails in INBOX") streamed
"Waiting for your approval: ... Approve or deny it below." but no card
appeared, and typing "yes" sent a new message that approved nothing.

What matters:

  * a tool event with `action_approval_id` (src/agent_loop.py) draws an
    Approve / Deny card under the step, live and from saved history, and so
    does `native_plan_id` (propose_plan);
  * opening a chat shows its still-waiting approvals and plans
    (GET /api/action_approvals?chat=, /api/native_plans?chat=) even when the
    drawn messages do not carry them, so a refresh does not lose the card;
  * Approve / Deny POST to the same routes as the full app's cards, and the
    page then attaches to the continuation the server starts
    (GET /api/chat/resume/<id>), or draws the chat again once it is done;
  * a plain "yes" / "no" (or "approve" / "deny") typed while exactly one
    request waits in the chat is the button, not a message;
  * ask_user's options are buttons that send the pick as the next message;
  * the server's "[Google change approved · ...]" message shows as a short note.

The browser part drives the real page in headless Chromium (Node Playwright
from node_modules) against an API stub; it is skipped when that is missing.
"""
import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FAST_JS = ROOT / "static" / "js" / "fast"
CARDS = FAST_JS / "cards.js"


def test_cards_use_the_same_routes_as_the_full_app():
    src = CARDS.read_text(encoding="utf-8")
    assert "'/api/action_approvals'" in src and "'/api/native_plans'" in src
    assert "/${verb}`" in src and "{ note }" in src
    # Same safety as actionApprovalCard.js: only https Google links are linked.
    assert r"google\.com" in src
    app = (FAST_JS / "app.js").read_text(encoding="utf-8")
    assert "import * as Cards from './cards.js'" in app
    assert "Cards.cardsFor(ev)" in app and "case 'ask_user'" in app
    assert "Cards.missingPending" in app and "/api/chat/stream_status/" in app


def test_routes_the_cards_call_exist():
    aa = (ROOT / "routes" / "action_approvals_routes.py").read_text(encoding="utf-8")
    np = (ROOT / "routes" / "native_plans_routes.py").read_text(encoding="utf-8")
    for r in ('"/api/action_approvals"', '"/api/action_approvals/{aid}"',
              '"/api/action_approvals/{aid}/approve"', '"/api/action_approvals/{aid}/deny"'):
        assert r in aa
    for r in ('"/api/native_plans"', '"/api/native_plans/{plan_id}"',
              '"/api/native_plans/{plan_id}/approve"', '"/api/native_plans/{plan_id}/deny"'):
        assert r in np
    assert '"resuming": resuming' in aa and '"resuming": resuming' in np
    loop = (ROOT / "src" / "agent_loop.py").read_text(encoding="utf-8")
    assert 'tool_output_data["action_approval_id"]' in loop and 'tool_event["action_approval_id"]' in loop
    assert 'tool_output_data["native_plan_id"]' in loop and 'tool_event["native_plan_id"]' in loop


def _node(script: str, *args: str) -> str:
    r = subprocess.run(["node", "--input-type=module", "-e", textwrap.dedent(script), *args],
                       capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_typed_answer_is_strict():
    out = json.loads(_node(
        """
        const c = await import(process.argv[1]);
        const words = ['yes', 'Yes.', 'approve', 'Approve it!', 'no', 'NO', 'deny', 'deny it.',
                       'yes please', 'no thanks', 'ok', 'y', 'sure', 'yes, but change the subject', ''];
        console.log(JSON.stringify(Object.fromEntries(words.map((w) => [w, c.typedAnswer(w)]))));
        """, CARDS.as_uri()))
    for w in ("yes", "Yes.", "approve", "Approve it!"):
        assert out[w] == "approve", w
    for w in ("no", "NO", "deny", "deny it."):
        assert out[w] == "deny", w
    for w in ("yes please", "no thanks", "ok", "y", "sure", "yes, but change the subject", ""):
        assert out[w] is None, w


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_ask_from_saved_event():
    out = json.loads(_node(
        """
        const c = await import(process.argv[1]);
        const q = { question: 'Which?', options: [{ label: 'A' }, { label: 'B' }] };
        console.log(JSON.stringify([
          c.askFromEvent({ tool: 'ask_user', command: JSON.stringify(q) }),
          c.askFromEvent({ tool: 'ask_user', command: 'not json' }),
          c.askFromEvent({ tool: 'bash', command: JSON.stringify(q) }),
        ]));
        """, CARDS.as_uri()))
    assert out[0]["options"][1]["label"] == "B"
    assert out[1] is None and out[2] is None


# ── In the browser ─────────────────────────────────────────────────────────

BROWSER = r"""
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');
const ROOT = process.argv[1];

const sse = (events) => events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join('') + 'data: [DONE]\n\n';
const A = 'chatAAAAAAAA', B = 'chatBBBBBBBB', C = 'chatCCCCCCCC';
const TITLE = 'Mark as read 4 emails in INBOX';
const view = (over) => ({ id: 'aa1', kind: 'google_write', status: 'pending', source: 'chat', chat_session_id: A,
  title: TITLE, details: [['Account', 'me@example.com'], ['Emails', '4']], body: '', target: {}, expires_in: 1700, ...over });
const plan = (over) => ({ id: 'np1', status: 'pending', title: 'Tidy the inbox', content: '# Plan\n\n- [ ] archive\n- [ ] label',
  chat_session_id: B, revision: 1, tasks_total: 2, file_exists: true, name: 'Tidy the inbox', ...over });

const st = { approved: false, denied: false, posts: [], streams: [], resumed: 0, histB: 0 };

function historyA() {
  const h = [
    { role: 'user', content: 'mark my inbox read' },
    { role: 'assistant', content: `Waiting for your approval: **${TITLE}**. Approve or deny it below.`,
      metadata: { model: 'm', round_texts: [''], tool_events: [
        { tool: 'gmail', label: 'Gmail', command: '{"action":"mark_read"}', output: 'Held for approval', exit_code: 0, round: 1, action_approval_id: 'aa1' }] } },
  ];
  if (st.approved) {
    h.push({ role: 'user', content: `[Google change approved · ${TITLE}]\n\nThe user approved it. <result>ok</result>`, metadata: { source: 'action_approved' } });
    h.push({ role: 'assistant', content: 'Done, all 4 are read.', metadata: { model: 'm' } });
  }
  return h;
}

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
  if (req.method() === 'POST') st.posts.push({ path: p, body: req.postData() || '' });
  if (p === '/api/auth/status') return json({ username: 'u' });
  if (p === '/api/sessions') return json([{ id: A, name: 'A', model: 'm' }, { id: B, name: 'B', model: 'm' }, { id: C, name: 'C', model: 'm' }]);
  if (p === '/api/mods/ui') return json({ mods: [] });
  if (p === `/api/history/${A}`) return json({ history: historyA(), model: 'm', endpoint_url: '' });
  if (p === `/api/history/${C}`) return json({ history: [{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'Waiting for your approval.' }], model: 'm' });
  if (p === `/api/history/${B}`) {
    st.histB++;
    return json({ history: [
      { role: 'user', content: 'plan it' },
      { role: 'assistant', content: 'Plan proposed: **Tidy the inbox**.', metadata: { round_texts: [''], tool_events: [
        { tool: 'propose_plan', command: '{}', output: 'Plan saved', exit_code: 0, round: 1, native_plan_id: 'np1' }] } },
    ], model: 'm' });
  }
  if (p === '/api/action_approvals') {
    const chat = u.searchParams.get('chat');
    if (chat === A) return json({ approvals: [view({ status: st.approved ? 'approved' : 'pending' })] });
    if (chat === C) return json({ approvals: [view({ id: 'aa3', chat_session_id: C, title: 'Send the draft' }), view({ id: 'aa4', status: 'denied', chat_session_id: C })] });
    return json({ approvals: [] });
  }
  if (p === '/api/native_plans') return json({ plans: [] });
  if (p === '/api/action_approvals/aa1') return json(view({ status: st.approved ? 'approved' : 'pending', result: st.approved ? { exit_code: 0, output: 'ok' } : null }));
  if (p === '/api/action_approvals/aa3') return json(view({ id: 'aa3', chat_session_id: C, title: 'Send the draft' }));
  if (p === '/api/action_approvals/aa1/approve') {
    st.approved = true;
    return json({ ...view({ status: 'approved', result: { exit_code: 0, output: 'ok' } }), resuming: true });
  }
  if (p === `/api/chat/resume/${A}`) {
    st.resumed++;
    return route.fulfill({ contentType: 'text/event-stream', body: sse([{ delta: 'Done, all 4 are read.' }]) });
  }
  if (p.startsWith('/api/chat/resume/')) return json({ detail: 'none' }, 404);
  if (p.startsWith('/api/chat/stream_status/')) return json({ detail: 'none' }, 404);
  if (p === '/api/native_plans/np1') return json(plan({ status: st.denied ? 'denied' : 'pending', deny_note: st.denied ? 'smaller' : '' }));
  if (p === '/api/native_plans/np1/deny') {
    st.denied = true;
    return json({ ...plan({ status: 'denied', deny_note: JSON.parse(req.postData() || '{}').note }), resuming: false });
  }
  if (p === '/api/session') return json({ id: B, name: 'B' });
  if (p === '/api/chat_stream') {
    const msg = (req.postData() || '').match(/name="message"\r\n\r\n([^\r]*)/);
    const text = msg ? msg[1] : '';
    st.streams.push(text);
    if (text === 'plan it') {
      return route.fulfill({ contentType: 'text/event-stream', body: sse([
        { type: 'tool_start', tool: 'propose_plan', command: '{}' },
        { type: 'tool_output', tool: 'propose_plan', output: 'Plan saved', exit_code: 0, native_plan_id: 'np1' },
        { delta: 'Plan proposed: **Tidy the inbox**. Approve, deny or edit it below.' },
      ]) });
    }
    if (text === 'ask me') {
      return route.fulfill({ contentType: 'text/event-stream', body: sse([
        { delta: 'Which colour?' },
        { type: 'ask_user', data: { question: 'Which colour?', options: [{ label: 'Red' }, { label: 'Blue', description: 'the calm one' }] } },
      ]) });
    }
    return route.fulfill({ contentType: 'text/event-stream', body: sse([{ delta: `You said ${text}` }]) });
  }
  return json({});
}

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e)));
  await page.route('**/*', handle);
  const out = {};

  // 1. A saved held call: its card, then "yes" approves it and the continuation shows.
  await page.goto(`http://fast.test/fast#${A}`);
  await page.waitForSelector('.fcard[data-kind="approval"][data-status="pending"]');
  out.cardsA = await page.locator('.fcard').count();
  out.cardTitle = await page.locator('.fcard .fc-title').first().innerText();
  out.cardUnderTool = await page.evaluate(() => { const c = document.querySelector('.fcard'); return !!(c.previousElementSibling && c.previousElementSibling.matches('details.tool')); });
  await page.fill('#input', 'yes');
  await page.keyboard.press('Enter');
  await page.waitForSelector('.msg.note');
  await page.waitForFunction(() => document.querySelector('#msgs').innerText.includes('Done, all 4 are read.'));
  out.afterApprove = {
    posts: st.posts.map((x) => x.path), streams: st.streams.slice(), resumed: st.resumed,
    note: await page.locator('.msg.note').innerText(),
    badge: await page.locator('.fcard .fc-badge').first().innerText(),
    userBubbles: await page.locator('.msg.user').count(),
  };

  // 2. A chat whose drawn messages lack the card: the waiting one is added from the list.
  await page.evaluate((c) => { location.hash = `#${c}`; }, C);
  await page.waitForSelector('.cards-tail .fcard[data-approval-id="aa3"]');
  out.missing = {
    tail: await page.locator('.cards-tail .fcard').count(),
    deniedShown: await page.locator('.fcard[data-approval-id="aa4"]').count(),
  };
  // Two waiting would be ambiguous; with one, "no thanks" is still a message.
  st.posts.length = 0;

  // 3. A live plan: card under the step; Deny with a note.
  await page.click('#new-chat');
  await page.fill('#input', 'plan it');
  await page.keyboard.press('Enter');
  await page.waitForSelector('.fcard[data-kind="plan"] [data-fc="approve"]');
  out.planBody = await page.locator('.fcard[data-kind="plan"] .fc-plan').innerHTML();
  await page.click('.fcard[data-kind="plan"] [data-fc="deny"]');
  await page.fill('.fcard[data-kind="plan"] .fc-why', 'smaller');
  await page.click('.fcard[data-kind="plan"] [data-fc="confirm-deny"]');
  await page.waitForSelector('.fcard[data-kind="plan"][data-status="denied"]');
  out.deny = st.posts.find((x) => x.path === '/api/native_plans/np1/deny');
  // No continuation (resuming false): the chat is drawn again from the server.
  for (let i = 0; i < 50 && !st.histB; i++) await page.waitForTimeout(100);
  await page.waitForSelector('.fcard[data-kind="plan"][data-status="denied"]');
  out.histB = st.histB;

  // 4. ask_user: options as buttons; a pick is the next message.
  await page.fill('#input', 'ask me');
  await page.keyboard.press('Enter');
  await page.waitForSelector('.fask-o');
  out.options = await page.locator('.fask-o').allInnerTexts();
  await page.click('.fask-o[data-label="Blue"]');
  await page.waitForFunction(() => document.querySelector('#msgs').innerText.includes('You said Blue'));
  out.streams = st.streams.slice();
  out.askGone = await page.locator('.fask').count();

  // 5. "yes" with nothing waiting is a plain message.
  await page.fill('#input', 'yes');
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => document.querySelector('#msgs').innerText.includes('You said yes'));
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
def test_fast_page_approvals_in_the_browser():
    r = subprocess.run(["node", "-e", BROWSER, str(ROOT)], capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert r.returncode == 0, r.stderr + r.stdout
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["errors"] == []
    # 1. The saved held call has one card, right under its tool step.
    assert out["cardsA"] == 1 and out["cardTitle"] == "Mark as read 4 emails in INBOX" and out["cardUnderTool"]
    a = out["afterApprove"]
    assert "/api/action_approvals/aa1/approve" in a["posts"]
    assert "/api/chat_stream" not in a["posts"] and a["streams"] == []    # "yes" was not sent as a message
    assert a["resumed"] >= 1 and a["badge"] == "Approved"
    assert a["note"].startswith("Google change approved · Mark as read")
    assert a["userBubbles"] == 1                                          # the long approval prompt is a note, not a bubble
    # 2. Still-waiting requests the messages lack are added; answered ones are not.
    assert out["missing"] == {"tail": 1, "deniedShown": 0}
    # 3. Plans: rendered Markdown, Deny sends the note.
    assert "<h2>Plan</h2>" in out["planBody"] and "archive</li>" in out["planBody"]
    assert out["deny"] and json.loads(out["deny"]["body"]) == {"note": "smaller"}
    assert out["histB"] >= 1
    # 4. ask_user.
    assert out["options"][0] == "Red" and out["options"][1].startswith("Blue")
    assert out["streams"][-1] == "Blue" and out["askGone"] == 0
