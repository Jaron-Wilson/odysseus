// Shared boot GETs.
//
// While the page boots, many modules ask for the same small settings/state
// endpoints (auth settings 3x, notes 4x, version 3x, agent jobs 4x ...).
// Identical plain GETs to the allowlist below share one request: a caller
// that asks while the first request is in flight, or within a few seconds of
// its answer, gets its own copy of that answer. A write (POST/PUT/PATCH/
// DELETE) through fetch drops the shared answers of its area (see
// dropForWrite), so nothing read after a change is stale. Error answers and
// failed requests are never kept.
//
// This module must be the first module the page evaluates (it is the first
// module script in index.html) so every other module's boot fetch goes
// through it; app.js imports it too, which is a no-op after the first time.
//
// `sharedFetch(url, init)` is the same layer as a plain function, for callers
// that want it explicitly. It returns a Response, like fetch.

export const SHARED_GET = /^\/api\/(version|auth\/(settings|status|features)|default-chat|notes|email\/(list|urgency-state|accounts)|claude_code\/(jobs|pending)|calendar\/(events|calendars)|setup\/status|cookbook\/(state|tasks\/status)|prefs(\/[\w-]+)?|memory|stt\/stats|tts\/stats|skills|presets|models|research\/(active|library)|auto_mode|fonts\/custom|services|mods\/ui\/styles)$/;
export const SHARED_TTL_MS = 3000;

const _shared = new Map();  // absolute url -> { at, promise<Response> }

function _method(input, init) {
  return String((init && init.method) || (input && typeof input === 'object' && input.method) || 'GET').toUpperCase();
}

// The cache key for a fetch call, or null when the call must not be shared.
export function sharedKey(input, init) {
  if (typeof input !== 'string' && !(input instanceof URL)) return null;
  if (init && (_method(input, init) !== 'GET' || init.body || init.signal || init.cache || init.headers)) return null;
  let u;
  try { u = new URL(String(input), window.location.href); } catch (_) { return null; }
  if (u.origin !== window.location.origin) return null;
  return SHARED_GET.test(u.pathname) ? u.href : null;
}

export function clearSharedGets() { _shared.clear(); }

// A write drops the shared answers of its own area (/api/<area>/...), e.g. a
// PUT /api/prefs/theme drops /api/prefs/*, but leaves /api/notes alone. A write
// outside /api/<area> drops everything.
function _area(href) {
  const m = /^\/api\/([^/?#]+)/.exec(href);
  return m ? m[1] : null;
}
export function dropForWrite(input) {
  let area = null;
  try {
    const raw = typeof input === 'string' || input instanceof URL ? String(input) : (input && input.url) || '';
    area = _area(new URL(raw, window.location.href).pathname);
  } catch (_) { /* unknown target: drop all */ }
  if (!area) { _shared.clear(); return; }
  for (const key of [..._shared.keys()]) {
    if (_area(new URL(key).pathname) === area) _shared.delete(key);
  }
}

function _install() {
  if (window.__odysseusSharedGet) return window.__odysseusSharedGet;
  const native = window.fetch.bind(window);
  const sharedFetch = function (input, init) {
    const method = _method(input, init);
    if (method !== 'GET' && method !== 'HEAD') dropForWrite(input);
    const key = sharedKey(input, init);
    if (!key) return native(input, init);
    const hit = _shared.get(key);
    if (hit && (hit.pending || Date.now() - hit.at < SHARED_TTL_MS)) {
      return hit.promise.then((r) => r.clone());
    }
    const entry = { at: Date.now(), pending: true, promise: null };
    entry.promise = native(input, init);
    _shared.set(key, entry);
    entry.promise.then((r) => {
      entry.pending = false;
      entry.at = Date.now();
      if (!r.ok && _shared.get(key) === entry) _shared.delete(key);
    }, () => { if (_shared.get(key) === entry) _shared.delete(key); });
    // Every caller (the first one too) reads a clone, so the kept original
    // body is never consumed and later callers can still clone it.
    return entry.promise.then((r) => r.clone());
  };
  window.fetch = sharedFetch;
  window.__odysseusSharedGet = sharedFetch;
  return sharedFetch;
}

export const sharedFetch = _install();
export default sharedFetch;
