// Workspace shell: browser-style tabs over the whole app.
//
// Asked for 2026-09-30: a redesign of the layout and interaction, not only
// the colors. The Workspace interface (uiDesign.js, html.ui-workspace) puts a
// tab bar across the top of the page. Home, every chat, every tool (Email,
// Calendar, Notes, Settings, ...) and each opened email is a tab that can be
// switched to and closed, and two tabs can sit side by side (split view).
//
// The tools are not rewritten. Each one still opens its own window the way it
// always has; the shell notices the window, docks it into the tab page area
// (CSS in static/css/workspace.css) and hides it, without closing it, while
// another tab is in front, so its state survives tab switches. A tool's own
// close button closes its tab, and closing the tab closes the tool.
//
// Two chats can be on screen at once in the split view: the one in front is
// the real chat view, which stays in <main> and is narrowed with margins when
// it shares the screen; the other runs the app's own page in a pane beside it
// (chatPane.js, the /chat-pane page), with its own composer, stream and
// selection, so the two chats never share state.

import { clearRightDock } from '../modalSnap.js';
import * as Home from './home.js';
import * as ChatPane from './chatPane.js';
import ToolPages from '../toolPages.js';
import ModPanel from '../modPanel.js';
import ModLinks from '../modLinks.js';
import { LEGACY_PAGES, mapSavedTab } from '../modLinksCore.js';

const LS_KEY = 'odysseus-ws-tabs-v1';
const TABBAR_H = 40;
const isPhone = () => window.matchMedia('(max-width: 768px)').matches;
const isOn = () => document.documentElement.classList.contains('ui-workspace');

const svg = (d) => `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
const ICONS = {
  home: svg('<path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/>'),
  chat: svg('<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>'),
  mail: svg('<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/>'),
  calendar: svg('<rect x="3" y="4" width="18" height="17" rx="2"/><path d="M3 9h18M8 2v4M16 2v4"/>'),
  notes: svg('<path d="M5 3h10l4 4v14H5z"/><path d="M15 3v5h5"/>'),
  plans: svg('<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M9 8l1.5 1.5L13 7"/><path d="M9 13l1.5 1.5L13 12"/><path d="M9 17.5h7"/>'),
  tasks: svg('<path d="M9 11l3 3 8-8"/><path d="M20 12v7a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h9"/>'),
  library: svg('<path d="M4 19V5a2 2 0 0 1 2-2h13v16H6a2 2 0 0 0-2 2z"/><path d="M8 7h7"/>'),
  gallery: svg('<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="9" cy="9" r="2"/><path d="M21 15l-5-5L5 21"/>'),
  brain: svg('<path d="M9 3a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 2 5 3 3 0 0 0 6 1V4a3 3 0 0 0-3-1z"/><path d="M15 3a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-2 5 3 3 0 0 1-6 1"/>'),
  cookbook: svg('<path d="M6 13.9A5 5 0 1 1 12 6a5 5 0 1 1 6 7.9V21H6z"/><path d="M6 17h12"/>'),
  research: svg('<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>'),
  theme: svg('<circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 0 0 18z" fill="currentColor"/>'),
  settings: svg('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>'),
  agents: svg('<rect x="4" y="7" width="16" height="12" rx="2"/><path d="M12 3v4M9 12h.01M15 12h.01M9 16h6"/>'),
  company: svg('<rect x="9" y="2" width="6" height="5" rx="1"/><rect x="2" y="17" width="6" height="5" rx="1"/><rect x="16" y="17" width="6" height="5" rx="1"/><path d="M12 7v5M5 17v-3h14v3"/>'),
  adsb: svg('<path d="M17.8 19.2 16 11l3.5-3.5C21 6 21.5 4 21 3c-1-.5-3 0-4.5 1.5L13 8 4.8 6.2c-.5-.1-.9.1-1.1.5l-.3.5c-.2.5-.1 1 .3 1.3L9 12l-2 3H4l-1 1 3 2 2 3 1-1v-3l3-2 3.5 5.3c.3.4.8.5 1.3.3l.5-.2c.4-.3.6-.7.5-1.2z"/>'),
  print: svg('<path d="M12 2 3 7v10l9 5 9-5V7z"/><path d="M3 7l9 5 9-5M12 12v10"/>'),
  games: svg('<rect x="2" y="7" width="20" height="11" rx="5"/><path d="M7 11v3M5.5 12.5h3"/><circle cx="15.5" cy="11.5" r=".9"/><circle cx="17.5" cy="13.8" r=".9"/>'),
  sessions: svg('<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/><path d="M8 8l3 2-3 2M13 12h3"/>'),
  devops: svg('<path d="M3 12h4l3-8 4 16 3-8h4"/>'),
  // The Phone & Messages mod's tab (the page it replaces moved out of the core).
  phone: svg('<path d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1.9.4 1.9.7 2.8a2 2 0 0 1-.5 2.1L8.1 9.9a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.9.6 2.8.7a2 2 0 0 1 1.7 2z"/>'),
  news: svg('<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/>'),
  devices: svg('<rect x="2" y="4" width="14" height="10" rx="1"/><rect x="17" y="8" width="5" height="12" rx="1"/><path d="M6 18h6"/>'),
  code: svg('<path d="M16 18l6-6-6-6"/><path d="M8 6l-6 6 6 6"/>'),
  browser: svg('<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>'),
  terminal: svg('<rect x="2" y="4" width="20" height="16" rx="2"/><path d="M6 9l4 3-4 3M12 15h5"/>'),
  split: svg('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M12 4v16"/>'),
  plus: svg('<path d="M12 5v14M5 12h14"/>'),
  compare: svg('<circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><path d="M11 18H8a2 2 0 0 1-2-2V9"/>'),
  mod: svg('<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><path d="M3.3 7 12 12l8.7-5M12 22V12"/>'),
  branch: svg('<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="8" r="2.5"/><path d="M6 8.5v7"/><path d="M18 10.5c0 4-5 3-10 5.5"/>'),
};
export { ICONS };   // modNav.js uses them for mod tabs in the sidebar
// Icons for pages that aren't tab tools.
const ICON_FOR = { compare: 'compare', 'odysseus-dev': 'branch', chats: 'chat' };

// Tools that open as tab pages. `id` or `sel` finds the tool's outer element
// while it is open; `win` is its window inside that element (the part that
// fills the page); `open` is the button that opens it, used to reopen a tab
// restored after a reload; `close` closes it when it has no close button.
// `title(el)`, when given, names the tab from the open window (the Code tab
// shows its project). `run()`, when given, opens a tool that has no button
// (a mod's tab, added by _syncModTools). Order matters for `sel` (first match wins).
const TOOLS = [
  { key: 'email', label: 'Email', icon: 'mail', id: 'email-lib-modal', open: '#email-section .section-header-flex' },
  { key: 'calendar', label: 'Calendar', icon: 'calendar', id: 'calendar-modal', open: '#tool-calendar-btn' },
  { key: 'notes', label: 'Notes', icon: 'notes', id: 'notes-pane', win: null, open: '#tool-notes-btn',
    close: () => import('../notes.js').then(m => m.closePanel()) },   // (no close button, only minimize)
  { key: 'plans', label: 'Plans', icon: 'plans', sel: '.bg-panel-backdrop:has(> .plans-panel)', win: '.bg-panel', open: '#tool-plans-btn',
    title: (el) => { const n = el.querySelector('.pln-editor:not([hidden]) .pln-title')?.value.trim();
      return n ? 'Plans: ' + n : 'Plans'; } },
  { key: 'tasks', label: 'Tasks', icon: 'tasks', id: 'tasks-modal', open: '#tool-tasks-btn' },
  { key: 'library', label: 'Library', icon: 'library', id: 'library-modal', open: '#tool-library-btn' },
  { key: 'archive', label: 'Archive', icon: 'library', id: 'archive-modal' },
  { key: 'doclib', label: 'Documents', icon: 'library', id: 'doclib-modal' },
  { key: 'gallery', label: 'Gallery', icon: 'gallery', id: 'gallery-modal', open: '#tool-gallery-btn' },
  { key: 'memory', label: 'Brain', icon: 'brain', id: 'memory-modal', open: '#tool-memory-btn' },
  { key: 'cookbook', label: 'Cookbook', icon: 'cookbook', id: 'cookbook-modal', open: '#tool-cookbook-btn' },
  { key: 'research', label: 'Research', icon: 'research', id: 'research-overlay', open: '#tool-research-btn' },
  { key: 'theme', label: 'Theme', icon: 'theme', id: 'theme-modal', open: '#tool-theme-btn' },
  { key: 'settings', label: 'Settings', icon: 'settings', id: 'settings-modal', open: '#user-bar-settings' },
  { key: 'devices', label: 'Devices', icon: 'devices', sel: '.dp-backdrop', win: '.bg-panel', open: '#tool-devices-btn' },
  { key: 'browser', label: 'Browser', icon: 'browser', sel: '.cb-backdrop', win: '.bg-panel', open: '#tool-browser-btn' },
  { key: 'usage', label: 'Usage', icon: 'devops', sel: '.bg-panel-backdrop:has(> .us-panel)', win: '.bg-panel', open: '#tool-usage-btn' },
  { key: 'whats-new', label: "What's new", icon: 'news', sel: '.wn-backdrop', win: '.bg-panel', open: '#tool-whats-new-btn' },
  // VS Code (codePanel.js). One tab; its project picker switches the folder.
  { key: 'code', label: 'Code', icon: 'code', sel: '.ide-backdrop', win: '.bg-panel', open: '#tool-code-btn',
    title: (el) => { const n = el.querySelector('.ide-project-name')?.textContent.trim();
      return n && n !== 'Pick a project' ? 'Code: ' + n : 'Code'; } },
  { key: 'agents', label: 'Agents', icon: 'agents', sel: '.bg-panel-backdrop:not(.dp-backdrop):not(.ide-backdrop):not(.wn-backdrop):not([data-mod-tab]):not([data-moved-key]):not(:has(> .dv-panel)):not(:has(> .plans-panel))', win: '.bg-panel', open: '#tool-bg-btn' },
];
// A built-in page that is now a mod (modLinksCore.js LEGACY_PAGES) keeps its
// saved tabs and links: with the mod installed they open the mod's tab
// (`replaces` in its manifest); without it, a "moved:<key>" tab shows the
// "This feature is now a mod" card (modLinks.js), never a blank tab.
{
  const at = TOOLS.findIndex(t => t.key === 'agents');
  const moved = Object.entries(LEGACY_PAGES).map(([k, label]) => ({
    key: 'moved:' + k, moved: k, label,
    icon: (TOOLS.find(t => t.key === k) || {}).icon || (ICONS[k] ? k : 'mod'),
    sel: `.bg-panel-backdrop[data-moved-key="${k}"]`, win: '.bg-panel',
    run: () => ModLinks.openFallback(k), close: async () => ModLinks.closeFallback(k),
  }));
  TOOLS.splice(at < 0 ? TOOLS.length : at, 0, ...moved);
}
const TOOL_BY_KEY = Object.fromEntries(TOOLS.map(t => [t.key, t]));
// Is the built-in tab tool for this key there (for an old page key: and its button)?
function _builtin(key) {
  const tool = TOOL_BY_KEY[key];
  if (!tool || tool.mod || tool.moved) return false;
  if (!Object.prototype.hasOwnProperty.call(LEGACY_PAGES, key)) return true;
  return ModLinks.builtinAvailable(key);
}
// An opened email is its own window (#email-reader-<n>) and its own tab.
const READER_PREFIX = 'email-reader-';
// The outer elements of every tool, for telling which DOM changes may have
// opened or closed one (see _mayOpenOrClose).
const ROOT_SEL = [...TOOLS.map(t => t.id ? '#' + t.id : t.sel.split(':')[0]),
  '#notes-pane-backdrop', `[id^="${READER_PREFIX}"]`].join(', ');

// ── State ────────────────────────────────────────────────────────────────
// tabs: [{ id, kind: 'home'|'chat'|'tool', sid?, view?, key?, title? }]
// A chat tab's `view` is the thread of it on screen, when not the chat itself
// (threads live under their chat's tab, chatThreadTabs.js).
// left/right: the tab shown in each pane (right is null unless split).
let S = { tabs: [{ id: 'home', kind: 'home' }], left: 'home', right: null, focus: 'left', ratio: 0.5 };
let _mru = ['home'];
let _mounted = false;
let _layoutKey = '';
let _seenSid;               // last session id the poll saw
let _openingTool = null;    // a dormant tab reopening its tool, let its click through
const _asked = new Map();   // tool tab id -> when its button was clicked
let _frontAt = 0;           // when a tool last came to the front by itself
const _els = new Map();     // tool tab id -> its element while open

function _save() {
  try {
    const tabs = S.tabs.filter(t => t.kind !== 'tool' || !t.id.startsWith('tool:' + READER_PREFIX))
      .map(({ id, kind, sid, view, key, title, legacy }) => ({ id, kind, sid, view, key, title, legacy }));
    const ok = (id) => tabs.some(t => t.id === id);
    localStorage.setItem(LS_KEY, JSON.stringify({
      tabs, left: ok(S.left) ? S.left : 'home', right: ok(S.right) ? S.right : null,
      focus: S.focus, ratio: S.ratio,
    }));
  } catch {}
}

function _load() {
  try {
    const v = JSON.parse(localStorage.getItem(LS_KEY));
    if (!v || !Array.isArray(v.tabs)) return;
    // Old page keys become the mod tab that replaces them, stay built-in, or
    // become the "moved" card; unknown tools are dropped (modLinksCore.js).
    const ids = new Map();
    const tabs = [];
    for (const t of v.tabs) {
      if (!t || !t.id || (t.kind !== 'chat' && t.kind !== 'tool')) continue;
      const n = t.kind === 'tool' ? mapSavedTab(t, ModPanel.replacements(), _builtin) : t;
      if (!n || tabs.some(x => x.id === n.id)) { ids.set(t.id, n ? n.id : null); continue; }
      ids.set(t.id, n.id);
      tabs.push(n);
    }
    S.tabs = [{ id: 'home', kind: 'home' }, ...tabs];
    const ok = (id) => S.tabs.some(t => t.id === id);
    // A tool tab in front that can't come back (its tool is gone; a mod tab
    // waits for the mod list in reopenShown) leaves Home in front, not a
    // blank page.
    const restorable = (id) => {
      const t = S.tabs.find(x => x.id === id);
      if (!t) return false;
      if (t.kind !== 'tool') return true;
      return String(t.key || '').startsWith('mod:') || !!TOOL_BY_KEY[t.key];
    };
    const left = ids.get(v.left) || v.left;
    const right = ids.get(v.right) || v.right;
    S.left = restorable(left) ? left : 'home';
    S.right = restorable(right) && right !== S.left ? right : null;
    S.focus = v.focus === 'right' && S.right ? 'right' : 'left';
    S.ratio = Math.min(0.75, Math.max(0.25, +v.ratio || 0.5));
  } catch {}
}

// A split side never gets narrower than a composer can use: 25% to 75%, and
// at least MIN_PANE px each (a narrow window keeps the middle).
const MIN_PANE = 340;
function clampRatio(r, w) {
  const lo = Math.max(0.25, MIN_PANE / (w || 1));
  const hi = Math.min(0.75, 1 - lo);
  return lo > hi ? 0.5 : Math.min(hi, Math.max(lo, r));
}

const tab = (id) => S.tabs.find(t => t.id === id);
const activeId = () => (S.focus === 'right' && S.right) ? S.right : S.left;
const shown = () => [S.left, S.right].filter(Boolean);
const paneOf = (id) => id === S.left ? 'left' : (id === S.right ? 'right' : null);
// The chat tabs on screen. At most one is the real chat view (the one in
// <main>); when the split shows two, the other runs its own page in a pane
// (chatPane.js).
const shownChats = () => shown().map(tab).filter(t => t && t.kind === 'chat');
// The chat the real view (<main>) shows: when both panes hold a chat, the
// focused pane's (clicking a tab brings it to the front); else the only one.
const shownChat = () => {
  const chats = shownChats();
  if (chats.length <= 1) return chats[0] || null;
  const act = tab(activeId());
  return act && act.kind === 'chat' ? act : chats[0];
};
// The chat the pane shows: the other one of the two shown chat tabs.
const _frameChat = () => {
  const chats = shownChats();
  if (chats.length < 2) return null;
  const real = shownChat();
  return chats.find(t => t !== real) || null;
};

function _touch(id) {
  _mru = [id, ..._mru.filter(x => x !== id)];
}

// Rename a tab (a pending new chat gets its session id, or the pane's chat
// changes): the panes and the MRU keep pointing at the tab.
function _retab(t, newId) {
  if (!t || t.id === newId) return;
  if (S.left === t.id) S.left = newId;
  if (S.right === t.id) S.right = newId;
  _mru = _mru.map(x => x === t.id ? newId : x);
  t.id = newId;
}

// Put a tab in front, in the focused pane (or `pane`). A chat going into a
// pane that already shows a different chat leaves that chat in place: the
// pane runs its own page for it (chatPane.js), and the focused pane is the
// one that owns the real chat view in <main>.
function show(id, pane) {
  const t = tab(id);
  if (!t) return;
  if (paneOf(id) && !pane) { S.focus = paneOf(id); _touch(id); apply(); return; }
  pane = pane || (S.right ? S.focus : 'left');
  if (pane === 'right' && isPhone()) pane = 'left';
  const other = pane === 'left' ? 'right' : 'left';
  if (S[other] === id) S[other] = S[pane] || _fallback([id]);   // swap sides
  S[pane] = id;
  if (S.right && S.right === S.left) S.right = null;
  if (!S.right) S.focus = 'left'; else S.focus = pane;
  _touch(id);
  apply();
}

// Most recently used tab not in `exclude`, else Home. A tool tab restored
// after a reload whose tool isn't open yet would come up blank, so it's skipped.
function _fallback(exclude, { noChat = false } = {}) {
  return _mru.find(x => {
    const t = tab(x);
    if (exclude.includes(x) || !t || (noChat && t.kind === 'chat')) return false;
    return t.kind !== 'tool' || _els.has(x);
  }) || 'home';
}

function addTab(t, { after = activeId(), front = true } = {}) {
  if (!tab(t.id)) {
    const i = S.tabs.findIndex(x => x.id === after);
    S.tabs.splice(i < 0 ? S.tabs.length : i + 1, 0, t);
  }
  if (front) show(t.id); else apply();      // apply docks a background tool away at once
}

function closeTab(id, { fromTool = false } = {}) {
  const t = tab(id);
  if (!t || t.kind === 'home') return;
  const pane = paneOf(id);
  S.tabs = S.tabs.filter(x => x.id !== id);
  _mru = _mru.filter(x => x !== id);
  if (pane) {
    const other = pane === 'left' ? S.right : S.left;
    if (pane === 'right') { S.right = null; S.focus = 'left'; }
    else if (S.right) { S.left = S.right; S.right = null; S.focus = 'left'; }
    else S.left = _fallback([id, other]);
  }
  if (t.kind === 'tool' && !fromTool) _closeTool(id);
  apply();
}

// ── Tools ────────────────────────────────────────────────────────────────
function _findToolEl(tool) {
  if (tool.id) return document.getElementById(tool.id);
  try { return document.querySelector(tool.sel); } catch { return null; }
}

function _isOpenEl(el) {
  if (!el || !el.isConnected) return false;
  if (el.classList.contains('hidden') || el.classList.contains('modal-minimized')) return false;
  if (el.style.display === 'none') return false;
  return true;
}

function _winOf(el, key) {
  const tool = TOOL_BY_KEY[key];
  const sel = tool ? tool.win : '.modal-content';
  if (sel === null) return el;
  return el.querySelector(sel === undefined ? '.modal-content' : sel) || el;
}

function _closeTool(id) {
  const el = _els.get(id);
  _els.delete(id);
  if (!el || !el.isConnected) return;
  _undock(el);
  const tool = TOOL_BY_KEY[id.slice('tool:'.length)];
  if (tool && tool.close) { tool.close().catch(() => el.remove()); return; }
  const btn = el.querySelector('.close-btn, .modal-close, .bg-close, [data-close], .notes-close-btn, .email-reader-close, [aria-label^="Close"]');
  if (btn) btn.click();
  else { el.classList.add('hidden'); }
}

function _readerTitle(el) {
  const h = el.querySelector('.email-reader-subject, .modal-header h3, .modal-header h2, .modal-header .modal-title, h3, h2');
  const s = (h && h.textContent || '').trim().replace(/\s+/g, ' ');
  return s ? s.slice(0, 60) : 'Email';
}

// Called on DOM changes: open tools get a tab, closed ones lose theirs.
function scanTools() {
  if (!_mounted) return;
  let changed = false;
  const seen = new Set();
  for (const tool of TOOLS) {
    const el = _findToolEl(tool);
    const id = 'tool:' + tool.key;
    if (_isOpenEl(el)) {
      seen.add(id);
      if (_els.get(id) !== el) { _els.set(id, el); changed = true; }
      if (!tab(id)) {
        // A slow tool (the browser connects first) that shows up after
        // another tool was opened goes in as a background tab.
        const late = _asked.has(id) && _frontAt > _asked.get(id);
        _asked.delete(id);
        if (!late) _frontAt = Date.now();
        el._wsKnown = true;
        addTab({ id, kind: 'tool', key: tool.key }, { front: !late });
        return;
      }
      if (tool.title) {
        const tt = tool.title(el);
        const t = tab(id);
        if (t && tt !== t.title) { t.title = tt; changed = true; }
      }
      if (_openingTool === id || !el._wsKnown) { el._wsKnown = true; _openingTool = null; if (!paneOf(id)) { show(id); return; } }
    } else if (_els.has(id)) {
      // Closed by the tool itself.
      if (el) _undock(el);
      _els.delete(id);
      el && (el._wsKnown = false);
      closeTab(id, { fromTool: true });
      return;
    }
  }
  document.querySelectorAll(`[id^="${READER_PREFIX}"]`).forEach(el => {
    if (!el.classList.contains('modal') && !el.querySelector('.modal-content')) return;
    const id = 'tool:' + el.id;
    if (!_isOpenEl(el)) return;
    seen.add(id);
    if (_els.get(id) !== el) { _els.set(id, el); changed = true; }
    if (!tab(id)) { addTab({ id, kind: 'tool', key: 'reader', title: _readerTitle(el) }); return; }
    if (!el._wsKnown) { el._wsKnown = true; if (!paneOf(id)) { show(id); return; } }
  });
  for (const id of [..._els.keys()]) {
    if (id.startsWith('tool:' + READER_PREFIX) && !seen.has(id)) {
      _els.delete(id);
      closeTab(id, { fromTool: true });
      return;
    }
  }
  if (changed) apply();
}

function _dock(el, key, pane) {
  if (el.classList.contains('modal-right-docked') || el.classList.contains('modal-left-docked')) {
    try { clearRightDock(el); } catch {}
  }
  // Coming in (opened, back from behind another tab, or to the other pane):
  // no transition from the old geometry to the page (workspace.css).
  if (!el.classList.contains('ws-docked') || el.classList.contains('ws-away') || el.dataset.wsPane !== pane) {
    el.classList.add('ws-docking');
    clearTimeout(el._wsDockT);
    el._wsDockT = setTimeout(() => requestAnimationFrame(() => requestAnimationFrame(() => el.classList.remove('ws-docking'))), 0);
  }
  el.classList.add('ws-docked');
  el.classList.remove('ws-away');
  el.dataset.wsPane = pane;
  _dropForcedZ(el);
  const win = _winOf(el, key);
  win.classList.add('ws-win');
  el._wsWin = win;
}

function _away(el) {
  el.classList.add('ws-docked', 'ws-away');
  _dropForcedZ(el);
}

// The page's stacking comes from workspace.css. modalManager pins an inline
// `z-index: N !important` on open, which would beat it, so drop that. Don't
// set an inline z-index here: ui.js re-promotes any modal whose inline
// z-index isn't its counter on every style change, and a value it can't
// overwrite (an !important one) makes that spin forever.
function _dropForcedZ(el) {
  if (el.style.getPropertyPriority('z-index') === 'important') el.style.removeProperty('z-index');
}

function _undock(el) {
  el.classList.remove('ws-docked', 'ws-away', 'ws-docking');
  delete el.dataset.wsPane;
  if (el._wsWin) el._wsWin.classList.remove('ws-win');
}

// ── Chats ────────────────────────────────────────────────────────────────
const SM = () => window.sessionModule;
const _sessionName = (sid) => {
  const s = (SM()?.getSessions?.() || []).find(x => x.id === sid);
  return s ? (s.name || 'Untitled chat') : null;
};

// A thread's top-level chat (sessions carry parent_session_id).
function _rootSid(sid) {
  const list = SM()?.getSessions?.() || [];
  let cur = sid;
  for (let i = 0; i < 12 && cur; i++) {
    const s = list.find(x => x.id === cur);
    if (!s || !s.parent_session_id) break;
    cur = s.parent_session_id;
  }
  return cur;
}

function _openChatTab(sid) {
  // A thread opens in its chat's tab, never a tab of its own.
  const root = sid ? _rootSid(sid) : sid;
  const existing = S.tabs.find(t => t.kind === 'chat' && t.sid === root);
  if (existing) {
    existing.view = root !== sid ? sid : undefined;
    show(existing.id, paneOf(shownChat()?.id) || undefined);
    return;
  }
  if (root !== sid) {
    const pane = paneOf(shownChat()?.id) || undefined;
    const i = S.tabs.findIndex(x => x.id === activeId());
    S.tabs.splice(i < 0 ? S.tabs.length : i + 1, 0, { id: 'chat:' + root, kind: 'chat', sid: root, view: sid });
    show('chat:' + root, pane);
    return;
  }
  const cur = shownChat();
  if (cur && !cur.sid && sid) {                 // the pending new chat got its id
    cur.sid = sid; cur.id = 'chat:' + sid;
    S.left = S.left === 'chat:new' ? cur.id : S.left;
    S.right = S.right === 'chat:new' ? cur.id : S.right;
    _mru = _mru.map(x => x === 'chat:new' ? cur.id : x);
    apply();
    return;
  }
  const t = { id: sid ? 'chat:' + sid : 'chat:new', kind: 'chat', sid: sid || null };
  if (tab(t.id)) { show(t.id); return; }
  const pane = paneOf(cur?.id) || undefined;
  if (!tab(t.id)) {
    const i = S.tabs.findIndex(x => x.id === activeId());
    S.tabs.splice(i < 0 ? S.tabs.length : i + 1, 0, t);
  }
  show(t.id, pane);
}

function _pollSession() {
  if (!_mounted || !SM()) return;
  _pruneDeadChats();
  const cur = SM().getCurrentSessionId?.() || null;
  if (cur === _seenSid) { _refreshTitles(); return; }
  const first = _seenSid === undefined;
  _seenSid = cur;
  if (first) {
    // Page load: keep the restored layout; the open chat just gets a tab.
    const want = shownChat();
    const wantSid = want && (want.view || want.sid);
    if (wantSid && wantSid !== cur) { SM().selectSession(wantSid); _seenSid = wantSid; }
    else if (cur && !S.tabs.some(t => t.sid === cur || t.view === cur)) {
      const root = _rootSid(cur);
      const t = S.tabs.find(x => x.kind === 'chat' && x.sid === root);
      if (t) t.view = cur;
      else addTab({ id: 'chat:' + root, kind: 'chat', sid: root, view: root !== cur ? cur : undefined }, { front: false });
    }
    _refreshTitles();
    apply();
    return;
  }
  _openChatTab(cur);
}

function _refreshTitles() {
  let dirty = false;
  for (const t of S.tabs) {
    if (t.kind !== 'chat') continue;
    const name = t.sid ? _sessionName(t.sid) : 'New chat';
    if (name && name !== t.title) { t.title = name; dirty = true; }
  }
  if (dirty) { renderTabs(); _save(); }
}

// Bring the chat view to the chat tab that is in front.
function _syncChatView() {
  const c = shownChat();
  if (!c || !SM()) return;
  const cur = SM().getCurrentSessionId?.() || null;
  const want = c.view || c.sid;
  if (want && want !== cur) { _seenSid = want; SM().selectSession(want); }
  else if (!c.sid && cur) { _seenSid = null; document.getElementById('rail-new-session')?.click(); }
}

// A chat the panes still show may no longer exist (deleted, or a different
// account's): once the session list is known, close its tab so both panes
// keep only live chats. The list is empty until /api/sessions arrives, so
// nothing is pruned before then.
function _pruneDeadChats() {
  const list = SM()?.getSessions?.() || [];
  if (!list.length) return;
  const live = (id) => list.some(s => s.id === id);
  for (const t of [...S.tabs]) {
    if (t.kind !== 'chat' || !t.sid) continue;
    if (live(t.sid) || (t.view && live(t.view))) continue;
    closeTab(t.id);
  }
}

// A thread link followed inside the pane (its page posts it up, the way the
// thread pane does): the pane's tab follows the link it was given.
function _onPaneThread(action, id) {
  const t = _frameChat();
  if (!t || !t.sid) return;
  const root = _rootSid(id) || t.sid;
  if (root === t.sid) {
    // A thread of the pane's own chat: it is the tab's view, like in front.
    t.view = id !== t.sid ? id : undefined;
  } else {
    _retab(t, 'chat:' + root);
    t.sid = root;
    t.view = id !== root ? id : undefined;
  }
  _refreshTitles();
  apply();
}

// ── Layout ───────────────────────────────────────────────────────────────
function layout() {
  if (!_mounted) return;
  const main = document.getElementById('chat-container');
  if (!main) return;
  const cs = getComputedStyle(main);
  const r = main.getBoundingClientRect();
  // Phones: the sidebar is an overlay, so the stage is the whole width (main
  // itself is squeezed while the sidebar slides over it).
  const phone = isPhone();
  const x = phone ? 0 : Math.round(r.left - (parseFloat(cs.marginLeft) || 0));
  const w = phone ? document.documentElement.clientWidth : Math.round(r.right + (parseFloat(cs.marginRight) || 0)) - x;
  const root = document.documentElement.style;
  const split = !!S.right && !isPhone();
  const lw = split ? Math.round(w * clampRatio(S.ratio, w)) : w;
  root.setProperty('--ws-x', x + 'px');
  root.setProperty('--ws-w', w + 'px');
  root.setProperty('--ws-lw', lw + 'px');
  // Room for the fixed sidebar buttons that sit over the top-left corner.
  // (The phone menu button can sit on either side, see sidebar-layout.js.)
  let lead = 0, trail = 0;
  for (const bid of ['mobile-menu-btn', 'hamburger-btn']) {
    const b = document.getElementById(bid);
    if (!b) continue;
    const br = b.getBoundingClientRect();
    if (!br.width || getComputedStyle(b).display === 'none' || getComputedStyle(b).visibility === 'hidden') continue;
    if (br.top > TABBAR_H + 10) continue;
    if (br.left + br.width / 2 < x + w / 2) lead = Math.max(lead, Math.round(br.right - x + 6));
    else trail = Math.max(trail, Math.round(x + w - br.left + 6));
  }
  root.setProperty('--ws-lead', lead + 'px');
  root.setProperty('--ws-trail', trail + 'px');
  const c = shownChat();
  const pane = c ? paneOf(c.id) : null;
  main.style.setProperty('margin-left', split && pane === 'right' ? lw + 'px' : '0px', 'important');
  main.style.setProperty('margin-right', split && pane === 'left' ? (w - lw) + 'px' : '0px', 'important');
  // Things pinned to the chat (the scroll-to-bottom button in index.html)
  // measure the composer, which moves here without resizing.
  const key = [x, w, lw, pane, !!c].join(',');
  if (key !== _layoutKey) {
    _layoutKey = key;
    window.dispatchEvent(new CustomEvent('odysseus:ws-layout'));
  }
}

function apply() {
  if (!_mounted) return;
  if (S.right && isPhone()) { S.right = null; S.focus = 'left'; }
  const html = document.documentElement;
  const c = shownChat();
  html.classList.toggle('ws-no-chat', !c);
  html.classList.toggle('ws-split', !!S.right);
  html.dataset.wsChatPane = c ? paneOf(c.id) : '';
  html.dataset.wsFocus = S.focus;
  // Home
  const home = document.getElementById('ws-home');
  if (home) {
    const hp = paneOf('home');
    home.hidden = !hp;
    home.dataset.wsPane = hp || '';
    if (hp) Home.refresh();
  }
  // Tools
  for (const [id, el] of _els) {
    const t = tab(id);
    if (!t || !el.isConnected) continue;
    const p = paneOf(id);
    if (p) _dock(el, t.key, p); else _away(el);
  }
  _syncChatView();
  // The second chat's pane: the other of the two shown chats, as its own page
  // in the other pane (chatPane.js). One chat on screen: no pane.
  {
    const f = _frameChat();
    let name = null;
    if (f) {
      name = f.view ? (_sessionName(f.view) || f.title) : (f.title || _sessionName(f.sid));
    }
    ChatPane.sync({ frame: f, name: name || (f ? 'Chat' : null), pane: f ? paneOf(f.id) : null });
  }
  renderTabs();
  layout();
  _save();
}

// ── Tab bar ──────────────────────────────────────────────────────────────
let _bar;

function _label(t) {
  if (t.kind === 'home') return 'Home';
  if (t.kind === 'chat') return t.title || (t.sid ? 'Chat' : 'New chat');
  if (t.key === 'reader') return t.title || 'Email';
  if (TOOL_BY_KEY[t.key]?.title && t.title) return t.title;
  return TOOL_BY_KEY[t.key]?.label || 'Tool';
}
function _icon(t) {
  if (t.kind === 'home') return ICONS.home;
  if (t.kind === 'chat') return ICONS.chat;
  if (t.key === 'reader') return ICONS.mail;
  return ICONS[TOOL_BY_KEY[t.key]?.icon] || ICONS.plus;
}

const _reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

// Keyed render: tabs keep their elements across updates, so a new tab can
// grow in (.ws-tab-enter) and a closed one shrink out (.ws-tab-leave), and
// the active state can transition (workspace.css).
function renderTabs() {
  if (!_bar) return;
  const list = _bar.querySelector('.ws-tabs');
  const act = activeId();
  const first = !list.querySelector('.ws-tab');
  const live = new Map([...list.querySelectorAll('.ws-tab:not(.ws-tab-leave)')].map(el => [el.dataset.tab, el]));
  let prev = null;
  for (const t of S.tabs) {
    let el = live.get(t.id);
    live.delete(t.id);
    if (!el) {
      el = document.createElement('div');
      el.setAttribute('role', 'tab');
      el.dataset.tab = t.id;
      el.innerHTML = '<span class="ws-tab-ico"></span><span class="ws-tab-label"></span>'
        + (t.kind === 'home' ? '' : '<span class="ws-tab-x" role="button" title="Close">×</span>');
      if (!first && !_reducedMotion()) {
        el._wsEnter = true;
        el.addEventListener('animationend', () => { el._wsEnter = false; el.classList.remove('ws-tab-enter'); }, { once: true });
      }
    }
    const p = paneOf(t.id);
    el.className = ['ws-tab', t.kind === 'home' ? 'ws-tab-home' : '', t.id === act ? 'active' : '', p ? 'shown' : '',
      p && S.right ? 'in-' + p : '', el._wsEnter ? 'ws-tab-enter' : ''].filter(Boolean).join(' ');
    const lbl = _label(t);
    const icon = _icon(t);
    if (el._wsIcon !== icon) { el.querySelector('.ws-tab-ico').innerHTML = icon; el._wsIcon = icon; }
    const lblEl = el.querySelector('.ws-tab-label');
    if (lblEl.textContent !== lbl) lblEl.textContent = lbl;
    el.title = lbl;
    el.tabIndex = t.id === act ? 0 : -1;
    el.setAttribute('aria-selected', String(t.id === act));
    el.setAttribute('draggable', String(t.kind !== 'home'));
    el.querySelector('.ws-tab-x')?.setAttribute('aria-label', 'Close ' + lbl);
    const ref = prev ? prev.nextSibling : list.firstChild;
    if (el !== ref) list.insertBefore(el, ref);
    prev = el;
  }
  for (const el of live.values()) {
    if (_reducedMotion()) { el.remove(); continue; }
    el.classList.remove('active', 'ws-tab-enter');
    el.classList.add('ws-tab-leave');
    el.removeAttribute('role');
    setTimeout(() => el.remove(), 180);
  }
  _bar.querySelector('.ws-split-btn').classList.toggle('active', !!S.right);
  _bar.querySelector('.ws-split-btn').setAttribute('aria-pressed', S.right ? 'true' : 'false');
  const a = list.querySelector('.ws-tab.active');
  if (a && a.scrollIntoView) a.scrollIntoView({ block: 'nearest', inline: 'nearest' });
}

function toggleSplit() {
  if (S.right) { S.right = null; S.focus = 'left'; apply(); return; }
  if (isPhone()) return;
  const other = _fallback([S.left]);
  if (other === S.left) return;
  const keep = S.left && tab(S.left)?.kind === 'chat';
  show(other, 'right');
  // The chat that was in front stays the main one; the one opened beside it
  // takes the pane (clicking its tab brings it to the front, as usual).
  if (keep) { S.focus = 'left'; apply(); }
}

// `items`: {label, icon, run}, '-' for a line, or {group, items} for a
// labeled block (the launcher's tool groups, laid out side by side).
const _esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function _menu(x, y, items, cls = '') {
  _closeMenu();
  const m = document.createElement('div');
  m.className = 'ws-menu' + (cls ? ' ' + cls : '');
  m.setAttribute('role', 'menu');
  const flat = [];
  const btn = (it) => `<button type="button" role="menuitem" data-i="${flat.push(it) - 1}"${it.title ? ` title="${_esc(it.title)}"` : ''}>${it.icon || ''}<span>${it.label}</span>${it.badge ? `<span class="ws-menu-badge">${_esc(it.badge)}</span>` : ''}</button>`;
  let html = '', groups = '';
  const flush = () => { if (groups) { html += `<div class="ws-menu-groups">${groups}</div>`; groups = ''; } };
  for (const it of items) {
    if (it && it.group) {
      groups += `<div class="ws-menu-group" role="group" aria-label="${it.group}"><div class="ws-menu-head">${it.group}</div>${it.items.map(btn).join('')}</div>`;
      continue;
    }
    flush();
    html += it === '-' ? '<div class="ws-menu-sep"></div>' : btn(it);
  }
  flush();
  m.innerHTML = html;
  items = flat;
  document.body.appendChild(m);
  const r = m.getBoundingClientRect();
  m.style.left = Math.max(6, Math.min(x, innerWidth - r.width - 6)) + 'px';
  m.style.top = Math.max(6, Math.min(y, innerHeight - r.height - 6)) + 'px';
  m.addEventListener('click', e => {
    const b = e.target.closest('[data-i]');
    if (!b) return;
    _closeMenu();
    items[+b.dataset.i].run();
  });
  m.querySelector('button')?.focus();
  setTimeout(() => {
    if (!m.isConnected) return;                   // closed (or unmounted) already
    document.addEventListener('pointerdown', _menuAway, true);
    document.addEventListener('keydown', _menuKey, true);
  });
}
function _menuAway(e) { if (!e.target.closest('.ws-menu')) _closeMenu(); }
function _menuKey(e) {
  if (e.key === 'Escape') { e.stopPropagation(); _closeMenu(); }
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    const bs = [...document.querySelectorAll('.ws-menu button')];
    const i = bs.indexOf(document.activeElement);
    bs[(i + (e.key === 'ArrowDown' ? 1 : bs.length - 1)) % bs.length]?.focus();
    e.preventDefault();
  }
}
function _closeMenu() {
  document.querySelectorAll('.ws-menu').forEach(m => m.remove());
  document.removeEventListener('pointerdown', _menuAway, true);
  document.removeEventListener('keydown', _menuKey, true);
}

export function openTool(key) {
  const tool = TOOL_BY_KEY[key];
  if (!tool) return;
  const id = 'tool:' + key;
  if (_els.has(id)) { if (!tab(id)) addTab({ id, kind: 'tool', key }); else show(id); return; }
  const btn = tool.open && document.querySelector(tool.open);
  if (!btn && !tool.run) return;
  _openingTool = id;
  _asked.set(id, Date.now());
  if (btn) btn.click(); else tool.run();
}

// A mod's Workspace tabs (static/js/modPanel.js) are tab tools too, placed
// before Agents (whose selector would otherwise match their windows).
function _syncModTools(mods) {
  for (let i = TOOLS.length - 1; i >= 0; i--) {
    if (TOOLS[i].mod) { delete TOOL_BY_KEY[TOOLS[i].key]; TOOLS.splice(i, 1); }
  }
  const at = TOOLS.findIndex(t => t.key === 'agents');
  const add = [];
  for (const m of mods || []) {
    for (const t of m.tabs || []) {
      const key = ModPanel.tabKey(m.id, t.id);
      const k = `${m.id}:${t.id}`;
      add.push({ key, mod: m.id, label: t.title || m.name || m.id, icon: ICONS[t.icon] ? t.icon : 'mod',
        sel: `.bg-panel-backdrop[data-mod-tab="${CSS.escape(k)}"]`, win: '.bg-panel', run: () => ModPanel.open(m.id, t.id),
        close: async () => ModPanel.close(m.id, t.id) });
    }
  }
  TOOLS.splice(at < 0 ? TOOLS.length : at, 0, ...add);
  add.forEach(t => { TOOL_BY_KEY[t.key] = t; });
  if (_mounted && ModPanel.loaded()) _remapTabs();
  if (_mounted) renderTabs();
}

// The mod list changed: an old page's tab (the built-in page, or its "moved"
// card) whose replacing mod is now installed becomes that mod's tab, and a
// replacing mod's tab whose mod went away becomes the card again (or the
// built-in page, while it exists).
function _remapTabs() {
  let changed = false;
  for (const t of [...S.tabs]) {
    if (t.kind !== 'tool') continue;
    const key = String(t.key || '');
    // Only tabs an old page key is behind: the key itself, its card, or a mod tab that replaced it.
    if (!t.legacy && !key.startsWith('moved:') && !Object.prototype.hasOwnProperty.call(LEGACY_PAGES, key)) continue;
    const n = mapSavedTab(t, ModPanel.replacements(), _builtin, (k) => !!TOOL_BY_KEY[k]);
    if (!n || n.id === t.id) continue;
    const pane = paneOf(t.id);
    if (_els.has(t.id)) _closeTool(t.id);
    if (tab(n.id)) { S.tabs = S.tabs.filter(x => x.id !== t.id); }
    else S.tabs = S.tabs.map(x => (x.id === t.id ? n : x));
    if (S.left === t.id) S.left = n.id;
    if (S.right === t.id) S.right = n.id === S.left ? null : n.id;
    _mru = _mru.map(x => (x === t.id ? n.id : x));
    changed = true;
    if (pane) setTimeout(() => activate(n.id), 0);
  }
  if (changed) { _save(); apply(); }
}

export function newChat() {
  document.getElementById('rail-new-session')?.click();
  // Already on a blank chat: the session id doesn't change, so reveal it.
  setTimeout(() => { if (!(SM()?.getCurrentSessionId?.())) _openChatTab(null); }, 60);
}

// The "+" menu: New chat and Inbox, then every tool in the sidebar's groups
// (toolPages.js), then Settings. A tool whose sidebar button is hidden
// (admin only, or turned off in Customize UI) isn't offered.
function _launcher(anchor) {
  const r = anchor.getBoundingClientRect();
  const offer = (p) => {
    if (!ToolPages.isAvailable(p)) return false;
    const b = document.querySelector(p.open);
    return !!b && b.style.display !== 'none';
  };
  const item = (p) => ({
    label: p.label,
    icon: ICONS[(p.tab && TOOL_BY_KEY[p.tab]?.icon) || ICON_FOR[p.key]] || ICONS.plus,
    run: () => ((p.tab && TOOL_BY_KEY[p.tab]) ? openTool(p.tab) : ToolPages.openPage(p)),
  });
  const items = [{ label: 'New chat', icon: ICONS.chat, run: newChat }];
  const email = ToolPages.page('email');
  if (offer(email)) items.push({ ...item(email), label: 'Inbox' });
  // Mod tabs go in the group their manifest (or Settings > Mods) gives them,
  // after the page they name or at the end of it; ModPanel.nav() is in order.
  const modNav = ModPanel.nav().filter(n => TOOL_BY_KEY[ModPanel.tabKey(n.mod, n.tab)]);
  const modItem = (n) => {
    const t = TOOL_BY_KEY[ModPanel.tabKey(n.mod, n.tab)];
    return { label: _esc(t.label), icon: ICONS[t.icon] || ICONS.mod, badge: 'mod', title: `${t.label} (a mod)`,
      run: () => openTool(t.key) };
  };
  const groups = [...ToolPages.GROUPS, { id: 'mods', label: 'Mods' }];
  const groupOf = (n) => (groups.some(x => x.id === n.section) ? n.section : 'mods');
  for (const g of groups) {
    const inGroup = modNav.filter(n => groupOf(n) === g.id);
    const pages = ToolPages.pagesIn(g.id);
    const out = [];
    for (const p of pages) {
      if (offer(p)) out.push(item(p));
      out.push(...inGroup.filter(n => n.after === p.key).map(modItem));
    }
    out.push(...inGroup.filter(n => !pages.some(p => p.key === n.after)).map(modItem));
    if (out.length) items.push({ group: g.label, items: out });
  }
  const settings = ToolPages.page('settings');
  if (document.querySelector(settings.open)) items.push('-', item(settings));
  _menu(r.left, r.bottom + 4, items, 'ws-launcher');
}

function _tabMenu(id, x, y) {
  const t = tab(id);
  if (!t) return;
  const items = [];
  if (!isPhone()) {
    items.push({ label: paneOf(id) === 'right' ? 'Move to the left' : 'Open to the side', icon: ICONS.split,
      run: () => {
        if (paneOf(id) === 'right') { const l = S.left; S.left = id; S.right = l; S.focus = 'left'; apply(); }
        else if (paneOf(id) === 'left' && S.right) { const r = S.right; S.right = id; S.left = r; S.focus = 'right'; apply(); }
        else if (paneOf(id) === 'left') {
          const l = S.left;
          // A chat in the left pane takes the other pane when it is moved
          // aside; a non-chat keeps the old fallback.
          if (tab(l)?.kind === 'chat') { S.right = l; S.left = id; S.focus = 'right'; apply(); }
          else { S.left = _fallback([id]); show(id, 'right'); }
        }
        else show(id, 'right');
      } });
  }
  if (t.kind !== 'home') {
    items.push({ label: 'Close tab', run: () => closeTab(id) });
    items.push({ label: 'Close other tabs', run: () => {
      for (const o of S.tabs.filter(o => o.id !== id && o.kind !== 'home')) closeTab(o.id);
    } });
  }
  if (items.length) _menu(x, y, items);
}

function _buildBar() {
  _bar = document.createElement('div');
  _bar.id = 'ws-tabbar';
  _bar.className = 'ws-tabbar';
  _bar.innerHTML = `
    <div class="ws-tabs" role="tablist" aria-label="Open tabs"></div>
    <button type="button" class="ws-bar-btn ws-new-btn" title="New tab" aria-label="New tab" aria-haspopup="menu">${ICONS.plus}</button>
    <span class="ws-bar-fill"></span>
    <button type="button" class="ws-bar-btn ws-split-btn" title="Split view" aria-label="Split view" aria-pressed="false">${ICONS.split}</button>`;
  document.body.appendChild(_bar);
  const list = _bar.querySelector('.ws-tabs');
  list.addEventListener('click', e => {
    const el = e.target.closest('.ws-tab');
    if (!el) return;
    if (e.target.closest('.ws-tab-x')) { closeTab(el.dataset.tab); return; }
    activate(el.dataset.tab);
  });
  list.addEventListener('auxclick', e => {
    const el = e.target.closest('.ws-tab');
    if (el && e.button === 1) { e.preventDefault(); closeTab(el.dataset.tab); }
  });
  list.addEventListener('mousedown', e => { if (e.button === 1) e.preventDefault(); });
  list.addEventListener('contextmenu', e => {
    const el = e.target.closest('.ws-tab');
    if (!el) return;
    e.preventDefault();
    _tabMenu(el.dataset.tab, e.clientX, e.clientY);
  });
  list.addEventListener('keydown', e => {
    const el = e.target.closest('.ws-tab');
    if (!el) return;
    const tabs = [...list.querySelectorAll('.ws-tab')];
    const i = tabs.indexOf(el);
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      const n = tabs[(i + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
      n.focus(); e.preventDefault();
    } else if (e.key === 'Enter' || e.key === ' ') {
      activate(el.dataset.tab); e.preventDefault();
    } else if (e.key === 'Delete') {
      closeTab(el.dataset.tab); e.preventDefault();
    } else if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) {
      const r = el.getBoundingClientRect(); _tabMenu(el.dataset.tab, r.left, r.bottom); e.preventDefault();
    }
  });
  // Drag to reorder.
  let dragId = null;
  list.addEventListener('dragstart', e => {
    const el = e.target.closest('.ws-tab');
    if (!el || el.dataset.tab === 'home') { e.preventDefault(); return; }
    dragId = el.dataset.tab;
    e.dataTransfer.effectAllowed = 'move';
    try { e.dataTransfer.setData('text/plain', dragId); } catch {}
    el.classList.add('dragging');
  });
  list.addEventListener('dragover', e => {
    if (!dragId) return;
    e.preventDefault();
    const el = e.target.closest('.ws-tab');
    if (!el || el.dataset.tab === dragId || el.dataset.tab === 'home') return;
    const r = el.getBoundingClientRect();
    const from = S.tabs.findIndex(t => t.id === dragId);
    const [moved] = S.tabs.splice(from, 1);
    let to = S.tabs.findIndex(t => t.id === el.dataset.tab);
    if (e.clientX > r.left + r.width / 2) to += 1;
    S.tabs.splice(Math.max(1, to), 0, moved);
    renderTabs();
    list.querySelector(`[data-tab="${CSS.escape(dragId)}"]`)?.classList.add('dragging');
  });
  list.addEventListener('dragend', () => { dragId = null; renderTabs(); _save(); });
  // Wheel scrolls the strip sideways.
  list.addEventListener('wheel', e => {
    if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) { list.scrollLeft += e.deltaY; e.preventDefault(); }
  }, { passive: false });
  _bar.querySelector('.ws-new-btn').addEventListener('click', e => _launcher(e.currentTarget));
  _bar.querySelector('.ws-split-btn').addEventListener('click', toggleSplit);
}

// Split divider: drag to resize the two panes.
let _div;
function _buildDivider() {
  _div = document.createElement('div');
  _div.id = 'ws-divider';
  _div.className = 'ws-divider';
  _div.setAttribute('role', 'separator');
  _div.setAttribute('aria-orientation', 'vertical');
  _div.setAttribute('aria-label', 'Resize split');
  _div.tabIndex = 0;
  document.body.appendChild(_div);
  _div.addEventListener('pointerdown', e => {
    e.preventDefault();
    _div.setPointerCapture(e.pointerId);
    document.documentElement.classList.add('ws-resizing');
    const x0 = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--ws-x')) || 0;
    const w = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--ws-w')) || innerWidth;
    const move = (ev) => { S.ratio = clampRatio((ev.clientX - x0) / w, w); layout(); };
    const up = () => {
      _div.removeEventListener('pointermove', move);
      document.documentElement.classList.remove('ws-resizing');
      _save();
      window.dispatchEvent(new Event('resize'));
    };
    _div.addEventListener('pointermove', move);
    _div.addEventListener('pointerup', up, { once: true });
    _div.addEventListener('pointercancel', up, { once: true });
  });
  _div.addEventListener('keydown', e => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    const w = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--ws-w')) || innerWidth;
    S.ratio = clampRatio(S.ratio + (e.key === 'ArrowRight' ? 0.05 : -0.05), w);
    layout(); _save(); e.preventDefault();
  });
  _div.addEventListener('dblclick', () => { S.ratio = 0.5; layout(); _save(); });
}

export function activate(id) {
  const t = tab(id);
  if (!t) return;
  if (t.kind === 'tool' && !_els.has(id)) {
    // Restored after a reload: the tool isn't open yet.
    const tool = TOOL_BY_KEY[t.key];
    const btn = tool && tool.open && document.querySelector(tool.open);
    if (btn) { show(id); _openingTool = id; btn.click(); return; }
    if (tool && tool.run) { show(id); _openingTool = id; tool.run(); return; }
    if (String(t.key).startsWith('mod:')) {
      // The mod list may not have arrived yet.
      // A tab that replaced an old page and whose mod is gone is turned back
      // into the "moved" card by _remapTabs (then tab(id) is gone and this closes nothing).
      ModPanel.list().then((mods) => { _syncModTools(mods); TOOL_BY_KEY[t.key] ? activate(id) : closeTab(id); });
      return;
    }
    closeTab(id);
    return;
  }
  show(id);
}

// After a reload the tabs come back from localStorage, but a tool tab that was
// in front has no window yet: nothing would open it until it was clicked, so
// the page stayed blank (reported 2026-11-29). Called once the app is wired
// (app.js, after the sessions load): each shown tool tab without its window
// reopens its tool, or closes if it can't (then its pane falls back).
export function reopenShown() {
  if (!_mounted) return;
  const focus = S.focus;
  for (const id of shown()) {
    const t = tab(id);
    if (t && t.kind === 'tool' && !_els.has(id)) activate(id);
  }
  if (S.right && S.focus !== focus) { S.focus = focus; apply(); }
}

// A sidebar or rail button for a tool that already has a tab brings that tab
// to the front instead of toggling the tool shut.
function _interceptToolButtons(e) {
  if (!_mounted) return;
  const trigger = e.target.closest('button, .list-item, [role="button"], .section-header-flex');
  if (!trigger || trigger.closest('#ws-tabbar, .ws-menu, #ws-home')) return;
  for (const tool of TOOLS) {
    if (!tool.open) continue;
    let match = false;
    try { match = trigger.matches(tool.open); } catch {}
    if (!match) continue;
    const id = 'tool:' + tool.key;
    if (_openingTool === id) return;          // our own reopen click
    if (_els.has(id) && tab(id)) {
      e.stopImmediatePropagation();
      e.preventDefault();
      show(id);
      _closePhoneSidebar();
    } else {
      _openingTool = id;
      _asked.set(id, Date.now());
      _closePhoneSidebar();
    }
    return;
  }
  // Rail buttons proxy to the sidebar ones (app.js _railToolMap); map a few.
  const rail = { 'rail-calendar': 'calendar', 'rail-notes': 'notes', 'rail-tasks': 'tasks', 'rail-gallery': 'gallery',
    'rail-cookbook': 'cookbook', 'rail-research': 'research', 'rail-archive': 'library', 'rail-email': 'email',
    'rail-memory': 'memory', 'rail-theme': 'theme' }[trigger.id];
  if (rail && _els.has('tool:' + rail) && tab('tool:' + rail)) {
    e.stopImmediatePropagation(); e.preventDefault(); show('tool:' + rail);
  } else if (rail) {
    _openingTool = 'tool:' + rail;
    _asked.set('tool:' + rail, Date.now());
  }
}

function _closePhoneSidebar() {
  if (!isPhone()) return;
  setTimeout(() => {
    const sb = document.getElementById('sidebar');
    if (sb && (sb.classList.contains('open') || sb.classList.contains('mobile-open'))) {
      document.getElementById('mobile-backdrop')?.click();
    }
  }, 30);
}

// Clicking the chat that's already current still brings its tab forward.
function _onSidebarChatClick(e) {
  if (!_mounted) return;
  const row = e.target.closest('#session-list [data-session-id]');
  if (row) {
    const sid = row.dataset.sessionId;
    setTimeout(() => {
      if ((SM()?.getCurrentSessionId?.() || null) === sid) { _seenSid = sid; _openChatTab(sid); }
    }, 0);
    return;
  }
  if (e.target.closest('#sidebar-new-chat-btn, #sidebar-brand-btn, #rail-new-session')) {
    setTimeout(() => { if (!(SM()?.getCurrentSessionId?.())) { _seenSid = null; _openChatTab(null); } }, 60);
  }
}

// Workspace keyboard: Alt+1..9 picks a tab, Alt+W closes, Alt+\ splits.
function _onKey(e) {
  if (!_mounted || !e.altKey || e.ctrlKey || e.metaKey) return;
  if (/^[1-9]$/.test(e.key)) {
    const t = S.tabs[+e.key - 1];
    if (t) { activate(t.id); e.preventDefault(); }
  } else if (e.key === 'w' || e.key === 'W') {
    closeTab(activeId()); e.preventDefault();
  } else if (e.key === '\\') {
    toggleSplit(); e.preventDefault();
  }
}

// Docked windows are pages, not windows: no dragging them by the header.
function _blockDrag(e) {
  if (!_mounted) return;
  const head = e.target.closest('.ws-docked .modal-header, .ws-docked .notes-pane-header, .ws-docked .bg-panel-head, .ws-docked .theme-popup-header');
  if (!head) return;
  if (e.target.closest('button, input, select, textarea, a, [role="button"], [contenteditable]')) return;
  e.stopPropagation();
}

// A tool has to be docked before the browser paints it, or its first frames
// show the old floating window (centered, over a dimmed page) and then jump
// into the tab (reported 2026-10-01 as a flicker on every tab open). Observer
// callbacks run before the next paint, so a change to a tool's outer element
// is scanned right here; everything else waits for the debounced scan.
// `_burst` stops a scan that keeps changing what it watches from spinning.
let _burst = 0;
function _onMutations(recs) {
  if (_burst < 20 && recs.some(_mayOpenOrClose)) {
    if (!_burst++) setTimeout(() => { _burst = 0; });
    scanTools();
  }
  clearTimeout(_obs._t);
  _obs._t = setTimeout(scanTools, 30);
}

function _mayOpenOrClose(r) {
  const hit = (n) => n.nodeType === 1 && (n.matches(ROOT_SEL) || (r.type === 'childList' && !!n.querySelector(ROOT_SEL)));
  if (r.type === 'attributes') return hit(r.target);
  if (r.target.nodeType === 1 && r.target.matches(ROOT_SEL)) return true;   // a panel put into its backdrop
  for (const n of r.addedNodes) if (hit(n)) return true;
  for (const n of r.removedNodes) if (hit(n)) return true;
  return false;
}

let _obs, _poll, _ro;
function mount() {
  if (_mounted) return;
  _mounted = true;
  _load();
  _mru = [activeId(), ...S.tabs.map(t => t.id)];
  _buildBar();
  _buildDivider();
  Home.mount({ openChat: (sid) => { _seenSid = sid; SM()?.selectSession(sid); _openChatTab(sid); }, newChat, openTool });
  ChatPane.init({
    // The pane's header selector picks a chat for the pane only: the tab it
    // shows is re-pointed, the main view's chat is untouched.
    change: (sid) => {
      const t = _frameChat();
      if (!t || !sid || (t.sid === sid && !t.view)) return;
      const root = _rootSid(sid) || sid;
      // The pane picked the chat that is in the other pane: swap the two, so
      // the pick lands in the pane and the old one takes the other side.
      const real = shownChat();
      if (real && real !== t && (real.sid === root || real.view === sid)) {
        const p = paneOf(t.id);
        const other = p === 'left' ? 'right' : 'left';
        S[p] = real.id;
        S[other] = t.id;
        S.focus = p;
        apply();
        return;
      }
      _retab(t, 'chat:' + root);
      t.sid = root;
      t.view = root !== sid ? sid : undefined;
      _refreshTitles();
      apply();
    },
    // The pane's page tells us what it settled on (its own auto-select after
    // the chat it was given no longer exists): keep the tab in step.
    changed: (sid) => {
      const t = _frameChat();
      if (!t || !sid) return;
      const root = _rootSid(sid) || sid;
      const real = shownChat();
      if (real && real !== t && (real.sid === root || real.view === sid)) {
        // The pane's page fell back to a chat the other pane already shows
        // (its own was deleted): there is nothing left for the split to split.
        if (paneOf(t.id) === 'right') { S.right = null; S.focus = 'left'; }
        else { S.left = S.right || _fallback([t.id]); S.right = null; S.focus = 'left'; }
        apply();
        return;
      }
      if (root === t.sid) {
        if ((t.view || null) === (sid !== root ? sid : null)) return;
        t.view = sid !== root ? sid : undefined;
      } else {
        _retab(t, 'chat:' + root);
        t.sid = root;
        t.view = sid !== root ? sid : undefined;
      }
      _refreshTitles();
      apply();
    },
    thread: (action, id) => _onPaneThread(action, id),
    // "Only this": the pane's chat becomes the main view; the pane keeps a
    // chat if the other side held one, otherwise the split goes away.
    expand: () => {
      const t = _frameChat();
      if (!t) return;
      const p = paneOf(t.id);
      const keepId = p === 'right' ? S.left : S.right;
      const keep = keepId ? tab(keepId) : null;
      if (p === 'right') {
        S.right = keep && keep.kind === 'chat' ? keepId : null;
        S.left = t.id;
        S.focus = 'left';
      } else {
        S.left = keep && keep.kind === 'chat' ? keepId : 'home';
        S.right = t.id;
        S.focus = 'right';
      }
      if (!S.right) S.focus = 'left';
      apply();
    },
    // × on the pane's header: the split goes, the other side keeps its chat.
    close: () => {
      const t = _frameChat();
      if (!t) return;
      if (paneOf(t.id) === 'right') { S.right = null; S.focus = 'left'; }
      else { S.left = S.right || _fallback([t.id]); S.right = null; S.focus = 'left'; }
      apply();
    },
  });
  document.documentElement.classList.add('ws-on');
  _obs = new MutationObserver(_onMutations);
  _obs.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['class', 'style'] });
  _poll = setInterval(_pollSession, 500);
  _ro = new ResizeObserver(() => layout());
  _ro.observe(document.getElementById('chat-container'));
  _ro.observe(document.body);
  window.addEventListener('resize', _onResize);
  document.addEventListener('click', _interceptToolButtons, true);
  document.addEventListener('click', _onSidebarChatClick, true);
  document.addEventListener('keydown', _onKey);
  document.addEventListener('mousedown', _blockDrag, true);
  document.addEventListener('touchstart', _blockDrag, { capture: true, passive: true });
  _seenSid = undefined;
  scanTools();
  apply();
  _pollSession();
  ModPanel.list().then(_syncModTools);
}

ModPanel.onChange(_syncModTools);

function unmount() {
  if (!_mounted) return;
  _mounted = false;
  _obs?.disconnect(); clearInterval(_poll); _ro?.disconnect();
  window.removeEventListener('resize', _onResize);
  document.removeEventListener('click', _interceptToolButtons, true);
  document.removeEventListener('click', _onSidebarChatClick, true);
  document.removeEventListener('keydown', _onKey);
  document.removeEventListener('mousedown', _blockDrag, true);
  document.removeEventListener('touchstart', _blockDrag, { capture: true });
  for (const el of _els.values()) _undock(el);
  _els.clear();
  _bar?.remove(); _bar = null;
  _div?.remove(); _div = null;
  _closeMenu();
  Home.unmount();
  ChatPane.destroy();
  const html = document.documentElement;
  html.classList.remove('ws-on', 'ws-no-chat', 'ws-split');
  const main = document.getElementById('chat-container');
  if (main) { main.style.removeProperty('margin-left'); main.style.removeProperty('margin-right'); }
}

function _onResize() { if (S.right && isPhone()) apply(); else layout(); }

function sync() { if (isOn()) mount(); else unmount(); }

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', sync, { once: true });
else sync();
window.addEventListener('odysseus:ui-design', sync);

export default { activate, openTool, newChat, reopenShown };
