// static/js/deviceLocation.js
//
// "Share this device's location": opt-in, per device, off by default. While
// it is on and a page of the app is open (the full app or /fast), the
// browser's position goes to the server every few minutes, or sooner after a
// real move, and the server keeps only the newest one per device
// (src/user_location.py). Asking "how long from here to X" then starts from
// the device the message came from. Turning it off stops the updates and
// deletes this device's position on the server.
//
// Used by the full app (index.html loads it; Settings > Devices > Location)
// and by /fast (static/js/fast/app.js). No other imports, so /fast stays light.

const ON_KEY = 'odysseus-share-location';
const ID_KEY = 'odysseus-device-id';
const MIN_GAP_MS = 3 * 60 * 1000;     // at most one update every 3 minutes...
const MOVE_METERS = 250;              // ...unless the device moved this far

let watchId = null;
let timer = null;                     // a still device sends no watch updates: ask now and then
let last = null;                      // { lat, lon, t } of the last update sent
let lastError = '';
let started = false;

function store() { try { return window.localStorage; } catch (_) { return null; } }

/** This browser's id, made once and kept (not tied to the account). */
export function deviceId() {
  const s = store();
  let id = s && s.getItem(ID_KEY);
  if (!id) {
    const rnd = (window.crypto && crypto.randomUUID) ? crypto.randomUUID().replace(/-/g, '').slice(0, 20)
      : Math.random().toString(36).slice(2) + Date.now().toString(36);
    id = `web-${rnd}`;
    try { s && s.setItem(ID_KEY, id); } catch (_) { /* storage off: a new id per page */ }
  }
  return id;
}

/** What the agent calls this device: "phone", "tablet" or "computer". */
export function deviceLabel(ua = (navigator.userAgent || '')) {
  if (/iPad|Tablet|SM-X|SM-T|Tab\b/i.test(ua) || (/Android/i.test(ua) && !/Mobile/i.test(ua))) return 'tablet';
  if (/iPhone|Android|Mobile/i.test(ua)) return 'phone';
  return 'computer';
}

export const isOn = () => { const s = store(); return !!s && s.getItem(ON_KEY) === '1'; };
export const supported = () => !!(navigator.geolocation && window.isSecureContext !== false);

/** Fields every chat message carries, so the server knows which device sent it. */
export function fields() { return { device_id: deviceId() }; }

function meters(a, b) {
  const R = 6371000, rad = Math.PI / 180;
  const dLat = (b.lat - a.lat) * rad, dLon = (b.lon - a.lon) * rad;
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(a.lat * rad) * Math.cos(b.lat * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(h));
}

/** Whether a new position is worth sending (exported for the tests). */
export function due(prev, next, now = Date.now()) {
  if (!prev) return true;
  return now - prev.t >= MIN_GAP_MS || meters(prev, next) >= MOVE_METERS;
}

async function send(pos) {
  const c = pos.coords;
  const p = { lat: c.latitude, lon: c.longitude, t: Date.now() };
  if (!due(last, p)) return;
  last = p;
  try {
    const r = await fetch('/api/location', {
      method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ device_id: deviceId(), label: deviceLabel(), lat: c.latitude, lon: c.longitude,
        accuracy: c.accuracy, ts: pos.timestamp || Date.now() }),
    });
    lastError = r.ok ? '' : `The server did not take it (${r.status})`;
    if (!r.ok) last = null;
  } catch (_) { last = null; lastError = 'Offline'; }
  changed();
}

function onError(e) {
  lastError = e && e.code === 1 ? 'Location permission is blocked for this site' : 'Location is not available right now';
  if (e && e.code === 1) stop();
  changed();
}

function watch() {
  if (watchId != null || !isOn() || !supported() || document.visibilityState === 'hidden') return;
  const opt = { enableHighAccuracy: false, maximumAge: 60000, timeout: 60000 };
  watchId = navigator.geolocation.watchPosition(send, onError, opt);
  timer = setInterval(() => navigator.geolocation.getCurrentPosition(send, () => {}, opt), MIN_GAP_MS + 5000);
}

function stop() {
  if (watchId != null) { try { navigator.geolocation.clearWatch(watchId); } catch (_) { /* gone */ } }
  watchId = null;
  if (timer) clearInterval(timer);
  timer = null;
}

const listeners = new Set();
function changed() { for (const f of listeners) { try { f(); } catch (_) { /* a closed panel */ } } }
export function onChange(f) { listeners.add(f); return () => listeners.delete(f); }

/** Start sending, if this device has it on. Only while the page is shown. */
export function start() {
  if (started) { watch(); return; }
  started = true;
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') stop();
    else watch();
  });
  watch();
}

/** Turn this device's sharing on or off. Off deletes its position on the server. */
export async function setOn(on) {
  const s = store();
  lastError = '';
  if (on) {
    if (!supported()) { lastError = 'This browser cannot share its location here (it needs HTTPS)'; changed(); return false; }
    try { s && s.setItem(ON_KEY, '1'); } catch (_) { /* storage off */ }
    last = null;
    start();
    watch();
  } else {
    try { s && s.removeItem(ON_KEY); } catch (_) { /* storage off */ }
    stop();
    last = null;
    try {
      await fetch(`/api/location/${encodeURIComponent(deviceId())}`, { method: 'DELETE', credentials: 'same-origin' });
    } catch (_) { /* offline: it ages out of use */ }
  }
  changed();
  return isOn();
}

/** One line for the switch: what this device is doing. */
export function status() {
  if (lastError) return lastError;
  if (!isOn()) return 'Off: Odysseus does not know where this device is.';
  if (last) return `On: last sent ${Math.max(0, Math.round((Date.now() - last.t) / 60000))} min ago (only the newest position is kept).`;
  return 'On: waiting for a position.';
}

// ── Settings > Devices > Location in the full app ─────────────────────────

function wireSettings() {
  const btn = document.getElementById('set-loc-toggle');
  if (!btn || btn.dataset.wired) return;
  btn.dataset.wired = '1';
  const st = document.getElementById('set-loc-status');
  const home = document.getElementById('set-loc-home');
  const save = document.getElementById('set-loc-home-save');
  const list = document.getElementById('set-loc-devices');
  const draw = () => {
    btn.textContent = isOn() ? "Stop sharing this device's location" : "Share this device's location";
    btn.setAttribute('aria-pressed', String(isOn()));
    if (st) st.textContent = status();
  };
  const loadList = async () => {
    try {
      const r = await fetch('/api/location', { credentials: 'same-origin' });
      if (!r.ok) return;
      const d = await r.json();
      if (home && document.activeElement !== home) home.value = (d.home && d.home.address) || '';
      if (list) {
        list.textContent = (d.devices || []).length
          ? 'Kept now: ' + d.devices.map((x) => `${x.label}${x.device_id === deviceId() ? ' (this one)' : ''}, ${x.age}`).join('; ')
          : 'No device is sharing its location.';
      }
    } catch (_) { /* offline */ }
  };
  btn.addEventListener('click', async () => { btn.disabled = true; await setOn(!isOn()); btn.disabled = false; draw(); loadList(); });
  if (save && home) {
    save.addEventListener('click', async () => {
      save.disabled = true;
      try {
        const r = await fetch('/api/location/home', { method: 'PUT', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ address: home.value.trim() }) });
        if (st) st.textContent = r.ok ? (home.value.trim() ? 'Home address saved.' : 'Home address cleared.') : `Could not save (${r.status})`;
      } catch (_) { if (st) st.textContent = 'Could not save: offline'; }
      save.disabled = false;
    });
  }
  onChange(draw);
  draw();
  loadList();
}

if (typeof document !== 'undefined') {
  start();
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wireSettings);
  else wireSettings();
}
