// static/js/fast/app.js
//
// The fast chat page (/fast): a light, Gemini-style chat on the same server,
// cookie and APIs as the full app. Plain ES modules, no framework, no build.
//
// On load it makes four calls: /api/auth/status, /api/sessions, /api/mods/ui
// and, when the address names a chat, /api/history/<id>. The model list
// (/api/models) waits until the model picker is opened. A chat is in the
// address (#<chat id>, the same as the full app) and a mod as #mod/<id>/<tab>,
// so a refresh shows the same thing.
//
// A turn that waits on the user (a held Google write, a propose_plan plan,
// an ask_user question) gets its card from cards.js; answering one attaches
// to the run the server starts with the answer.

import { api, chatStream, readSSE, resumeStream, uploadFiles, HttpError } from './api.js';
import { render, plain, esc } from './md.js';
import * as Mods from './mods.js';
import * as Cards from './cards.js';
import * as Files from './files.js';
import { parseHash } from '../modLinksCore.js';
import * as Loc from '../deviceLocation.js';

const $ = (id) => document.getElementById(id);
const app = $('app');
const msgsEl = $('msgs');
const scrollEl = $('scroll');
const input = $('input');

const AUTO = { model: 'auto', url: 'odysseus://auto', endpoint_id: '', label: 'Auto' };
const AUTO_NAMES = { auto: 'Auto', 'auto:fast': 'Auto (fast)', 'auto:hard': 'Auto (hard)', 'auto:remote': 'Auto (remote)' };
const PAGE = 30;              // messages drawn at a time (newest first; "Show earlier" for more)
const TOUCH = matchMedia('(pointer: coarse)').matches;

const S = {
  me: '',
  sessions: [],
  sessionsAt: 0,
  cur: null,                  // the open chat's id (null: a new chat)
  hist: [],                   // its whole history, as /api/history gives it
  shownFrom: 0,               // index in hist of the first message drawn
  model: { ...AUTO },         // the open chat's model, or the new chat's pick
  models: null,               // /api/models, once fetched
  tools: localStorage.getItem('fast-tools') !== '0',
  live: null,                 // {sid, ctrl, view} while a reply streams in
  files: [],                  // documents waiting to go with the next message (./files.js)
};

// ── Small helpers ────────────────────────────────────────────────────────

const modelName = (id) => AUTO_NAMES[String(id || '').toLowerCase()] || String(id || '').split('/').pop() || 'Model';

let toastT = null;
function toast(msg, ms = 3500) {
  const t = $('toast');
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastT);
  toastT = setTimeout(() => { t.hidden = true; }, ms);
}

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (_) { /* not a secure context */ }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.cssText = 'position:fixed;opacity:0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (_) { /* refused */ }
  ta.remove();
  return ok;
}

const nearBottom = () => scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight < 120;
const toBottom = () => { scrollEl.scrollTop = scrollEl.scrollHeight; };

let hljsP = null;
function highlight(root) {
  const blocks = root.querySelectorAll('pre code[class*="language-"]:not([data-hl])');
  if (!blocks.length) return;
  hljsP = hljsP || new Promise((ok, bad) => {
    if (window.hljs) return ok(window.hljs);
    const s = document.createElement('script');
    s.src = '/static/lib/highlight.min.js';
    s.onload = () => ok(window.hljs);
    s.onerror = bad;
    document.head.appendChild(s);
  });
  hljsP.then((hljs) => {
    for (const b of blocks) {
      b.dataset.hl = '1';
      const lang = (b.className.match(/language-([\w+#.-]+)/) || [])[1];
      if (lang && hljs.getLanguage(lang)) { try { hljs.highlightElement(b); } catch (_) { /* odd input */ } }
    }
  }).catch(() => { hljsP = null; });
}

const ICON = {
  boat: '<svg viewBox="0 0 32 32"><path d="M16 4L16 22L6 22Z" fill="currentColor"/><path d="M16 8L16 22L24 22Z" fill="currentColor" opacity="0.6"/><path d="M4 24Q10 20 16 24Q22 28 28 24" stroke="currentColor" stroke-width="2.5" fill="none" stroke-linecap="round"/></svg>',
  copy: '<svg viewBox="0 0 24 24"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
  retry: '<svg viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>',
};

// ── Messages ─────────────────────────────────────────────────────────────

function userEl(text, atts) {
  const el = document.createElement('div');
  el.className = 'msg user';
  if (atts && atts.length) {
    const a = document.createElement('div');
    a.className = 'fchips';
    for (const f of atts) a.appendChild(Files.chip(f));
    el.appendChild(a);
  }
  if (text) {
    const b = document.createElement('div');
    b.className = 'bubble';
    b.textContent = text;
    el.appendChild(b);
  }
  return el;
}

/** The documents a stored user message carried (its metadata, as the server saved it). */
const attsOf = (m) => {
  const a = m && m.metadata && m.metadata.attachments;
  return Array.isArray(a) ? a.filter((x) => x && x.id) : [];
};

function contentText(c) {
  if (Array.isArray(c)) return c.map((p) => (typeof p === 'string' ? p : (p && p.type === 'text' ? p.text : ''))).filter(Boolean).join('\n');
  return String(c ?? '');
}

function aiEl(label) {
  const el = document.createElement('div');
  el.className = 'msg ai';
  el.innerHTML = `<div class="av">${ICON.boat}</div><div class="col"><div class="meta"></div><div class="body"></div>`
    + `<div class="acts"><button type="button" data-act="copy" title="Copy" aria-label="Copy">${ICON.copy}</button>`
    + `<button type="button" data-act="retry" title="Retry" aria-label="Retry">${ICON.retry}</button></div></div>`;
  el.querySelector('.meta').textContent = label || '';
  return el;
}

/** A collapsible tool call, like the full app's (running / ok / fail). */
function toolEl(ev, state) {
  const d = document.createElement('details');
  d.className = `tool ${state}`;
  d.dataset.tool = ev.tool || '';
  d.innerHTML = '<summary><span class="tool-st"></span><span class="tool-name"></span><code class="tool-cmd"></code></summary><div class="tool-body"></div>';
  fillTool(d, ev, state);
  return d;
}

function fillTool(d, ev, state) {
  d.className = `tool ${state}`;
  d.querySelector('.tool-name').textContent = ev.label || ev.tool || 'tool';
  const cmd = String(ev.command || '');
  d.querySelector('.tool-cmd').textContent = cmd.split('\n')[0].slice(0, 200);
  let html = '';
  if (cmd) html += `<div class="lbl">Input</div><pre>${esc(cmd)}</pre>`;
  const out = typeof ev.output === 'string' ? ev.output : (ev.output != null ? JSON.stringify(ev.output, null, 2) : '');
  if (out.trim()) html += `<div class="lbl">Output</div><pre>${esc(out.length > 60000 ? out.slice(0, 60000) + '\n…' : out)}</pre>`;
  if (ev.diff && ev.diff.text) html += `<div class="lbl">Changes</div><pre>${esc(ev.diff.text)}</pre>`;
  if (state === 'running' && !html) html = '<div class="lbl">Running</div>';
  d.querySelector('.tool-body').innerHTML = html;
}

const toolState = (ev) => (ev.exit_code === 0 || ev.exit_code == null ? 'ok' : 'fail');

function mdEl(text, live = false) {
  const div = document.createElement('div');
  div.className = 'md';
  div.innerHTML = render(text, { live });
  return div;
}

/** An assistant message from history: its steps (text and tool calls) in order.
 *  `last`: the chat's newest message (an unanswered ask_user question gets its buttons). */
function aiFromHistory(m, last = false) {
  const meta = m.metadata || {};
  const label = modelName(meta.actual_model || meta.model || '');
  const el = aiEl(label);
  const body = el.querySelector('.body');
  const content = contentText(m.content);
  // The server keeps a reply's reasoning out of its text, in metadata.thinking
  // (routes/chat_helpers.py save_assistant_response); shown as the Thinking block.
  const thought = typeof meta.thinking === 'string' && meta.thinking.trim()
    ? `<think${meta.thinking_time ? ` time="${esc(String(meta.thinking_time))}"` : ''}>${meta.thinking}</think>\n\n` : '';
  if (Array.isArray(meta.tool_events) && meta.tool_events.length) {
    const rounds = (Array.isArray(meta.round_texts) ? meta.round_texts : []).slice();
    if (thought && !rounds.some((r) => /<think/i.test(String(r || '')))) rounds[0] = thought + String(rounds[0] || '');
    const byRound = {};
    for (const ev of meta.tool_events) (byRound[ev.round || 1] = byRound[ev.round || 1] || []).push(ev);
    const max = Math.max(rounds.length, ...Object.keys(byRound).map(Number));
    let any = false;
    for (let r = 0; r < max; r++) {
      const txt = String(rounds[r] || '');
      if (txt.trim()) { body.appendChild(mdEl(txt)); any = true; }
      for (const ev of byRound[r + 1] || []) {
        body.appendChild(toolEl(ev, toolState(ev)));
        // A held call or a plan: its Approve / Deny card under the step.
        for (const c of Cards.cardsFor(ev)) body.appendChild(c);
      }
    }
    if (!any && (content.trim() || thought)) body.appendChild(mdEl(thought + content));
    const aq = last && meta.tool_events.map(Cards.askFromEvent).filter(Boolean).pop();
    const ask = aq && Cards.askCard(aq);
    if (ask) body.appendChild(ask);
  } else {
    body.appendChild(mdEl(thought + content));
  }
  if (meta.cancelled) body.insertAdjacentHTML('beforeend', '<div class="muted" style="font-size:13px">Stopped</div>');
  el._raw = content;
  return el;
}

// The message the server posts when an approval or a plan is answered
// (src/screen_control_resume.py start_turn): shown as its first line only.
const ANSWER_SOURCES = new Set(['action_approved', 'action_denied', 'native_plan_approved', 'native_plan_denied']);
const ANSWER_RE = /^\[((?:Google change|OpenCode chat|Plan) (?:approved|denied) · [^\]\n]*)\]/;

function answerNote(text) {
  const el = document.createElement('div');
  el.className = 'msg note';
  el.textContent = text;
  return el;
}

function msgEl(m, last = false) {
  if (m.role === 'user') {
    const text = contentText(m.content);
    const src = (m.metadata || {}).source;
    const hit = ANSWER_RE.exec(text);
    if (hit && (ANSWER_SOURCES.has(src) || !src)) return answerNote(hit[1]);
    return userEl(text.replace(/\s*\[\d+ attachment\(s\)\]$/, ''), attsOf(m));
  }
  if (m.role === 'assistant') return aiFromHistory(m, last);
  return null;
}

function markLast() {
  msgsEl.querySelectorAll('.msg.ai.last').forEach((e) => e.classList.remove('last'));
  const all = msgsEl.querySelectorAll('.msg.ai');
  if (all.length) all[all.length - 1].classList.add('last');
  msgsEl.querySelectorAll('.msg.ai [data-act="retry"]').forEach((b) => { b.hidden = !b.closest('.msg').classList.contains('last'); });
}

function drawHistory() {
  msgsEl.innerHTML = '';
  S.shownFrom = Math.max(0, S.hist.length - PAGE);
  const frag = document.createDocumentFragment();
  for (let i = S.shownFrom; i < S.hist.length; i++) {
    const e = msgEl(S.hist[i], i === S.hist.length - 1);
    if (e) frag.appendChild(e);
  }
  if (S.shownFrom > 0) frag.prepend(moreBtn());
  msgsEl.appendChild(frag);
  markLast();
  highlight(msgsEl);
  toBottom();
}

function moreBtn() {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'more';
  b.textContent = `Show earlier messages (${S.shownFrom})`;
  b.addEventListener('click', () => {
    const from = Math.max(0, S.shownFrom - PAGE);
    const frag = document.createDocumentFragment();
    for (let i = from; i < S.shownFrom; i++) { const e = msgEl(S.hist[i]); if (e) frag.appendChild(e); }
    S.shownFrom = from;
    const h0 = scrollEl.scrollHeight;
    b.replaceWith(frag);
    if (from > 0) msgsEl.prepend(moreBtn());
    scrollEl.scrollTop += scrollEl.scrollHeight - h0;
    highlight(msgsEl);
  });
  return b;
}

// ── A reply streaming in ─────────────────────────────────────────────────

class LiveReply {
  constructor(label) {
    this.el = aiEl(label);
    this.el.classList.add('live');
    this.body = this.el.querySelector('.body');
    this.meta = this.el.querySelector('.meta');
    this.body.innerHTML = '<div class="typing"><i></i><i></i><i></i></div>';
    this.started = false;
    this.raw = '';
    this.seg = null;
    this.segText = '';
    this.frame = 0;
    this.el._raw = '';
    this.thinkAt = 0;           // when the open thinking block started (0: none open)
  }
  _start() { if (!this.started) { this.started = true; this.body.innerHTML = ''; } }
  _paint() {
    this.frame = 0;
    if (!this.seg) return;
    const stick = nearBottom();
    this.seg.innerHTML = render(this.segText, { live: true });
    if (stick) toBottom();
  }
  /** Text from the model. `thinking`: a reasoning token (the server flags
   *  them {delta, thinking: true}, src/llm_core.py); they go in a <think>
   *  block, so they show as the collapsible Thinking section, not the answer. */
  delta(s, thinking = false) {
    this._start();
    if (!this.seg) { this.seg = document.createElement('div'); this.seg.className = 'md'; this.segText = ''; this.body.appendChild(this.seg); }
    let add = s;
    if (thinking && !this.thinkAt) { this.thinkAt = Date.now(); add = '<think>' + add; }
    else if (!thinking && this.thinkAt) { this._closeThink(); }
    this.segText += add;
    this.raw += add;
    this.el._raw = this.raw;
    if (!this.frame) this.frame = requestAnimationFrame(() => this._paint());
  }
  /** End the open thinking block: "Thought for Ns", collapsed. */
  _closeThink() {
    if (!this.thinkAt) return;
    const secs = ((Date.now() - this.thinkAt) / 1000).toFixed(1);
    this.thinkAt = 0;
    const tag = `<think time="${secs}">`;
    const swap = (t) => { const i = t.lastIndexOf('<think>'); return i < 0 ? t : t.slice(0, i) + tag + t.slice(i + 7); };
    this.segText = swap(this.segText) + '</think>\n\n';
    this.raw = swap(this.raw) + '</think>\n\n';
    this.el._raw = this.raw;
  }
  _endSeg() {
    this._closeThink();
    if (this.frame) { cancelAnimationFrame(this.frame); this._paint(); }
    if (this.seg) { this.seg.innerHTML = render(this.segText); if (!this.segText.trim()) this.seg.remove(); }
    this.seg = null;
  }
  step() { this._endSeg(); }
  toolStart(ev) {
    if ((ev.tool || '').toLowerCase() === 'ask_user') return;
    this._start();
    this._endSeg();
    const stick = nearBottom();
    this.body.appendChild(toolEl(ev, 'running'));
    if (stick) toBottom();
  }
  toolOutput(ev) {
    if ((ev.tool || '').toLowerCase() === 'ask_user') return;
    this._start();
    const running = [...this.body.querySelectorAll('details.tool.running')];
    let d = running.find((x) => x.dataset.tool === (ev.tool || '')) || running[0];
    if (d) fillTool(d, ev, toolState(ev));
    else { this._endSeg(); d = toolEl(ev, toolState(ev)); this.body.appendChild(d); }
    // A held call or a plan waits for the user: Approve / Deny under the step.
    const cards = Cards.cardsFor(ev);
    if (cards.length) {
      const stick = nearBottom();
      d.after(...cards);
      if (stick) toBottom();
    }
  }
  ask(aq) {
    const el = Cards.askCard(aq);
    if (!el) return;
    this._start();
    this._endSeg();
    this.body.appendChild(el);
    toBottom();
  }
  error(msg) {
    this._start();
    this._endSeg();
    const e = document.createElement('div');
    e.className = 'err';
    e.textContent = msg;
    this.body.appendChild(e);
  }
  done(note) {
    this._endSeg();
    this.el.classList.remove('live');
    this.body.querySelectorAll('details.tool.running').forEach((d) => d.classList.replace('running', 'ok'));
    if (!this.started) this.body.innerHTML = '';
    if (note) this.body.insertAdjacentHTML('beforeend', `<div class="muted" style="font-size:13px">${esc(note)}</div>`);
    highlight(this.body);
  }
}

function setStreaming(redraw = false) {
  const on = !!(S.live && S.live.sid === S.cur);
  app.classList.toggle('streaming', on && !input.value.trim() && !S.files.length);
  if (redraw) drawChats();
}

/** Feed one SSE event into the live reply. Returns 'stop' to end early. */
function onEvent(view, j, evName) {
  if (evName === 'error' || (typeof j.status === 'number' && j.status >= 400)) {
    view.error(j.text || (j.error && (j.error.message || j.error)) || `Error ${j.status || ''}`.trim());
    return;
  }
  if (typeof j.delta === 'string' && j.delta) { view.delta(j.delta, !!j.thinking); return; }
  switch (j.type) {
    case 'agent_step': view.step(); break;
    case 'tool_start': view.toolStart(j); break;
    case 'tool_output': view.toolOutput(j); break;
    case 'ask_user': view.ask(j.data || {}); break;
    case 'model_info': if (j.model) view.meta.textContent = modelName(j.model); break;
    case 'model_actual': if (j.model) view.meta.textContent = modelName(j.model); break;
    case 'auto_route': {
      const d = j.data || {};
      const chosen = d.model || d.label;
      if (chosen) view.meta.textContent = `Auto → ${modelName(chosen)}`;
      break;
    }
    case 'model_fallback': toast(`Model offline, switched to ${modelName((j.data || {}).new_model)}`); break;
    case 'queued': toast('Queued: it goes out when the current reply finishes.'); return 'queued';
    case 'claude_direct_busy': toast('Claude Code is still on your last message.'); return 'queued';
    case 'error': view.error(j.message || j.error || 'Error'); break;
    default: break;
  }
}

async function runStream(sid, view, getRes) {
  const ctrl = new AbortController();
  S.live = { sid, ctrl, view };
  setStreaming(true);
  let note = '';
  let outcome = null;
  try {
    const res = await getRes(ctrl.signal);
    if (!res) { view.el.remove(); return null; }
    await readSSE(res, (j, ev) => {
      if (outcome) return;
      outcome = onEvent(view, j, ev) || null;
      if (outcome) ctrl.abort();
    });
  } catch (e) {
    if (e.name === 'AbortError') note = ctrl._stopped ? 'Stopped' : '';
    else {
      const msg = e instanceof HttpError ? e.message : `The connection dropped: ${e.message || e}`;
      view.error(msg);
      if (e instanceof HttpError && e.detail && e.detail.error === 'AUTO_MODEL') openModelMenu();
    }
  } finally {
    if (S.live && S.live.ctrl === ctrl) S.live = null;
    if (outcome === 'queued') view.el.remove();
    else view.done(note);
    markLast();
    setStreaming(true);
  }
  return outcome;
}

function stop() {
  const L = S.live;
  if (!L) return;
  L.ctrl._stopped = true;
  api(`/api/chat/stop/${encodeURIComponent(L.sid)}`, { method: 'POST' }).catch(() => {});
  L.ctrl.abort();
}

function detach() {
  // Leaving a chat: stop reading its stream. The run itself is detached on
  // the server and keeps going; coming back reattaches with /api/chat/resume.
  if (S.live) { S.live.ctrl.abort(); S.live = null; }
}

/** Attach to the chat's running reply. False when none was running. */
async function tryResume(sid) {
  const view = new LiveReply('');
  msgsEl.appendChild(view.el);
  const out = await runStream(sid, view, (signal) => resumeStream(sid, signal));
  if (out === null && !view.el.isConnected) return false;
  touchSession(sid);
  return true;
}

/** Draw the open chat again from the server (after a run this page did not see). */
async function reloadHistory(sid) {
  let data;
  try { data = await api(`/api/history/${encodeURIComponent(sid)}`); } catch (_) { return; }
  if (S.cur !== sid || (S.live && S.live.sid === sid)) return;
  S.hist = Array.isArray(data.history) ? data.history : [];
  drawHistory();
  addMissingCards(sid);
}

/** Still-waiting approvals and plans the drawn messages do not show (an older page, a refresh). */
async function addMissingCards(sid) {
  let cards;
  try { cards = await Cards.missingPending(sid, msgsEl); } catch (_) { return; }
  if (!cards.length || S.cur !== sid) return;
  const stick = nearBottom();
  const wrap = document.createElement('div');
  wrap.className = 'cards-tail';
  wrap.append(...cards);
  const liveEl = S.live && S.live.sid === sid ? S.live.view.el : null;
  if (liveEl && liveEl.parentNode === msgsEl) msgsEl.insertBefore(wrap, liveEl);
  else msgsEl.appendChild(wrap);
  if (stick) toBottom();
}

/**
 * An approval or plan was answered: the server carries the chat on as a
 * detached run (routes/action_approvals_routes.py _resume). Attach to it, like
 * the full app's cards do; when there is none to attach to (it finished
 * already, or another tab's turn has the chat), draw the chat again once it
 * is done.
 */
async function onResumed(sid, resuming) {
  if (sid !== S.cur || (S.live && S.live.sid === sid)) return;
  if (resuming && await tryResume(sid)) {
    // Keep S.hist the server's (Retry truncates by its index).
    if (S.cur === sid && !S.live) reloadHistory(sid);
    return;
  }
  for (let i = 0; i < 120 && S.cur === sid; i++) {
    let r;
    try { r = await fetch(`/api/chat/stream_status/${encodeURIComponent(sid)}`, { credentials: 'same-origin' }); } catch (_) { r = null; }
    if (r && r.status === 404) break;
    await new Promise((ok) => setTimeout(ok, 1000));
  }
  if (S.cur === sid) reloadHistory(sid);
}

// ── Sending ──────────────────────────────────────────────────────────────

async function ensureChat(firstText) {
  if (S.cur) return S.cur;
  const m = S.model;
  const name = `${m.label || modelName(m.model)} ${new Date().toLocaleTimeString()}`;
  const s = await api('/api/session', {
    method: 'POST',
    form: { name, endpoint_url: m.url || '', model: m.model || '', skip_validation: m.url && m.model ? 'true' : undefined, endpoint_id: m.endpoint_id || undefined },
  });
  S.cur = s.id;
  S.hist = [];
  try { sessionStorage.setItem('fast-cur', s.id); } catch (_) { /* storage off */ }
  S.sessions.unshift({ id: s.id, name: s.name || name, model: m.model, last_message_at: new Date().toISOString(), _new: firstText });
  history.replaceState(null, '', `#${s.id}`);
  showChat();
  return s.id;
}

/**
 * With Tools on, the same tools the full app's Agent mode sends: its Web
 * search and Shell switches (static/app.js loadToolPref), read from the same
 * saved settings, on unless the user turned them off there. Without them the
 * server took web_search, web_fetch and bash away from every /fast turn, so
 * "how long to get to X" had no way to look anything up and "check it on my
 * phone" no shell (adb). The server still applies the user's privileges and
 * the admin's disabled tools, and risky calls still ask (src/tool_security.py).
 */
function agentToolFlags(store = localStorage) {
  let st = {};
  try { st = JSON.parse(store.getItem('odysseus-toggles') || '{}') || {}; } catch (_) { st = {}; }
  const on = (k) => (Object.prototype.hasOwnProperty.call(st, `${k}_agent`) ? !!st[`${k}_agent`] : true);
  return { allow_web_search: on('web') ? 'true' : undefined, allow_bash: on('bash') ? 'true' : undefined };
}

async function send(text, { retry = false, atts = null } = {}) {
  text = String(text || '').trim();
  // Documents waiting in the composer go with this message (a retry resends
  // the ones the message had).
  const pending = retry ? [] : S.files;
  if (!text && !pending.length && !(atts && atts.length)) return;
  // "yes" / "no" (and "approve" / "deny") with exactly one approval or plan
  // waiting in this chat: that is the button, not a message.
  const verb = !retry && !pending.length && S.cur && Cards.typedAnswer(text);
  if (verb) {
    const waiting = Cards.pendingCards(msgsEl);
    if (waiting.length === 1) {
      input.value = '';
      autosize();
      waiting[0].scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      toast(verb === 'approve' ? 'Approving the request above' : 'Denying the request above', 2000);
      Cards.answer(waiting[0], verb);
      return;
    }
  }
  // A message sent while a reply runs is queued as text only (src/chat_queue.py),
  // so documents wait for the reply to finish.
  if (pending.length && S.live && S.live.sid === S.cur) { toast('Documents go once the current reply finishes.'); return; }
  // Answering by typing: the question's buttons are spent.
  msgsEl.querySelectorAll('.fask').forEach((e) => e.remove());
  let sid;
  try { sid = await ensureChat(text); } catch (e) { toast(`Could not start a chat: ${e.message}`); return; }
  // Upload first, into this chat (a private chat refuses: src/private_chats.py).
  // On a failure nothing is sent and the files stay in the composer.
  if (pending.length) {
    setUploading(true);
    try { atts = await uploadFiles(pending, sid); } catch (e) { toast(`Upload failed: ${e.message}`, 5000); return; } finally { setUploading(false); }
    S.files = [];
    drawFiles();
  }
  atts = (atts || []).map((f) => ({ id: f.id, name: f.name, mime: f.mime, size: f.size }));
  if (!retry) { input.value = ''; autosize(); }
  msgsEl.appendChild(userEl(text, atts));
  S.hist.push({ role: 'user', content: text, metadata: atts.length ? { attachments: atts } : undefined });
  const view = new LiveReply(S.model.label || modelName(S.model.model));
  msgsEl.appendChild(view.el);
  toBottom();
  if (S.live && S.live.sid !== sid) detach();
  const out = await runStream(sid, view, (signal) => chatStream({
    message: text, session: sid, mode: S.tools ? 'agent' : 'chat',
    attachments: atts.length ? JSON.stringify(atts.map((f) => f.id)) : undefined,
    ...(S.tools ? agentToolFlags() : {}),
    ...Loc.fields(),
  }, signal));
  if (out === 'queued') return;
  if (view.raw) S.hist.push({ role: 'assistant', content: view.raw });
  touchSession(sid);
}

async function retryLast() {
  if (!S.cur || S.live) return;
  let i = S.hist.length - 1;
  while (i >= 0 && S.hist[i].role !== 'user') i--;
  if (i < 0) return;
  const text = contentText(S.hist[i].content).replace(/\s*\[\d+ attachment\(s\)\]$/, '');
  const atts = attsOf(S.hist[i]);
  try {
    await api(`/api/session/${encodeURIComponent(S.cur)}/truncate`, { method: 'POST', json: { keep_count: i } });
  } catch (e) { toast(`Retry failed: ${e.message}`); return; }
  S.hist = S.hist.slice(0, i);
  // Remove the drawn messages from that user message on.
  const users = msgsEl.querySelectorAll('.msg.user');
  const lastUser = users[users.length - 1];
  if (lastUser) { while (lastUser.nextSibling) lastUser.nextSibling.remove(); lastUser.remove(); }
  send(text, { retry: true, atts });
}

// ── Chats in the sidebar ─────────────────────────────────────────────────

function sortSessions() {
  S.sessions.sort((a, b) => (b.is_important ? 1 : 0) - (a.is_important ? 1 : 0)
    || String(b.last_message_at || b.updated_at || '').localeCompare(String(a.last_message_at || a.updated_at || '')));
}

function drawChats() {
  const q = $('search').value.trim().toLowerCase();
  let list = S.sessions.filter((s) => !s.parent_session_id);
  if (q) list = list.filter((s) => String(s.name || '').toLowerCase().includes(q));
  const total = list.length;
  list = list.slice(0, q ? 200 : 150);
  const liveSid = S.live && S.live.sid;
  $('chats').innerHTML = list.length
    ? list.map((s) => `<a class="item${s.id === S.cur ? ' on' : ''}" role="listitem" href="#${esc(s.id)}" data-sid="${esc(s.id)}" title="${esc(s.name || '')}">`
      + `${s.is_important ? '<span class="star">★</span>' : ''}<span>${esc(s.name || 'Untitled')}</span>${s.id === liveSid ? '<i class="dot"></i>' : ''}</a>`).join('')
      + (total > list.length ? `<div class="muted pad">${total - list.length} more: search to find them</div>` : '')
    : `<div class="muted pad">${q ? 'No chats match' : 'No chats yet'}</div>`;
}

async function loadSessions() {
  const list = await api('/api/sessions');
  S.sessions = Array.isArray(list) ? list : [];
  S.sessionsAt = Date.now();
  sortSessions();
  drawChats();
  setTitle();
}

function touchSession(sid) {
  const s = S.sessions.find((x) => x.id === sid);
  if (s) { s.last_message_at = new Date().toISOString(); sortSessions(); drawChats(); }
  // A new chat gets its title on the server after the first reply.
  if (s && s._new) { delete s._new; setTimeout(() => loadSessions().catch(() => {}), 2500); }
}

function setTitle() {
  const s = S.cur && S.sessions.find((x) => x.id === S.cur);
  $('title').textContent = Mods.current() ? '' : (s ? s.name || '' : '');
  document.title = s ? `${s.name || 'Chat'} - Odysseus` : 'Odysseus';
  const full = S.cur ? `/#${encodeURIComponent(S.cur)}` : '/';
  $('full-link').href = full;
  $('full-link-top').href = full;
}

function showChat() {
  app.classList.toggle('has-chat', !!S.cur);
  drawChats();
  setTitle();
  setModelLabel();
}

// ── Opening chats ────────────────────────────────────────────────────────

let openSeq = 0;
async function openChat(sid) {
  detach();
  const seq = ++openSeq;
  S.cur = sid;
  S.hist = [];
  try { sessionStorage.setItem('fast-cur', sid); } catch (_) { /* storage off */ }
  const s = S.sessions.find((x) => x.id === sid);
  if (s) S.model = { model: s.model, url: s.endpoint_url, endpoint_id: '', label: modelName(s.model) };
  showChat();
  msgsEl.innerHTML = '<div class="muted pad">Loading</div>';
  let data;
  try {
    data = await api(`/api/history/${encodeURIComponent(sid)}`);
  } catch (e) {
    if (seq !== openSeq) return;
    msgsEl.innerHTML = '';
    toast(e.status === 404 || e.status === 403 ? 'That chat is gone.' : `Could not open the chat: ${e.message}`);
    newChat();
    return;
  }
  if (seq !== openSeq) return;
  S.hist = Array.isArray(data.history) ? data.history : [];
  S.model = { model: data.model, url: data.endpoint_url, endpoint_id: '', label: modelName(data.model) };
  setModelLabel();
  drawHistory();
  // The last message is the user's: a reply may still be running (another
  // tab, the phone, before a refresh). Reattach to it.
  const last = S.hist[S.hist.length - 1];
  if (last && last.role === 'user') tryResume(sid);
  // A held call or plan still waiting keeps its card after a refresh.
  addMissingCards(sid);
}

function newChat() {
  detach();
  try { sessionStorage.removeItem('fast-cur'); } catch (_) { /* storage off */ }
  Mods.hide();
  S.cur = null;
  S.hist = [];
  S.model = { ...AUTO };
  msgsEl.innerHTML = '';
  if (location.hash) history.replaceState(null, '', location.pathname);
  showChat();
  closeSide();
  input.focus();
}

async function applyHash() {
  const h = location.hash;
  // A mod link (or an old page key a mod replaces) first; anything else is a chat id.
  if (h && h.length > 1 && await Mods.route(h)) { setTitle(); Mods.mark($('mods')); return; }
  Mods.hide();
  Mods.mark($('mods'));
  const sid = h.replace(/^#/, '');
  if (sid && /^[\w-]{6,}$/.test(sid)) { if (sid !== S.cur) await openChat(sid); else showChat(); }
  else if (S.cur && !h) newChat();
  setTitle();
}

// ── Model picker ─────────────────────────────────────────────────────────

function setModelLabel() {
  $('model-label').textContent = S.model.label || modelName(S.model.model);
}

async function openModelMenu() {
  const menu = $('model-menu');
  if (!menu.hidden) { menu.hidden = true; return; }
  menu.hidden = false;
  if (!S.models) {
    menu.innerHTML = '<div class="muted pad">Loading models</div>';
    try { S.models = await api('/api/models'); } catch (e) { menu.innerHTML = `<div class="muted pad">${esc(e.message)}</div>`; return; }
  }
  const d = S.models;
  const opts = [];
  if (d.auto && Array.isArray(d.auto.models)) {
    for (const m of d.auto.models) opts.push({ group: 'Auto', model: m.id, url: d.auto.url, endpoint_id: '', label: m.name || modelName(m.id), sub: m.description || '' });
  }
  for (const it of d.items || []) {
    if (it.model_type && it.model_type !== 'llm') continue;
    const names = it.models_display || it.models || [];
    (it.models || []).forEach((mid, i) => opts.push({
      group: it.endpoint_name || 'Models', model: mid, url: it.url, endpoint_id: it.endpoint_id || '',
      label: String(names[i] || mid).split('/').pop(), sub: it.offline ? 'offline' : '', off: !!it.offline,
    }));
  }
  const draw = (q) => {
    q = q.toLowerCase();
    let html = '';
    let g = null;
    opts.forEach((o, i) => {
      if (q && !`${o.label} ${o.model} ${o.group}`.toLowerCase().includes(q)) return;
      if (o.group !== g) { g = o.group; html += `<div class="mm-h">${esc(g)}</div>`; }
      const on = o.model === S.model.model && (!S.model.url || o.url === S.model.url);
      html += `<button type="button" class="mm-i${on ? ' on' : ''}${o.off ? ' off' : ''}" role="option" data-i="${i}">${esc(o.label)}${o.sub ? `<small>${esc(o.sub)}</small>` : ''}</button>`;
    });
    menu.querySelector('.mm-list').innerHTML = html || '<div class="muted pad">No models</div>';
  };
  menu.innerHTML = '<input type="search" placeholder="Find a model" aria-label="Find a model"><div class="mm-list"></div>';
  const q = menu.querySelector('input');
  q.addEventListener('input', () => draw(q.value));
  draw('');
  if (!TOUCH) q.focus();
  menu.onclick = async (ev) => {
    const b = ev.target.closest('.mm-i');
    if (!b) return;
    const o = opts[+b.dataset.i];
    menu.hidden = true;
    const prev = S.model;
    S.model = { model: o.model, url: o.url, endpoint_id: o.endpoint_id, label: o.label };
    setModelLabel();
    if (S.cur) {
      try {
        await api(`/api/session/${encodeURIComponent(S.cur)}`, { method: 'PATCH', form: { model: o.model, endpoint_url: o.url, endpoint_id: o.endpoint_id || undefined } });
        const s = S.sessions.find((x) => x.id === S.cur);
        if (s) { s.model = o.model; s.endpoint_url = o.url; }
      } catch (e) { S.model = prev; setModelLabel(); toast(`Could not switch model: ${e.message}`); }
    }
  };
}

// ── Composer, sidebar, keys ──────────────────────────────────────────────

// ── Documents in the composer ────────────────────────────────────────────

function drawFiles() {
  const strip = $('files');
  strip.innerHTML = '';
  S.files.forEach((f, i) => strip.appendChild(Files.chip(f, () => {
    S.files.splice(i, 1);
    drawFiles();
    input.focus();
  })));
  strip.hidden = !S.files.length;
  setStreaming();
}

function addFiles(list) {
  const { files, skipped } = Files.pick(S.files, Array.from(list || []));
  S.files = files;
  drawFiles();
  if (skipped.length) toast(`Left out: ${skipped.join('; ')}`, 5000);
}

function setUploading(on) {
  $('attach-btn').disabled = on;
  $('send').disabled = on;
  $('files').classList.toggle('uploading', on);
}

function autosize() {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, innerHeight * 0.4) + 'px';
  setStreaming();
}

const closeSide = () => { app.classList.remove('side-open'); $('scrim').hidden = true; };

function wire() {
  $('composer').addEventListener('submit', (e) => {
    e.preventDefault();
    if (S.live && S.live.sid === S.cur && !input.value.trim() && !S.files.length) { stop(); return; }
    send(input.value);
  });
  input.addEventListener('input', autosize);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && !TOUCH) { e.preventDefault(); $('composer').requestSubmit(); }
  });
  $('model-btn').addEventListener('click', openModelMenu);
  // Documents: the paperclip, or dropped anywhere on the chat.
  const fileIn = $('file-in');
  fileIn.accept = Files.ACCEPT;
  $('attach-btn').addEventListener('click', () => fileIn.click());
  fileIn.addEventListener('change', () => { addFiles(fileIn.files); fileIn.value = ''; input.focus(); });
  const main = $('main');
  const hasFiles = (e) => Array.from((e.dataTransfer && e.dataTransfer.types) || []).includes('Files');
  let depth = 0;
  main.addEventListener('dragenter', (e) => { if (hasFiles(e)) { depth++; main.classList.add('dropping'); } });
  main.addEventListener('dragleave', () => { if (depth && !--depth) main.classList.remove('dropping'); });
  main.addEventListener('dragover', (e) => { if (hasFiles(e)) { e.preventDefault(); e.dataTransfer.dropEffect = 'copy'; } });
  main.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth = 0;
    main.classList.remove('dropping');
    if (Mods.current()) return;
    addFiles(e.dataTransfer.files);
    input.focus();
  });
  const tb = $('tools-btn');
  tb.setAttribute('aria-pressed', String(S.tools));
  tb.addEventListener('click', () => {
    S.tools = !S.tools;
    tb.setAttribute('aria-pressed', String(S.tools));
    localStorage.setItem('fast-tools', S.tools ? '1' : '0');
  });
  // This device's location, opt-in (../deviceLocation.js): for "how long from here".
  const lb = $('loc-btn');
  const drawLoc = () => {
    lb.setAttribute('aria-pressed', String(Loc.isOn()));
    lb.querySelector('span').textContent = Loc.isOn() ? 'Location on' : 'Location off';
    lb.title = Loc.status();
  };
  lb.addEventListener('click', async () => {
    const want = !Loc.isOn();
    const on = await Loc.setOn(want);
    drawLoc();
    if (want && !on) toast(Loc.status(), 3000);
    else toast(on ? "Sharing this device's location (only the newest position is kept)" : "Stopped sharing; this device's position was deleted", 2500);
  });
  Loc.onChange(drawLoc);
  drawLoc();
  $('new-chat').addEventListener('click', newChat);
  $('search').addEventListener('input', drawChats);
  $('side').addEventListener('click', (e) => { if (e.target.closest('a.item')) closeSide(); });
  $('menu-btn').addEventListener('click', () => { app.classList.add('side-open'); $('scrim').hidden = false; });
  $('scrim').addEventListener('click', closeSide);
  $('side-toggle').addEventListener('click', () => {
    const c = app.classList.toggle('collapsed');
    document.documentElement.classList.toggle('side-collapsed', c);
    localStorage.setItem('fast-side', c ? '0' : '1');
  });
  if (localStorage.getItem('fast-side') === '0') { app.classList.add('collapsed'); document.documentElement.classList.add('side-collapsed'); }
  $('mods-title').addEventListener('click', (e) => {
    const open = e.currentTarget.getAttribute('aria-expanded') !== 'true';
    e.currentTarget.setAttribute('aria-expanded', String(open));
    $('mods').hidden = !open;
    localStorage.setItem('fast-mods-open', open ? '1' : '0');
  });
  if (localStorage.getItem('fast-mods-open') === '0') { $('mods-title').setAttribute('aria-expanded', 'false'); $('mods').hidden = true; }
  msgsEl.addEventListener('click', async (e) => {
    const cc = e.target.closest('[data-copy-code]');
    if (cc) {
      const code = cc.closest('.code').querySelector('code').textContent;
      if (await copyText(code)) { cc.textContent = 'Copied'; setTimeout(() => { cc.textContent = 'Copy'; }, 1200); }
      return;
    }
    const b = e.target.closest('[data-act]');
    if (!b) return;
    const msg = b.closest('.msg');
    if (b.dataset.act === 'copy') { if (await copyText(plain(msg._raw || msg.querySelector('.body').innerText))) toast('Copied', 1200); }
    else if (b.dataset.act === 'retry') retryLast();
  });
  document.addEventListener('click', (e) => {
    const menu = $('model-menu');
    if (!menu.hidden && !e.target.closest('#model-menu, #model-btn')) menu.hidden = true;
  });
  document.addEventListener('keydown', (e) => {
    const k = e.key.toLowerCase();
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && k === 'o') { e.preventDefault(); newChat(); }
    else if ((e.ctrlKey || e.metaKey) && k === 'k') { e.preventDefault(); app.classList.add('side-open'); $('search').focus(); }
    else if (k === 'escape') {
      if (!$('model-menu').hidden) $('model-menu').hidden = true;
      else if (app.classList.contains('side-open')) closeSide();
      else if (S.live && S.live.sid === S.cur) stop();
    }
  });
  window.addEventListener('hashchange', applyHash);
  // Chats started elsewhere (the full app, the phone) show up when coming back.
  window.addEventListener('focus', () => { if (Date.now() - S.sessionsAt > 60000) loadSessions().catch(() => {}); });
}

// ── Boot ─────────────────────────────────────────────────────────────────

async function boot() {
  wire();
  Cards.init({ onResumed, onPick: (label) => send(label) });
  Mods.init({
    onOpen: (k) => {
      const [mod, tab] = k.split(':');
      if (!location.hash.startsWith(`#mod/${mod}/${tab}`)) history.replaceState(null, '', `#mod/${mod}/${tab}`);
      Mods.mark($('mods'));
      setTitle();
      closeSide();
    },
    onClose: () => {
      // Back to the chat that was open under the mod (after a refresh on the
      // mod, the one open before it), or a new one.
      let back = S.cur;
      if (!back) { try { back = sessionStorage.getItem('fast-cur'); } catch (_) { /* storage off */ } }
      if (back && back !== S.cur) { location.hash = `#${back}`; return; }
      history.replaceState(null, '', S.cur ? `#${S.cur}` : location.pathname);
      Mods.mark($('mods'));
      setTitle();
    },
  });
  Mods.ModPanel.onChange(() => Mods.load($('mods'), $('mods-grp')).catch(() => {}));
  const h = location.hash;
  const sid = h && !parseHash(h) && /^#[\w-]{6,}$/.test(h) ? h.slice(1) : null;
  // The calls on load, in parallel.
  const me = api('/api/auth/status').then((r) => {
    S.me = (r && r.username) || '';
    $('user').textContent = S.me || 'Signed in';
    $('avatar').textContent = (S.me[0] || 'O').toUpperCase();
    $('hello').textContent = S.me ? `Hello, ${S.me}` : 'Hello';
  }).catch(() => {});
  const sessions = loadSessions().catch((e) => { $('chats').innerHTML = `<div class="muted pad">${esc(e.message)}</div>`; });
  const mods = Mods.load($('mods'), $('mods-grp')).catch(() => {});
  if (sid) openChat(sid);
  app.classList.remove('booting');
  await Promise.all([me, sessions, mods]);
  setTitle();
  if (h && !sid) await applyHash();
  if (!sid && !TOUCH) input.focus();
}

boot();
