// static/js/fast/mods.js
//
// The "Mods" group of the fast chat page. The mods come from GET /api/mods/ui
// (through static/js/modPanel.js, which also builds each tab's sandboxed
// frame, handles embeds and tutorials and, through modTheme.js, answers
// odysseus:theme-request). A mod opens over the chat area, one at a time; the
// others stay loaded but hidden so switching back is instant.
//
//   #mod/<id>/<tab>?path=/x   the address of an open mod (refresh keeps it)
//   odysseus:open             a mod frame asks to open a link (modLinks.js rules)
//   odysseus:style-changed    a mod's stylesheet changed (modStyles.js swaps it)
//
// Frame URLs carry a token that lasts 12 hours; the list is fetched again
// every 6 hours (and when the page comes back after that long) so a newly
// opened tab never gets an expired one.

import ModPanel from '../modPanel.js';
import { parseHash, modHash } from '../modLinksCore.js';
import { esc } from './md.js';

const REFRESH_MS = 6 * 60 * 60 * 1000;
let _loadedAt = 0;
let _current = null;          // "<mod>:<tab>" shown now
let _onClose = () => {};
let _onOpen = () => {};

export const isModHash = (h) => String(h || '').startsWith('#mod/');

/** Fetch the mods (one API call) and draw the group. */
export async function load(listEl, groupEl, force = false) {
  const mods = await ModPanel.list(force);
  _loadedAt = Date.now();
  draw(listEl, groupEl, mods);
  return mods;
}

function draw(listEl, groupEl, mods) {
  const items = [];
  for (const m of mods || []) {
    for (const t of m.tabs || []) {
      const title = m.tabs.length > 1 ? `${m.name || m.id}: ${t.title || t.id}` : (t.title || m.name || m.id);
      items.push({ m, t, title });
    }
  }
  groupEl.hidden = !items.length;
  listEl.innerHTML = items.map(({ m, t, title }) => {
    const ic = (t.icon && /^\p{Extended_Pictographic}/u.test(t.icon)) ? esc(t.icon.slice(0, 2)) : esc((title.trim()[0] || '?').toUpperCase());
    const off = m.status && !/run|ok|ready|start/i.test(m.status);
    return `<a class="item" role="listitem" href="${esc(modHash(m.id, t.id))}" data-mod="${esc(m.id)}" data-tab="${esc(t.id)}" title="${esc(title)}">`
      + `<span class="ic${off ? ' off' : ''}">${ic}</span><span>${esc(title)}</span></a>`;
  }).join('');
  mark(listEl);
}

export function mark(listEl) {
  listEl.querySelectorAll('.item').forEach((a) => a.classList.toggle('on', `${a.dataset.mod}:${a.dataset.tab}` === _current));
}

/** Open a mod tab (optionally a page under it, or its settings). */
export async function open(modId, tabId, opts = {}) {
  if (Date.now() - _loadedAt > REFRESH_MS) { await ModPanel.list(true); _loadedAt = Date.now(); }
  const hit = ModPanel.find(modId, tabId);
  if (!hit) return null;
  const k = `${hit.m.id}:${hit.t.id}`;
  // Only one shows at a time: hide the others (kept loaded).
  document.querySelectorAll('.bg-panel-backdrop[data-mod-tab]').forEach((el) => {
    if (el.dataset.modTab !== k) el.classList.add('hidden');
  });
  const el = await ModPanel.open(hit.m.id, hit.t.id, opts);
  if (!el) return null;
  _current = k;
  if (!el._fastWired) {
    el._fastWired = true;
    // A menu button for phones, where the sidebar is hidden behind it.
    const head = el.querySelector('.bg-panel-head');
    if (head) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'icon-btn mod-panel-menu';
      b.setAttribute('aria-label', 'Open menu');
      b.innerHTML = '<svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h16"/></svg>';
      b.addEventListener('click', () => document.getElementById('app').classList.add('side-open'));
      head.prepend(b);
    }
    // The window's own close button (or a click on its backdrop) goes back to the chat.
    el.addEventListener('click', (ev) => {
      if (ev.target === el || ev.target.closest('.bg-close')) {
        _current = null;
        _onClose(k);
      }
    });
  }
  _onOpen(k, opts);
  return el;
}

/** Hide the mod shown now (it stays loaded) and go back to the chat. */
export function hide() {
  document.querySelectorAll('.bg-panel-backdrop[data-mod-tab]').forEach((el) => el.classList.add('hidden'));
  _current = null;
}

export const current = () => _current;

/** Route a hash: returns true when it was a mod link (opened). */
export async function route(hash) {
  const target = parseHash(hash);
  if (!target) return false;
  if (target.kind === 'mod') {
    let tab = target.tab;
    if (!tab) { const hit = ModPanel.find(target.mod); tab = hit && hit.t.id; }
    if (!tab) return false;
    return !!(await open(target.mod, tab, target.path ? { path: target.path } : {}));
  }
  // An old built-in page key (#games, #adsb...) that a mod now replaces.
  const r = ModPanel.replacements()[target.key];
  if (r && r.mod && r.tab) return !!(await open(r.mod, r.tab));
  return false;
}

export function init({ onOpen, onClose }) {
  _onOpen = onOpen || _onOpen;
  _onClose = onClose || _onClose;
  // Tutorial links call window.modLinks.route (modPanel.js); the full app's
  // modLinks.js is not loaded here.
  if (!window.modLinks) window.modLinks = { route: (link) => route(String(link).replace(/^\/(?=#)/, '')) };

  let lastAsk = 0;
  const isModFrame = (win) => [...document.querySelectorAll('iframe.mod-frame, iframe.mod-tut-frame')].some((f) => f.contentWindow === win);
  window.addEventListener('message', (ev) => {
    const d = ev.data;
    if (!d || typeof d !== 'object') return;
    if (d.type === 'odysseus:open' && typeof d.link === 'string') {
      // Only from a mod's own frames (opaque origin), one a half second.
      if (ev.origin !== 'null' || !isModFrame(ev.source)) return;
      const now = Date.now();
      if (now - lastAsk < 500) return;
      lastAsk = now;
      const link = d.link.replace(/^\/(?=#)/, '');
      const t = parseHash(link);
      if (t && t.kind === 'mod') route(link);
    } else if (d.type === 'odysseus:style-changed') {
      // modStyles.js fetches /api/mods/ui/styles and swaps the <link data-mod>
      // the server put in <head>; loaded only once a mod asks.
      import('../modStyles.js').then((s) => s.sync()).catch(() => {});
    }
  });
  // Keep frame tokens fresh (12 h lifetime).
  setInterval(() => { ModPanel.list(true).then(() => { _loadedAt = Date.now(); }); }, REFRESH_MS);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && Date.now() - _loadedAt > REFRESH_MS) ModPanel.list(true).then(() => { _loadedAt = Date.now(); });
  });
}

export { ModPanel };
