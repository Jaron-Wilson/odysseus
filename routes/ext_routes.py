"""The "Ask Odysseus" browser extension's side panel: /api/ext/*.

    GET   /api/ext/me                       {user, models, default_model, default_endpoint_id}
    GET   /api/ext/sessions                 the owner's chats, newest first (at most 100)
    POST  /api/ext/sessions                 {title, instructions?} -> {id, title}
    PATCH /api/ext/sessions/{id}            {title?, instructions?}
    GET   /api/ext/sessions/{id}/messages   [{role, text, thinking?, ts}]
    POST  /api/ext/ask                      one turn, as server-sent events; body
                                            {session_id, message, mode?, model?, image?,
                                             page?, pages?: [page], files?: [{name, mime, data}]}

The panel calls with an API token scoped "ext" (Admin > System > API Tokens);
a token with only that scope reaches /api/ext/* and nothing else (app.py, via
core.middleware.ext_token_fenced), and every call is its owner's. A browser
session works too. CORS for chrome-extension:// origins is answered for these
paths only (core.middleware.is_ext_cors).

A turn is the web app's own: /api/ext/ask runs the /api/chat_stream handler for
the token's owner, so modes, tools, privileges, approvals, attachments and
saving are exactly the web app's. What the panel adds goes in for that turn
only and is not saved in the chat: the page it is on (a Google Doc read
through the Google add-on when it can; a GitHub file, folder, PR or issue
read through the GitHub API with the server's login, for an admin only, so
private repos work (src/github_read.py; an image file goes in as an
attached image); else the page text and selection), as untrusted context,
and a screenshot, saved as an upload like an attached image. Several shared
tabs (`pages`) are each read the same way and share PAGES_CHARS; attached
`files` (at most MAX_FILES, MAX_FILE_BYTES each, nothing executable) are
saved through the same upload path, so they are attached like files sent
from the web app. A chat's `instructions` are pinned to its system prompt on every turn,
from any page (src/chat_prefs.py).

Private chats (src/private_chats.py) are left out: never listed, never read,
changed or asked here, and the panel never makes one.
"""

import asyncio
import base64
import binascii
import io
import json
import logging
import os
import re
from datetime import timezone
from typing import Any, AsyncIterator, Dict, List, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from src.auth_helpers import require_user

logger = logging.getLogger(__name__)

EXT_SCOPE = "ext"
MAX_SESSIONS = 100
MAX_TITLE = 120
MAX_MESSAGE = 20000
MAX_MESSAGES_SHOWN = 500
DOC_CHARS = 60000          # a Google Doc's text, at most
PAGE_CHARS = 60000         # page.text, at most
SELECTION_CHARS = 20000
DOC_STEP = 11000           # per google_doc_read call (core caps a mod tool's output at 12000)
MAX_IMAGE_BYTES = 10 * 1024 * 1024
PAGES_CHARS = 120000       # all shared tabs together, about
MAX_PAGES = 20
MAX_FILES = 5
MAX_FILE_BYTES = 20 * 1024 * 1024
GOOGLE_MOD = "google"
DOC_TOOL = "google_doc_read"
GITHUB_TOOL = "github_read"
HIDDEN_NAMES = {"Nobody", "Incognito"}
DOC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
THINK_RE = re.compile(r"<(think|thinking|thought)(?:\s[^>]*)?>([\s\S]*?)(?:</\1>|$)", re.IGNORECASE)


# ── who is asking ────────────────────────────────────────────────────────

def ext_owner(request: Request) -> str:
    """The user a /api/ext call acts for: the owner of an API token with the
    "ext" scope, or the signed-in browser user. Part C's voice routes
    (routes/ext_voice_routes.py) may use this too."""
    if getattr(request.state, "api_token", False):
        if EXT_SCOPE not in (getattr(request.state, "api_token_scopes", None) or []):
            raise HTTPException(403, f"API token missing required scope: {EXT_SCOPE}")
        owner = getattr(request.state, "api_token_owner", None)
        if not owner:
            raise HTTPException(403, "API token has no owner")
        return owner
    return require_user(request)


def _is_admin(request: Request, owner: str) -> bool:
    try:
        from src.auth_helpers import _auth_disabled
        if _auth_disabled():
            return True
        mgr = getattr(request.app.state, "auth_manager", None)
        return bool(owner and mgr is not None and mgr.is_admin(owner))
    except Exception:
        return False


def _scope(owner: str) -> Optional[str]:
    return owner or None


# ── chats ────────────────────────────────────────────────────────────────

def _private(sid: str, sess) -> bool:
    from src import private_chats
    return private_chats.is_private(sid, getattr(sess, "name", ""))


def _hidden(sess) -> bool:
    from routes.session_routes import _HIDDEN_SYSTEM_SESSION_NAMES
    name = (getattr(sess, "name", "") or "").strip()
    return (bool(getattr(sess, "archived", False)) or bool(getattr(sess, "parent_session_id", None))
            or name in HIDDEN_NAMES or name in _HIDDEN_SYSTEM_SESSION_NAMES)


def _chat(owner: str, sid: str):
    """The owner's chat `sid`, for the panel: 404 if it is not theirs, 403
    if it is private."""
    from src.mods.host_api import owned_chat
    sess = owned_chat(_scope(owner), sid)
    if not sess:
        raise HTTPException(404, "No such chat")
    if _private(sid, sess):
        from src import private_chats
        raise HTTPException(403, private_chats.REFUSAL)
    return sess


def _iso(ts) -> Optional[str]:
    if not ts:
        return None
    try:
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.isoformat()
    except Exception:
        return None


def _title(raw: Any) -> str:
    return " ".join(str(raw or "").split())[:MAX_TITLE]


def _set_instructions(sid: str, value: Any) -> None:
    from src import chat_prefs
    try:
        chat_prefs.set_pref(sid, "instructions", value)
    except ValueError as e:
        raise HTTPException(400, str(e))


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content
                         if isinstance(p, dict) and p.get("type") == "text")
    return ""


def split_thinking(text: str) -> tuple:
    """(answer, thinking) of a saved reply: <think> blocks (agent replies keep
    each round's reasoning that way) come out of the answer."""
    found = [m.group(2).strip() for m in THINK_RE.finditer(text or "")]
    answer = THINK_RE.sub("", text or "").strip()
    return answer, "\n\n".join(t for t in found if t)


def message_view(msg) -> Optional[Dict[str, Any]]:
    """A saved message as the panel shows it, or None for one it should not:
    context the server added, slash-command chatter, other roles."""
    role = getattr(msg, "role", None)
    meta = getattr(msg, "metadata", None) or {}
    if role not in ("user", "assistant") or meta.get("trusted") is False or meta.get("source") == "slash":
        return None
    text, thinking = split_thinking(_text_of(getattr(msg, "content", "")))
    saved = meta.get("thinking")
    if isinstance(saved, str) and saved.strip():
        thinking = saved.strip()
    out: Dict[str, Any] = {"role": role, "text": text, "ts": meta.get("timestamp")}
    if thinking and role == "assistant":
        out["thinking"] = thinking
    return out


# ── the page ─────────────────────────────────────────────────────────────

def _google_docs_usable(owner: str) -> bool:
    """Whether the owner can use the Google add-on at all (installed, on,
    allowed for them). Whether Docs is connected is the tool's to say."""
    try:
        from src.mods import access, registry
        entry = registry.get(GOOGLE_MOD)
        return bool(entry and entry.get("enabled") and access.may_use(entry, _scope(owner)))
    except Exception:
        return False


# google_doc_read's output: "# <title>  (id <id>, <link>)\n\n<text>" and, when
# the window is not the whole doc, "\n[Showing characters a-b of n. ...]" or
# "\n[Showing characters a-b of n: the end.]".
_HEAD_RE = re.compile(r"^# (.*?)  \(id [^)]*\)\n\n")
_SHOWING_RE = re.compile(r"\n?\[Showing characters (\d+)-(\d+) of (\d+)([.:])[^\]]*\]\s*$")
_EMPTY_DOC = "(The document is empty.)"


async def fetch_google_doc(owner: str, doc_id: str, session_id: str) -> Optional[Dict[str, Any]]:
    """The Google Doc's text, read-only through the Google add-on's
    google_doc_read (as the agent reads one), at most DOC_CHARS:
    {"title", "text", "trimmed", "total"}. None when it cannot be read (no
    add-on, Docs not connected, no access), so the caller uses the page."""
    if not DOC_ID_RE.match(doc_id or "") or not _google_docs_usable(owner):
        return None
    from src.mods import tools as mod_tools
    name = mod_tools.qualified(GOOGLE_MOD, DOC_TOOL)
    title, chunks = "", []
    offset, total, more = 0, None, False
    while True:
        args = {"document": doc_id, "offset": offset, "max_chars": min(DOC_STEP, DOC_CHARS - offset)}
        try:
            _, result = await mod_tools.execute(name, json.dumps(args), _scope(owner), session_id)
        except Exception as e:
            logger.info("[ext] Google Doc read failed: %s", type(e).__name__)
            result = None
        if not isinstance(result, dict) or result.get("error") or result.get("action_approval"):
            if not chunks:
                logger.info("[ext] Google Doc not readable, using the page: %s",
                            str((result or {}).get("error") or "")[:200])
                return None
            more = True        # read part of it; say so rather than fail
            break
        out = str(result.get("output") or "")
        head = _HEAD_RE.match(out)
        if head:
            title = title or head.group(1).strip()
            out = out[head.end():]
        m = _SHOWING_RE.search(out)
        if not m:
            chunks.append("" if out.strip() == _EMPTY_DOC else out)
            break
        chunks.append(out[:m.start()])
        end, total = int(m.group(2)), int(m.group(3))
        if m.group(4) == ":" or end >= total:
            break
        if end <= offset or end >= DOC_CHARS:
            more = end < total
            break
        offset = end
    return {"title": title, "text": "".join(chunks)[:DOC_CHARS], "trimmed": more, "total": total}


def github_allowed(request: Request, owner: str) -> bool:
    """Whether the panel may read GitHub with the server's login for
    `owner`: an admin (the instance owner) only."""
    return _is_admin(request, owner)


async def fetch_github(url: str) -> Optional[Dict[str, Any]]:
    """The GitHub content `url` shows, read-only through the API with the
    server's token (src/github_read.py): None when it is not a GitHub URL
    this reads, {"ok": False, "error"} when GitHub said no."""
    from src import github_read
    if not github_read.is_github_url(url):
        return None
    return await asyncio.to_thread(github_read.safe_read_url, url)


INTRO_ONE = "The user is asking from the Ask Odysseus browser side panel, about the page they have open."


def page_context(page: Dict[str, Any], doc: Optional[Dict[str, Any]],
                 gh: Optional[Dict[str, Any]] = None, intro: str = INTRO_ONE) -> Optional[str]:
    """What the model is told about the page the panel is on: the Google
    Doc's text when it was read, the GitHub content when it was read, else
    the page text and selection, each trimmed with a note saying so.
    `intro` is the first line ("" for none, as one of several tabs)."""
    if not isinstance(page, dict):
        return None
    url = str(page.get("url") or "")[:2000]
    title = str(page.get("title") or "")[:500]
    selection = str(page.get("selection") or "")
    text = str(page.get("text") or "")
    lines = [intro] if intro else []
    base = len(lines)
    if url:
        lines.append(f"URL: {url}")
    if title:
        lines.append(f"Page title: {title}")
    if selection.strip():
        sel = selection[:SELECTION_CHARS]
        note = (f"\n[Selection trimmed to the first {SELECTION_CHARS} of {len(selection)} characters.]"
                if len(selection) > SELECTION_CHARS else "")
        lines.append(f"\nSelected text:\n{sel}{note}")
    if doc is not None:
        note = ""
        if doc.get("trimmed"):
            note = (f"\n[Document trimmed: only the first {DOC_CHARS} of "
                    f"{doc.get('total') or 'more'} characters are included.]")
        name = f" \"{doc['title']}\"" if doc.get("title") else ""
        lines.append(f"\nGoogle Doc{name} text (read from Google Docs):\n{doc.get('text') or '(empty)'}{note}")
    elif gh is not None and gh.get("ok"):
        from src import github_read
        lines.append("\nRead from the GitHub API with the server's GitHub login (private repos included):\n"
                     + github_read.describe(gh))
    elif text.strip():
        body = text[:PAGE_CHARS]
        note = (f"\n[Page text trimmed: only the first {PAGE_CHARS} of {len(text)} characters are included.]"
                if len(text) > PAGE_CHARS else "")
        lines.append(f"\nPage text:\n{body}{note}")
    if gh is not None and not gh.get("ok") and gh.get("error"):
        lines.append(f"\n[Reading this from GitHub failed: {gh['error']}]")
    if len(lines) == base:
        return None
    return "\n".join(lines)


def _clip(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    return (text[:budget] + f"\n[This tab's context trimmed: only the first {budget} of "
            f"{len(text)} characters are included, to keep all shared tabs within {PAGES_CHARS}.]")


def pages_context(parts: List[tuple]) -> Optional[str]:
    """The context for the tabs the panel shares: `parts` is
    [(page, doc, gh)]. One tab reads as before; several get a header each
    and share PAGES_CHARS between them."""
    parts = [p for p in parts if isinstance(p[0], dict)]
    if not parts:
        return None
    if len(parts) == 1:
        return page_context(*parts[0])
    n = len(parts)
    budget = max(4000, PAGES_CHARS // n)
    blocks = [f"The user is asking from the Ask Odysseus browser side panel and shared {n} browser tabs. "
              f"Each tab's content follows under its own header."]
    for i, (page, doc, gh) in enumerate(parts, 1):
        body = page_context(page, doc, gh, intro="") or "(nothing could be read from this tab)"
        blocks.append(f"\n===== Shared tab {i} of {n} =====\n{_clip(body, budget)}")
    return "\n".join(blocks)


def norm_pages(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """`page` and `pages` as one list: `page` first unless `pages` already
    has its URL, at most MAX_PAGES."""
    page = body.get("page")
    pages = body.get("pages")
    if page is not None and not isinstance(page, dict):
        raise HTTPException(400, "page must be an object")
    if pages is None:
        pages = []
    if not isinstance(pages, list) or not all(isinstance(p, dict) for p in pages):
        raise HTTPException(400, "pages must be a list of objects")
    if len(pages) > MAX_PAGES:
        raise HTTPException(400, f"at most {MAX_PAGES} pages")
    out = list(pages)
    if page:
        url = str(page.get("url") or "").strip()
        if not url or not any(str(p.get("url") or "").strip() == url for p in pages):
            out.insert(0, page)
    return out[:MAX_PAGES]


# Files the panel attaches (POST /api/ext/ask `files`): what the web app's
# upload takes, minus anything that runs.
FILE_MIMES = {
    "application/pdf", "application/json", "application/xml", "application/rtf",
    "application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet",
    "application/epub+zip", "application/zip",
    "image/png", "image/jpeg", "image/webp", "image/gif", "image/heic", "image/bmp",
    "audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4", "audio/ogg", "audio/webm",
    "video/mp4", "video/webm", "video/quicktime",
}
BAD_EXTENSIONS = {
    "exe", "dll", "bat", "cmd", "com", "msi", "msp", "scr", "pif", "cpl", "vbs", "vbe", "js", "jse",
    "wsf", "wsh", "ps1", "psm1", "sh", "bash", "zsh", "csh", "ksh", "jar", "apk", "app", "dmg", "pkg",
    "deb", "rpm", "run", "bin", "elf", "so", "dylib", "lnk", "reg", "hta", "jsp", "asp", "aspx",
    "php", "py", "pyc", "pl", "rb", "appimage", "action", "command", "workflow", "gadget", "msc",
}
_EXEC_MAGIC = (b"MZ", b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xce",
               b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe", b"#!")
_DATA_URL_RE = re.compile(r"^data:([A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+)((?:;[A-Za-z0-9=._+-]+)*);base64,(.*)$", re.DOTALL)


def decode_files(files: Any) -> List[tuple]:
    """[(bytes, mime, name)] of the panel's `files`, checked: at most
    MAX_FILES, each at most MAX_FILE_BYTES (413), a known document, image,
    audio or video type, nothing executable (400)."""
    if files is None:
        return []
    if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
        raise HTTPException(400, "files must be a list of {name, mime, data}")
    if len(files) > MAX_FILES:
        raise HTTPException(400, f"at most {MAX_FILES} files")
    out = []
    for f in files:
        name = os.path.basename(str(f.get("name") or "").replace("\\", "/")).strip()[:200]
        if not name:
            raise HTTPException(400, "each file needs a name")
        m = _DATA_URL_RE.match(str(f.get("data") or ""))
        if not m:
            raise HTTPException(400, f"{name}: data must be a data:<mime>;base64 URL")
        mime = str(f.get("mime") or m.group(1)).lower().strip()
        if mime != m.group(1).lower():
            raise HTTPException(400, f"{name}: mime does not match the data URL")
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext in BAD_EXTENSIONS:
            raise HTTPException(400, f"{name}: executable or script files are not accepted")
        if not (mime.startswith("text/") or mime in FILE_MIMES) or mime in ("text/javascript", "text/x-shellscript",
                                                                           "text/x-python", "text/html"):
            raise HTTPException(400, f"{name}: file type {mime} is not accepted")
        if len(m.group(3)) > (MAX_FILE_BYTES * 4) // 3 + 8:
            raise HTTPException(413, f"{name}: larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
        try:
            raw = base64.b64decode(m.group(3), validate=False)
        except (binascii.Error, ValueError):
            raise HTTPException(400, f"{name}: not valid base64")
        if not raw:
            raise HTTPException(400, f"{name}: empty")
        if len(raw) > MAX_FILE_BYTES:
            raise HTTPException(413, f"{name}: larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
        if raw.startswith(_EXEC_MAGIC):
            raise HTTPException(400, f"{name}: executable or script files are not accepted")
        out.append((raw, mime, name))
    return out


def decode_image(data_url: str) -> tuple:
    """(bytes, mime, extension) of a data:image/...;base64 URL."""
    m = re.match(r"^data:(image/(png|jpeg|jpg|webp));base64,(.*)$", str(data_url or ""), re.DOTALL)
    if not m:
        raise HTTPException(400, "image must be a data:image/(png|jpeg|webp);base64 URL")
    try:
        raw = base64.b64decode(m.group(3), validate=False)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "image is not valid base64")
    if not raw:
        raise HTTPException(400, "image is empty")
    if len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "image is too large")
    ext = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "webp": "webp"}[m.group(2)]
    mime = "image/jpeg" if ext == "jpg" else m.group(1)
    return raw, mime, ext


# ── the turn ─────────────────────────────────────────────────────────────

def _web_endpoint(name: str):
    """The web app's own handler `name` (routes/chat_routes.py HANDLERS)."""
    from routes import chat_routes
    return chat_routes.HANDLERS.get(name)


_DROP_HEADERS = {b"content-type", b"content-length", b"authorization", b"cookie", b"transfer-encoding"}


def _owner_request(request: Request, owner: str, path: str, form: Dict[str, str], state: Dict[str, Any]):
    """A POST to the web app's `path` as the owner's own page would send it:
    same client and headers, no token or cookie, current_user the owner."""
    from starlette.requests import Request as StarletteRequest
    body = urlencode(form).encode()
    headers = [(k, v) for k, v in request.scope.get("headers") or [] if k.lower() not in _DROP_HEADERS]
    headers += [(b"content-type", b"application/x-www-form-urlencoded"),
                (b"content-length", str(len(body)).encode())]
    scope = {k: v for k, v in request.scope.items()
             if k in ("type", "asgi", "http_version", "scheme", "server", "client", "root_path", "app")}
    scope.update({"method": "POST", "path": path, "raw_path": path.encode(),
                  "query_string": b"", "headers": headers, "path_params": {},
                  "state": {"current_user": owner, "api_token": False, "ext_turn": True, **state}})
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return StarletteRequest(scope, receive)


async def start_chat_turn(request: Request, owner: str, form: Dict[str, str],
                          turn_context: List[Dict[str, Any]]):
    """Run the web app's /api/chat_stream handler for `owner` with `form`, as
    if the owner had sent it from their page, and return its response (the
    detached run's event stream). `turn_context` reaches build_chat_context
    through request.state (routes/chat_helpers.py)."""
    endpoint = _web_endpoint("chat_stream")
    if endpoint is None:
        raise HTTPException(503, "Chat is not available")
    return await endpoint(_owner_request(request, owner, "/api/chat_stream", form,
                                         {"turn_context": turn_context}))


async def stop_chat_turn(request: Request, owner: str, sid: str) -> Dict[str, Any]:
    """The web app's Stop (/api/chat/stop/{id}) for `owner`: the run ends and
    keeps what it said, anything queued goes next, screen control is released."""
    endpoint = _web_endpoint("chat_stop")
    if endpoint is None:
        raise HTTPException(503, "Chat is not available")
    return await endpoint(_owner_request(request, owner, f"/api/chat/stop/{sid}", {}, {}), sid)


def _parse_chunk(chunk) -> tuple:
    """(event name, data) of one SSE chunk from a run; data is a dict, the
    string "[DONE]", or None."""
    if isinstance(chunk, bytes):
        chunk = chunk.decode("utf-8", "replace")
    event, data = "", None
    for line in str(chunk).splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            body = line[5:].strip()
            if body == "[DONE]":
                data = "[DONE]"
                continue
            try:
                d = json.loads(body)
            except ValueError:
                continue
            data = d if isinstance(d, dict) else None
    return event, data


def _approval_summary(aid: str) -> str:
    try:
        from src import action_approvals as AA
        e = AA.get(aid) or {}
        return str(e.get("title") or "An action is waiting for your approval")
    except Exception:
        return "An action is waiting for your approval"


async def translate(chunks: AsyncIterator, chat_url: str = "") -> AsyncIterator[Dict[str, Any]]:
    """The run's events as the panel's: delta, thinking, tool (start/done),
    approval (with `url`, the chat in Odysseus where its Approve / Deny card
    is, when known), error, and done last with the saved reply's id."""
    message_id = None
    seen_approvals = set()
    link = {"url": chat_url} if chat_url else {}
    async for chunk in chunks:
        event, d = _parse_chunk(chunk)
        if d == "[DONE]":
            break
        if not isinstance(d, dict):
            continue
        if event == "error" or (d.get("error") and not d.get("type") and "delta" not in d):
            yield {"type": "error", "message": str(d.get("error") or d.get("message") or "The reply failed")[:500]}
            continue
        if isinstance(d.get("delta"), str):
            if d["delta"]:
                yield {"type": "thinking" if d.get("thinking") else "delta", "text": d["delta"]}
            continue
        t = d.get("type")
        if t == "tool_start":
            yield {"type": "tool", "name": str(d.get("tool") or ""), "status": "start"}
        elif t == "tool_output":
            yield {"type": "tool", "name": str(d.get("tool") or ""), "status": "done"}
            aid = d.get("action_approval_id")
            if aid and aid not in seen_approvals:
                seen_approvals.add(aid)
                yield {"type": "approval", "id": str(aid), "summary": _approval_summary(str(aid)), **link}
            pid = d.get("native_plan_id")
            if pid and pid not in seen_approvals:
                seen_approvals.add(pid)
                yield {"type": "approval", "id": str(pid), "summary": "A plan is waiting for your approval", **link}
        elif t == "message_saved":
            message_id = d.get("id") or message_id
        elif t == "queued":
            yield {"type": "error", "message": "This chat is still answering. Your message was queued "
                                               "and is sent when that reply ends."}
        elif d.get("ui_event") == "screen_control_request":
            rid = d.get("request_id")
            if rid and rid not in seen_approvals:
                seen_approvals.add(rid)
                where = d.get("server_name") or "a machine"
                yield {"type": "approval", "id": str(rid), "summary": f"Screen control of {where}", **link}
    yield {"type": "done", "message_id": message_id}


PING_S = 15.0
PING = ": ping\n\n"


async def with_pings(events: AsyncIterator, every: float = PING_S) -> AsyncIterator:
    """`events` as they come, with an SSE comment (": ping") whenever none
    came for `every` seconds, so a proxy (Tailscale Serve) keeps a quiet
    stream open while a tool runs. The pending read is never cancelled."""
    it = events.__aiter__()
    nxt = None
    try:
        while True:
            if nxt is None:
                nxt = asyncio.ensure_future(it.__anext__())
            done, _ = await asyncio.wait({nxt}, timeout=every)
            if not done:
                yield None
                continue
            try:
                item = nxt.result()
            except StopAsyncIteration:
                return
            finally:
                if done:
                    nxt = None
            yield item
    finally:
        if nxt is not None and not nxt.done():
            nxt.cancel()


def _sse(ev: Dict[str, Any]) -> str:
    return f"data: {json.dumps(ev)}\n\n"


def setup_ext_routes(upload_handler=None) -> APIRouter:
    router = APIRouter(prefix="/api/ext", tags=["ext"])

    async def _body(request: Request) -> Dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "Send a JSON body")
        if not isinstance(body, dict):
            raise HTTPException(400, "Send a JSON object")
        return body

    @router.get("/me")
    async def me(request: Request) -> Dict[str, Any]:
        owner = ext_owner(request)
        from src.mods.host_api import available_models
        from routes.model_routes import resolve_default_chat
        admin = _is_admin(request, owner)
        models = [{"id": m["model"], "name": m["name"], "endpoint_id": m["endpoint_id"],
                   "endpoint_name": m["endpoint_name"]} for m in available_models(_scope(owner), admin)]
        dc = resolve_default_chat(owner or "", admin) or {}
        return {"user": owner, "models": models, "default_model": str(dc.get("model") or ""),
                "default_endpoint_id": str(dc.get("endpoint_id") or "")}

    @router.get("/sessions")
    async def sessions(request: Request) -> List[Dict[str, Any]]:
        owner = ext_owner(request)
        from src import chat_prefs, private_chats
        from src.mods.host_api import recent_chats
        private = private_chats.private_ids()
        out = []
        for sid, sess, last in recent_chats(_scope(owner)):
            if sid in private or _hidden(sess):
                continue
            out.append({"id": sid, "title": getattr(sess, "name", "") or "Untitled",
                        "updated_at": _iso(last), "has_instructions": bool(chat_prefs.instructions(sid))})
            if len(out) >= MAX_SESSIONS:
                break
        return out

    @router.post("/sessions")
    async def new_session(request: Request) -> Dict[str, Any]:
        owner = ext_owner(request)
        body = await _body(request)
        from routes.model_routes import resolve_default_chat
        from routes.session_routes import create_direct_chat
        from src.mods.host_api import _sm
        dc = resolve_default_chat(owner or "", _is_admin(request, owner)) or {}
        model, endpoint_id = str(dc.get("model") or ""), str(dc.get("endpoint_id") or "")
        if not (model and endpoint_id):
            raise HTTPException(409, "No default model is set (Settings > AI Defaults)")
        title = _title(body.get("title")) or "Side panel chat"
        try:
            sid, sess = create_direct_chat(_sm(), _scope(owner), model, endpoint_id, name=title)
        except HTTPException:
            raise HTTPException(409, "The default model's endpoint is not available")
        if body.get("instructions"):
            _set_instructions(sid, body.get("instructions"))
        return {"id": sid, "title": getattr(sess, "name", title) or title}

    @router.patch("/sessions/{sid}")
    async def edit_session(request: Request, sid: str) -> Dict[str, Any]:
        owner = ext_owner(request)
        body = await _body(request)
        sess = _chat(owner, sid)
        if "title" in body:
            title = _title(body.get("title"))
            if not title:
                raise HTTPException(400, "title cannot be empty")
            from src.mods.host_api import _sm
            _sm().update_session_name(sid, title)
        if "instructions" in body:
            _set_instructions(sid, body.get("instructions"))
        from src import chat_prefs
        return {"id": sid, "title": getattr(sess, "name", "") or "Untitled",
                "instructions": chat_prefs.instructions(sid)}

    @router.get("/sessions/{sid}")
    async def one_session(request: Request, sid: str) -> Dict[str, Any]:
        owner = ext_owner(request)
        sess = _chat(owner, sid)
        from src import chat_prefs
        return {"id": sid, "title": getattr(sess, "name", "") or "Untitled",
                "instructions": chat_prefs.instructions(sid)}

    @router.post("/sessions/{sid}/stop")
    async def stop(request: Request, sid: str) -> Dict[str, Any]:
        """Stop the chat's running reply: the web app's own Stop (what it said
        so far is kept). Closing the /ask stream does not stop it."""
        owner = ext_owner(request)
        _chat(owner, sid)
        out = await stop_chat_turn(request, owner, sid)
        return {"ok": True, "stopped": bool((out or {}).get("stopped"))}

    @router.get("/sessions/{sid}/messages")
    async def messages(request: Request, sid: str) -> List[Dict[str, Any]]:
        owner = ext_owner(request)
        sess = _chat(owner, sid)
        out = [v for v in (message_view(m) for m in list(getattr(sess, "history", None) or [])) if v]
        return out[-MAX_MESSAGES_SHOWN:]

    @router.post("/ask")
    async def ask(request: Request):
        owner = ext_owner(request)
        body = await _body(request)
        sid = str(body.get("session_id") or "").strip()
        message = str(body.get("message") or "").strip()
        if not sid:
            raise HTTPException(400, "session_id is required")
        if not message or len(message) > MAX_MESSAGE:
            raise HTTPException(400, f"message must be 1 to {MAX_MESSAGE} characters")
        mode = str(body.get("mode") or "chat").lower()
        if mode not in ("agent", "chat"):
            raise HTTPException(400, 'mode must be "agent" or "chat"')
        sess = _chat(owner, sid)
        pages = norm_pages(body)
        files = decode_files(body.get("files"))
        image = decode_image(body["image"]) if body.get("image") else None
        if (files or image) and upload_handler is None:
            raise HTTPException(503, "Uploads are not available")

        want = str(body.get("model") or "").strip()
        if want and want != getattr(sess, "model", ""):
            from src.mods.host_api import available_models
            from routes.session_routes import switch_session_model
            pick = next((m for m in available_models(_scope(owner), _is_admin(request, owner))
                         if m["model"] == want), None)
            if not pick:
                raise HTTPException(400, "That model is not one you can pick")
            try:
                switch_session_model(sess, sid, pick["model"], pick["url"], pick["endpoint_id"], _scope(owner))
            except HTTPException:
                raise HTTPException(409, "That model's endpoint is not available")

        client_ip = request.client.host if request.client else "ext"

        async def save(raw: bytes, mime: str, name: str) -> str:
            """Save as the web app's upload does, attached to this turn."""
            from starlette.datastructures import Headers, UploadFile
            up = UploadFile(io.BytesIO(raw), size=len(raw), filename=name,
                            headers=Headers({"content-type": mime}))
            meta = await asyncio.to_thread(upload_handler.save_upload, up, client_ip,
                                           owner=_scope(owner), session_id=sid)
            return meta["id"]

        att_ids: List[str] = []
        if image:
            raw, mime, ext = image
            att_ids.append(await save(raw, mime, f"screenshot.{ext}"))
        for raw, mime, name in files:
            att_ids.append(await save(raw, mime, name))

        from routes.chat_routes import _public_base
        base = (_public_base(request) or "").rstrip("/")
        chat_url = f"{base}/#{sid}" if base.startswith(("http://", "https://")) else ""
        form = {"message": message, "session": sid, "mode": mode}
        if mode == "agent":
            # The web app's Agent-mode defaults (static/js/fast/app.js agentToolFlags);
            # privileges, admin-disabled tools and approvals still apply.
            form.update({"allow_web_search": "true", "allow_bash": "true"})
        if att_ids:
            form["attachments"] = json.dumps(att_ids)

        async def gen():
            try:
                parts = []
                for page in pages:
                    doc = None
                    doc_id = str(page.get("doc_id") or "").strip()
                    if doc_id:
                        yield _sse({"type": "tool", "name": DOC_TOOL, "status": "start"})
                        doc = await fetch_google_doc(owner, doc_id, sid)
                        yield _sse({"type": "tool", "name": DOC_TOOL, "status": "done"})
                    gh = None
                    page_url = str(page.get("url") or "").strip()
                    if doc is None and page_url and github_allowed(request, owner):
                        from src import github_read
                        if github_read.is_github_url(page_url):
                            yield _sse({"type": "tool", "name": GITHUB_TOOL, "status": "start"})
                            gh = await fetch_github(page_url)
                            yield _sse({"type": "tool", "name": GITHUB_TOOL, "status": "done"})
                            img = (gh or {}).get("image") if (gh or {}).get("ok") else None
                            if img and upload_handler is not None:
                                att_ids.append(await save(img["bytes"], img["mime"],
                                                          img["name"][:120] or "github-image"))
                                form["attachments"] = json.dumps(att_ids)
                    parts.append((page, doc, gh))
                ctx_text = pages_context(parts)
                turn_context = []
                if ctx_text:
                    from src.prompt_security import untrusted_context_message
                    turn_context.append(untrusted_context_message("browser page", ctx_text))
                try:
                    resp = await start_chat_turn(request, owner, form, turn_context)
                except HTTPException as e:
                    yield _sse({"type": "error", "message": str(e.detail)})
                    return
                if getattr(resp, "status_code", 200) >= 400 or not hasattr(resp, "body_iterator"):
                    yield _sse({"type": "error", "message": "The chat could not take the message"})
                    return
                async for ev in with_pings(translate(resp.body_iterator, chat_url)):
                    yield PING if ev is None else _sse(ev)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("[ext] ask failed in %s", sid[:8])
                yield _sse({"type": "error", "message": f"The reply failed ({type(e).__name__})"})

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return router
