// static/js/fast/cards.js
//
// The fast page's cards for a turn that waits on the user:
//
//   * a held tool call (a Google write, a message for the OpenCode chat):
//     src/action_approvals.py, routes/action_approvals_routes.py. The tool
//     event carries `action_approval_id`.
//   * a plan the model wrote with propose_plan: src/native_plans.py,
//     routes/native_plans_routes.py. The tool event carries `native_plan_id`.
//   * a multiple-choice question (ask_user): its options as buttons that
//     send the pick as the next message, like the full app.
//
// The approval and plan cards get their state from the server each time they
// are drawn (the same GETs as the full app's actionApprovalCard.js and
// nativePlanCard.js), so a reload, another tab or the phone shows the same
// answer. Approve / Deny POST to the same routes; the server then carries
// the chat on as a detached run, which app.js attaches to (onResumed).

import { api } from './api.js';
import { render, esc } from './md.js';

let hooks = { onResumed: () => {}, onPick: () => {} };
export function init(h) { hooks = { ...hooks, ...h }; }

const KIND = {
  approval: { api: '/api/action_approvals', attr: 'approvalId' },
  plan: { api: '/api/native_plans', attr: 'planId' },
};

const STATUS = {
  pending: 'Waiting for your answer',
  running: 'Running',
  approved: 'Approved',
  queued: 'Approved, runs when the agent wakes',
  denied: 'Denied',
  expired: 'Expired',
  superseded: 'Replaced by a newer request',
};

function when(ts) {
  if (!ts) return '';
  try { return new Date(ts * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }); } catch (_) { return ''; }
}

// Only plain https links to Google go into an approval card.
const safeUrl = (u) => (/^https:\/\/([a-z0-9-]+\.)*google\.com\/[^\s"'<>]*$/i.test(String(u || '')) ? String(u) : '');

/** Can this card be answered from here right now? */
const answerable = (card) => {
  const it = card._item;
  return !!it && it.status === 'pending' && !(card.dataset.kind === 'approval' && it.source === 'company');
};

function approvalHtml(a) {
  const url = safeUrl(a.target && a.target.url);
  const named = a.target && a.target.name && (a.details || []).some(([, v]) => v === a.target.name);
  const target = a.target && (url || (a.target.name && !named))
    ? `<div class="fc-line">Target: ${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(a.target.name || url)}</a>` : esc(a.target.name)}</div>` : '';
  const details = (a.details || []).length
    ? `<dl class="fc-dl">${a.details.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>` : '';
  const body = a.body ? `<div class="fc-lbl">${esc(a.body_label || 'Content')}</div><pre class="fc-pre">${esc(a.body)}</pre>` : '';
  let note = '';
  if (a.status === 'approved') {
    const r = a.result || {};
    note = `Approved ${esc(when(a.answered_at))}. It ran once${r.exit_code === 0 ? '' : ' and failed'}.`
      + (r.output ? `<pre class="fc-pre">${esc(r.output)}</pre>` : '');
  } else if (a.status === 'running') note = 'Approved. Running it now.';
  else if (a.status === 'denied') note = `Denied ${esc(when(a.answered_at))}. It did not run.` + (a.deny_note ? ` Your note: ${esc(a.deny_note)}` : '');
  else if (a.status === 'expired') note = 'Nobody answered within 30 minutes, so it did not run.';
  else if (a.status === 'superseded') note = 'The assistant asked for something else after this, so this one did not run.';
  else if (a.status === 'queued') note = 'Approved in Company > Approvals; it runs once when the agent wakes.';
  else if (a.source === 'company') note = 'A Company agent asked for this. Answer it in Company > Approvals in the full app.';
  const oc = a.kind === 'opencode_chat';
  const hint = a.status === 'pending' && a.source !== 'company'
    ? `<div class="fc-hint">${oc ? 'Nothing has been sent to the chat yet.' : 'Nothing has changed in your Google account yet.'} Approve runs exactly this, once.</div>` : '';
  return { kicker: oc ? 'OpenCode chat' : 'Google change', title: a.title, inner: target + details + body, note, hint };
}

function planHtml(p) {
  const meta = [
    p.revision > 1 ? `version ${p.revision}` : '',
    p.tasks_total ? `${p.tasks_total} step${p.tasks_total === 1 ? '' : 's'}` : '',
    p.cwd ? `in <code>${esc(p.cwd)}</code>` : '',
  ].filter(Boolean).join(' · ');
  let note = '';
  if (p.status === 'approved') note = `Approved ${esc(when(p.approved_at))}.` + (p.run_job_id ? ` Coding run: job <code>${esc(p.run_job_id)}</code>.` : '');
  else if (p.status === 'denied') note = `Denied ${esc(when(p.denied_at))}.` + (p.deny_note ? ` Your note: ${esc(p.deny_note)}` : '');
  else if (p.status === 'superseded') note = 'A newer plan in this chat replaced this one.';
  const inner = (meta ? `<div class="fc-line">${meta}</div>` : '') + `<div class="fc-plan md">${render(p.content || '')}</div>`;
  const hint = p.status === 'pending' ? '<div class="fc-hint">To edit the plan first, open this chat in the full app.</div>' : '';
  return { kicker: 'Plan', title: p.title, inner, note, hint };
}

function draw(card, it) {
  card._item = it;
  card.dataset.status = it.status;
  const v = card.dataset.kind === 'plan' ? planHtml(it) : approvalHtml(it);
  const can = answerable(card);
  card.innerHTML = `
    <div class="fc-head"><span class="fc-kicker">${esc(v.kicker)}</span><span class="fc-badge fc-${esc(it.status)}">${esc(STATUS[it.status] || it.status)}</span></div>
    <div class="fc-title">${esc(v.title)}</div>
    ${v.inner}
    ${v.note ? `<div class="fc-note">${v.note}</div>` : ''}
    ${v.hint}
    <div class="fc-deny" hidden>
      <textarea class="fc-why" rows="2" maxlength="2000" placeholder="Why not, or what instead? (optional, the assistant sees this)" aria-label="Note for the assistant"></textarea>
      <div class="fc-row"><button type="button" class="fc-btn danger" data-fc="confirm-deny">Deny</button><button type="button" class="fc-btn" data-fc="cancel-deny">Cancel</button></div>
    </div>
    <div class="fc-row fc-acts">
      ${can ? '<button type="button" class="fc-btn primary" data-fc="approve">Approve</button><button type="button" class="fc-btn" data-fc="deny">Deny</button>' : ''}
      <span class="fc-st" role="status" aria-live="polite"></span>
    </div>`;
}

const setSt = (card, t) => { const s = card.querySelector('.fc-st'); if (s) s.textContent = t || ''; };

async function refresh(card) {
  const k = KIND[card.dataset.kind];
  const id = card.dataset[k.attr];
  try {
    const it = await api(`${k.api}/${encodeURIComponent(id)}`);
    // Mid-deny with the same status: keep the open note box.
    if (card._item && card._item.status === it.status && card.querySelector('.fc-deny:not([hidden])')) { card._item = it; return; }
    draw(card, it);
  } catch (e) {
    card.dataset.status = 'missing';
    card.innerHTML = `<div class="fc-title muted">${e.status === 404 ? 'This request is no longer available.' : 'Could not load this request.'}</div>`;
  }
}

/** Approve or deny `card` (verb 'approve' | 'deny'). */
export async function answer(card, verb, note = '') {
  const it = card._item;
  if (!it) return false;
  const k = KIND[card.dataset.kind];
  const btns = card.querySelectorAll('.fc-btn');
  btns.forEach((b) => { b.disabled = true; });
  setSt(card, verb === 'approve' ? 'Approving...' : 'Denying...');
  let d;
  try {
    d = await api(`${k.api}/${encodeURIComponent(it.id)}/${verb}`, { method: 'POST', json: verb === 'deny' ? { note } : {} });
  } catch (e) {
    setSt(card, e.status ? String(e.message) : 'Could not reach the server. Try again.');
    if (e.status === 409) refresh(card);
    else btns.forEach((b) => { b.disabled = false; });
    return false;
  }
  draw(card, d);
  // The server carries the chat on with the answer: show that run.
  if (d.chat_session_id) hooks.onResumed(d.chat_session_id, !!d.resuming);
  return true;
}

function onClick(e) {
  const btn = e.target.closest('[data-fc]');
  if (!btn || btn.disabled) return;
  const card = btn.closest('.fcard');
  if (!card || !card._item) return;
  e.preventDefault();
  const show = (sel, on) => { const el = card.querySelector(sel); if (el) el.hidden = !on; };
  const act = btn.dataset.fc;
  if (act === 'approve') answer(card, 'approve');
  else if (act === 'deny') { show('.fc-deny', true); show('.fc-acts', false); card.querySelector('.fc-why').focus(); }
  else if (act === 'cancel-deny') { show('.fc-deny', false); show('.fc-acts', true); }
  else if (act === 'confirm-deny') answer(card, 'deny', card.querySelector('.fc-why').value || '');
}

function make(kind, id, item) {
  const card = document.createElement('div');
  card.className = 'fcard';
  card.dataset.kind = kind;
  card.dataset[KIND[kind].attr] = String(id || '');
  card.addEventListener('click', onClick);
  card.addEventListener('keydown', (e) => {
    if (!e.target.matches('textarea')) return;
    e.stopPropagation();
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); answer(card, 'deny', e.target.value || ''); }
  });
  if (item) draw(card, item);
  else { card.innerHTML = `<div class="fc-head"><span class="fc-kicker">${kind === 'plan' ? 'Plan' : 'Approval'}</span></div><div class="fc-title muted">Loading</div>`; refresh(card); }
  return card;
}

/** A card for held call `id` (item: its view, when already fetched). */
export const approvalCard = (id, item) => make('approval', id, item);
/** A card for plan `id`. */
export const planCard = (id, item) => make('plan', id, item);

/** The cards a tool event asks for (live or from history). */
export function cardsFor(ev) {
  const out = [];
  if (ev && ev.native_plan_id) out.push(planCard(ev.native_plan_id));
  if (ev && ev.action_approval_id) out.push(approvalCard(ev.action_approval_id));
  return out;
}

/** The cards in `root` that can be answered from here now. */
export const pendingCards = (root) => [...root.querySelectorAll('.fcard')].filter(answerable);

/**
 * The chat's still-waiting approvals and plans that `root` does not show yet
 * (one drawn from an older page of history, or a turn saved without its tool
 * event): cards for them, to add at the end.
 */
export async function missingPending(sid, root) {
  const q = `?chat=${encodeURIComponent(sid)}`;
  const [aa, np] = await Promise.all([
    api(`/api/action_approvals${q}`).catch(() => null),
    api(`/api/native_plans${q}`).catch(() => null),
  ]);
  const shown = (kind, id) => [...root.querySelectorAll(`.fcard[data-kind="${kind}"]`)].some((c) => c.dataset[KIND[kind].attr] === id);
  const out = [];
  for (const p of (np && np.plans) || []) if (p.status === 'pending' && !shown('plan', p.id)) out.push(planCard(p.id, p));
  for (const a of (aa && aa.approvals) || []) if (a.status === 'pending' && !shown('approval', a.id)) out.push(approvalCard(a.id, a));
  return out;
}

/**
 * A typed reply that means the button: "yes" / "approve" or "no" / "deny"
 * (nothing else, an optional "it" and a full stop or "!" at most).
 * Returns 'approve', 'deny' or null.
 */
export function typedAnswer(text) {
  const t = String(text || '').trim().toLowerCase().replace(/[.!]+$/, '');
  if (/^(yes|approve|approve it)$/.test(t)) return 'approve';
  if (/^(no|deny|deny it)$/.test(t)) return 'deny';
  return null;
}

/** The ask_user question's options as buttons; a pick is sent as the next message. */
export function askCard(aq) {
  const opts = Array.isArray(aq && aq.options) ? aq.options : [];
  if (!opts.length) return null;
  const el = document.createElement('div');
  el.className = 'fask';
  el.innerHTML = opts.map((o) => {
    const label = String((o && o.label) || (typeof o === 'string' ? o : '') || '');
    if (!label) return '';
    const d = o && o.description ? `<small>${esc(o.description)}</small>` : '';
    return `<button type="button" class="fask-o" data-label="${esc(label)}">${esc(label)}${d}</button>`;
  }).join('');
  el.addEventListener('click', (e) => {
    const b = e.target.closest('.fask-o');
    if (!b) return;
    el.remove();
    hooks.onPick(b.dataset.label);
  });
  return el;
}

/** The question from an ask_user tool event saved in history, or null. */
export function askFromEvent(ev) {
  if (!ev || String(ev.tool || '').toLowerCase() !== 'ask_user' || !ev.command) return null;
  try { const aq = JSON.parse(ev.command); return aq && Array.isArray(aq.options) && aq.options.length ? aq : null; } catch (_) { return null; }
}

// Back to the tab after answering somewhere else (the phone, another tab).
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    document.querySelectorAll('.fcard[data-status="pending"], .fcard[data-status="running"]').forEach((c) => refresh(c));
  });
}
