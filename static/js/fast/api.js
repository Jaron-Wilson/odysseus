// static/js/fast/api.js
//
// Talking to the Odysseus server from the fast chat page: JSON calls (a 401
// sends the browser to the normal sign-in page) and the chat's SSE stream,
// read with fetch so it can be POSTed and stopped.

export class HttpError extends Error {
  constructor(status, message, detail) { super(message); this.status = status; this.detail = detail; }
}

function toLogin() {
  location.href = '/login';
}

async function errorOf(res) {
  let msg = `Error ${res.status}`;
  let detail = null;
  try {
    const txt = await res.text();
    try {
      const j = JSON.parse(txt);
      detail = j.detail ?? j.error ?? j;
      if (detail && typeof detail === 'object' && detail.message) msg = detail.message;
      else if (typeof detail === 'string') msg = detail;
    } catch (_) { if (txt && txt.length < 300) msg = txt; }
  } catch (_) { /* no body */ }
  return new HttpError(res.status, msg, detail);
}

/** fetch + JSON. `form`: an object sent as FormData; `json`: sent as JSON. */
export async function api(url, { method = 'GET', form, json, signal } = {}) {
  const opt = { method, credentials: 'same-origin', signal, headers: {} };
  if (form) {
    const fd = new FormData();
    for (const [k, v] of Object.entries(form)) if (v !== undefined && v !== null) fd.append(k, v);
    opt.body = fd;
  } else if (json !== undefined) {
    opt.body = JSON.stringify(json);
    opt.headers['Content-Type'] = 'application/json';
  }
  const res = await fetch(url, opt);
  if (res.status === 401) { toLogin(); throw new HttpError(401, 'Signed out'); }
  if (!res.ok) throw await errorOf(res);
  const ct = res.headers.get('content-type') || '';
  return ct.includes('json') ? res.json() : res.text();
}

/** The user's timezone, for "today at 9pm" (the full app sends the same). */
export function tzHeaders() {
  let name = '';
  try { name = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (_) { /* old browser */ }
  return { 'X-Tz-Offset': String(-new Date().getTimezoneOffset()), 'X-Tz-Name': name };
}

/**
 * Read an SSE response: calls onEvent(json, eventName) for each data line
 * that is JSON, and resolves when the stream ends or sends [DONE]. A data
 * line after `event: error` is passed with eventName 'error'.
 */
export async function readSSE(res, onEvent) {
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  let evName = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    const lines = buf.split('\n');
    buf = lines.pop() || '';
    for (const raw of lines) {
      const line = raw.replace(/\r$/, '');
      if (!line) { evName = ''; continue; }
      if (line.startsWith('event:')) { evName = line.slice(6).trim(); continue; }
      if (!line.startsWith('data:')) continue;
      const data = line.slice(line[5] === ' ' ? 6 : 5);
      if (data === '[DONE]') { try { reader.cancel(); } catch (_) { /* closed */ } return true; }
      let j;
      try { j = JSON.parse(data); } catch (_) { continue; }
      onEvent(j, evName);
      evName = '';
    }
  }
  return false;
}

/** POST /api/chat_stream. Resolves with the Response (status checked). */
export async function chatStream(fields, signal) {
  const fd = new FormData();
  for (const [k, v] of Object.entries(fields)) if (v !== undefined && v !== null && v !== '') fd.append(k, v);
  const res = await fetch('/api/chat_stream', { method: 'POST', body: fd, headers: tzHeaders(), credentials: 'same-origin', signal });
  if (res.status === 401) { toLogin(); throw new HttpError(401, 'Signed out'); }
  if (!res.ok) throw await errorOf(res);
  return res;
}

/** GET /api/chat/resume/{sid}: the running reply's stream, or null when none runs. */
export async function resumeStream(sid, signal) {
  const res = await fetch(`/api/chat/resume/${encodeURIComponent(sid)}`, { credentials: 'same-origin', signal });
  if (res.status === 401) { toLogin(); return null; }
  return res.ok ? res : null;
}

/**
 * POST /api/upload: the full app's upload (src/upload_handler.py), tied to
 * the chat it goes to. Resolves with [{id, name, mime, size}].
 */
export async function uploadFiles(files, sessionId, signal) {
  const fd = new FormData();
  for (const f of files) fd.append('files', f, f.name);
  if (sessionId) fd.append('session_id', sessionId);
  const res = await fetch('/api/upload', { method: 'POST', body: fd, credentials: 'same-origin', signal });
  if (res.status === 401) { toLogin(); throw new HttpError(401, 'Signed out'); }
  if (!res.ok) throw await errorOf(res);
  return ((await res.json()).files || []);
}
