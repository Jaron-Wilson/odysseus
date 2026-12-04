"""The gateway's ``auto`` model: pick a model for each conversation, and read images for models that cannot.

Asked for on 2026-10-29: opencode (or any client) asks the Odysseus gateway for ``auto`` and Odysseus decides where
the request goes, so a quick question does not wait in line for the big model, and an image sent to a text-only model
is still understood. In order:

1. Rules that always hold, checked on every request:
   - a conversation longer than the chosen model can read goes to the first long-context model that can read it
     and can be used now; when none can, the client gets a "maximum context length" error, so it compacts the
     conversation (an image counts as a fixed amount, not as the length of its data). A model's window is the least
     of a tenth under its trained ``context``, its ``max_prompt`` (what its server or GPU memory really holds) and
     what it ran out of memory on lately; the prompt must fit with ``answer_reserve`` tokens left for the answer.
     This holds for a conversation's kept route too: it keeps its label (hard), never a model it no longer fits.
     The error comes at once ("prompt of N tokens is larger than any local model's window (max M)"), not after a
     request that waits for the server to run out of memory;
   - a model whose server answers with an out-of-memory error (ROCm, CUDA, Ollama) is not sent prompts that large
     for ``oom_ttl_s``, and the gateway retries the request once on another model that fits (``note_oom``);
   - cloud models (endpoints in ``cloud``, and auto:remote's own models) are used only by auto:remote;
   - an endpoint that is offline, outside the hours it may be used (``unavailable``: the lab's arrietty is never
     used on Monday mornings), or busy with as many gateway requests as it can take at once (arrietty runs one at a
     time), is skipped for the next model on the fallback list. When nothing is left, a busy one waits its turn;
     an offline one is an error, not a request sent to a model that cannot answer.
2. Chat, easy or hard, decided on a new message from the user (not on tool results), by comparing an embedding of
   the message with labeled example prompts (``embeddinggemma`` on the desktop). First easy or hard: when the two are
   nearly tied, a small model breaks the tie. Then, for an easy one, chat or easy: a plain question that needs no
   tools or files ("what does git stash pop do?") goes to the tiny chat model with the tool list removed, but only
   on a conversation's first step, with no images and no file named, and only when it is clearly a question; a near
   tie stays easy. The answer is kept for the conversation, so one session keeps one model; it can only move up
   (chat, easy, hard), never back.
3. Images: when the model chosen cannot read images, each image is replaced with a description from the vision
   model (``describer``), written for the user's question: a detailed description, then a verbatim transcript of
   the text in it, as ``[image N (ref R), described by <describer>: ...]``. Descriptions are cached by image (and
   question), since clients such as opencode send the whole conversation again on every step. Which models read
   images: the ``vision`` and ``text_only`` settings, else the server (Ollama /api/show, llama-server /props), else
   assumed to. Image parts read: OpenAI ``image_url`` (links and base64 data: URLs), ``input_image``, and
   Anthropic-style ``image`` blocks. At most ``max_images`` new descriptions per request; when the describer cannot
   answer and tesseract is installed (it is never installed for this), its OCR text is used instead.
   The same relay (``relay_images``) also serves a model asked for by name, not only auto (``describe_direct``).

Levels, like a ChatGPT model's (asked for on 2026-10-30): ``auto`` (also ``auto:default``) decides as above;
``auto:fast`` never uses the strong model (chat or easy only); ``auto:hard`` always uses it, with no classifying. The
rules in 1 and the image descriptions in 3 hold at every level.

``auto:remote`` (asked for the same day): decided the same way, on this network, but answered by a ChatGPT model
chosen for the kind of task, each with its own reasoning effort (``remote`` in the settings): a plain question goes
to GPT-6 Luna, an easy one to GPT-6.1 Terra, a hard one to GPT-6.1 Sol. An effort the client sends is kept. When the
ChatGPT model is offline, the fallback list is used as at the other levels.

Settings: DEFAULTS below, with any keys in <data>/gateway_router.json on top. Every decision is logged to
<data>/logs/gateway_router.jsonl with the route and the reason, never the content of a message. The log also holds
the opencode session id (``session``) and its parent's (``parent``, for a sub-agent) when the client sent them in
``x-opencode-session-id`` / ``X-Session-Id`` / ``x-opencode-parent-session-id``: ids only. ``session_stats()`` totals
them for GET /v1/router/session/<id>.

Turning models off (``"disabled": ["chatgpt:gpt-6.1-sol"]``): model ids auto never picks, at any level, for anything:
the answer (remote table, strong, fast, chat, long, fallback) and the helpers (tiebreak, describer, embed_via). When
the model a route would use is disabled, the nearest allowed one is used, in this order:
  - auto:remote: the same route's own entry first; then the next weaker route (hard, easy, chat), then, last, a
    stronger one. The reasoning effort stays the one of the route asked for (hard keeps "high" on Terra).
  - other levels: the model picked, then the long-context models (when too long), then the fallback list, each with
    the disabled ones skipped.
  - when nothing is left the request gets the 503 "no model can take the request" error, naming what was skipped.
  - the tiebreaker off: a near tie reads as hard; embed_via off: embeddings are unavailable, so hard; the describer
    off: an image is replaced by a note that it could not be described.
The decision's ``reason`` says "<model> is turned off for auto" for each model skipped.
"""
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import socket
import threading
import time
from collections import OrderedDict
from typing import Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

AUTO_IDS = ("auto", "odysseus:auto")
LEVELS = ("default", "fast", "hard", "remote")      # auto:<level>; plain auto is default
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def level_of(model_id: str) -> Optional[str]:
    """The level an auto model id asks for ("default", "fast", "hard" or "remote"), or None for a model that is not
    auto."""
    m = str(model_id or "").strip().lower()
    for base in AUTO_IDS:
        if m == base:
            return "default"
        if m.startswith(base + ":") and m[len(base) + 1:] in LEVELS:
            return m[len(base) + 1:]
    return None


def model_ids() -> List[Tuple[str, str]]:
    """The auto models to list in /v1/models, with what each does."""
    return [("auto", "picks a model for each conversation"),
            ("auto:fast", "never the strong model"),
            ("auto:hard", "always the strong model"),
            ("auto:remote", "ChatGPT models: Luna for plain questions, Terra for easy work, Sol for hard work")]


# How each level is named where people read it (the chat's model picker and the label on a reply).
LEVEL_NAMES = {"default": "Auto", "fast": "Auto (fast)", "hard": "Auto (hard)", "remote": "Auto (remote)"}


def display_name(model_id: str) -> str:
    """"Auto", "Auto (fast)", "Auto (hard)" or "Auto (remote)" for an auto model id; the id itself otherwise."""
    return LEVEL_NAMES.get(level_of(model_id) or "", str(model_id or ""))

DEFAULTS: Dict = {
    "enabled": True,
    "chat": "desktop-jaron:gemma3:1b",          # plain questions; it has no tools, so they are removed
    "fast": "desktop-jaron:qwen3:8b",
    "strong": "a-liberty-11435:qwen3.8:27b",
    # the long-context models, tried in order (a list, or one model)
    "long": ["a-liberty-11435:qwen3.8:27b"],
    # tried in order when the model picked is offline or busy
    "fallback": ["desktop-jaron:qwen3:8b"],
    "describer": "desktop-jaron:qwen2.5vl:7b",
    # Images for models that cannot read them (asked for on 2026-12-02: a text-only model should still "see"):
    "describe_images": True,     # off: images are sent as they are, to every model
    "describe_direct": True,     # also for a model asked for by name (not auto), when it is known not to read images
    "max_images": 4,             # new descriptions per request; more images get a note instead (cached ones are free)
    "ocr_fallback": True,        # when the describer cannot answer: tesseract, only if it is installed on the server
    # what a model reads, by model id or bare model name, for servers that do not say (llama-server without /props,
    # vLLM): "text_only" are never sent images, "vision" are never asked
    "text_only": [],
    "vision": [],
    # auto:remote: the model and reasoning effort for each route (they all read images and take tools)
    "remote": {
        "chat": {"model": "chatgpt:gpt-6-luna", "effort": "none"},
        "easy": {"model": "chatgpt:gpt-6.1-terra", "effort": "low"},
        "hard": {"model": "chatgpt:gpt-6.1-sol", "effort": "high"},
    },
    "embed_via": "desktop-jaron:qwen3:8b",       # a model on the endpoint that also serves the embedding model
    "embed_model": "embeddinggemma",
    "embed_prefix": "task: classification | query: ",     # the task prompt embeddinggemma was trained with
    # measured 2026-10-29 on 12 prompts: embeddinggemma 12/12 with a gap of 0.158 between the closest easy and hard,
    # nomic-embed-text 12/12 with 0.056; for near ties qwen3:8b got 11/12 and gemma3:1b 10/12
    "tiebreak": "desktop-jaron:qwen3:8b",
    "tie_margin": 0.02,
    "chat_margin": 0.03,     # chat must beat easy by this much; measured: questions +0.07 to +0.20, actions below +0.02
    # how many gateway requests an endpoint takes at once (by endpoint slug); not listed = no limit
    "concurrency": {"a-liberty-11435": 1},
    # hours an endpoint must not be used (by endpoint slug), as "Mon 00:00-12:00" (a day, or "*" for every day), in
    # "timezone". The lab asked on 2026-11-02 that arrietty not be used on Monday mornings; also, it is reached only
    # through a Slurm job, so when no job is running its tunnel is closed and it reads as offline.
    "unavailable": {"a-liberty-11435": ["Mon 00:00-12:00"]},
    "timezone": "America/New_York",
    # trained context, in tokens, by model name (the part after the endpoint slug)
    "context": {"qwen3.8:27b": 262144, "qwen3.8-27b": 262144, "gemma4:26b": 262144, "gpt-oss:20b": 131072,
                "qwen3:8b": 40960, "gemma3:1b": 32768, "qwen2.5vl:7b": 128000, "llama3.2-vision": 131072, "deepseek-r1:8b": 131072,
                "llama3.1": 131072},
    # The largest prompt, in tokens, a model can really be sent, by model id, endpoint slug or model name: the
    # server's own window (Ollama num_ctx, llama-server --ctx-size) or what its GPU memory holds, when that is less
    # than the trained "context". The lab's arrietty ran out of GPU memory ("ROCm error: out of memory") on prompts
    # of about 60k tokens on 2026-12-03, though qwen3.8:27b is trained for 262k. Not listed: the trained context.
    "max_prompt": {"a-liberty-11435": 49152},
    # tokens kept free for the answer: a prompt fits a model when prompt + answer_reserve is inside its window
    "answer_reserve": 4096,
    # after an out-of-memory answer, how long a model is not sent prompts that large again (seconds)
    "oom_ttl_s": 1800,
    # cloud endpoints (by slug) that plain auto, auto:fast and auto:hard never use; auto:remote's own models are
    # also never used at those levels
    "cloud": ["chatgpt"],
    "examples": {
        "chat": [
            "what does git rebase do?",
            "explain what a mutex is",
            "what's the difference between TCP and UDP?",
            "how do I exit vim?",
            "what's the command to list docker containers?",
            "what is a closure in JavaScript?",
            "what does HTTP 502 mean?",
            "how do list comprehensions work in python?",
            "what's a good name for a function that parses dates?",
            "is python pass by reference?",
            "what does chmod 755 mean?",
            "when should I use a set instead of a list?",
        ],
        "easy": [
            "what does this function return?",
            "rename this variable to something clearer",
            "fix the typo in the README",
            "add a comment explaining this line",
            "convert this list to a set",
            "what time zone is the server in?",
            "summarize this file in two sentences",
            "is this json valid?",
            "show me the git log for the last 5 commits",
            "what port does this service listen on?",
            "change the default timeout in config.py to 30",
            "run the tests and tell me what fails",
        ],
        "hard": [
            "find out why the server keeps crashing and fix it",
            "refactor the payment module to support subscriptions, with tests",
            "build a new settings page with a form, an API route and tests",
            "debug this race condition between the poller and the web handler",
            "design a caching layer for the API and implement it",
            "migrate the database schema and write the migration with a rollback",
            "the tests fail intermittently on CI, investigate and fix the root cause",
            "port this Python service to TypeScript",
            "review this pull request for correctness and security problems",
            "implement the lab assignment from the instructor's spec, matching the exe output exactly",
            "write a parser for this file format and handle every edge case",
            "plan and build a multi-step feature across the backend and frontend",
        ],
    },
}

_lock = threading.Lock()
_desc_lock = threading.Lock()
_sticky: Dict[str, Dict] = {}            # conversation key -> {"route", "seen", "at"}
_inflight: Dict[str, int] = {}           # endpoint slug -> gateway requests in progress
_vision: Dict[str, bool] = {}            # model id -> reads images
_online: Dict[str, Tuple[float, bool]] = {}
_example_vecs: Dict[str, List[List[float]]] = {}
# The embedding of a message, by the embedding settings and the text: short replies ("ok", "continue", "do it")
# come up again and again across chats, and each embedding is a call to the embedding server (about 0.4 s
# measured 2026-11-29). Only for the real embedder (a test passing its own ``embed`` is never served from it).
_query_vecs: "OrderedDict[str, List[float]]" = OrderedDict()
QUERY_VEC_CACHE_MAX = 512
STICKY_MAX = 2000
STICKY_TTL_S = 12 * 3600
ONLINE_TTL_S = 20
DESCRIPTION_CACHE_MAX = 400


# ── settings, log, caches ─────────────────────────────────────────────────

def _data_dir() -> str:
    from src.constants import DATA_DIR
    return DATA_DIR


def _config_path() -> str:
    return os.path.join(_data_dir(), "gateway_router.json")


def config() -> Dict:
    path = _config_path()
    try:
        with open(path) as f:
            saved = json.load(f)
        if not isinstance(saved, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        saved = {}
    except Exception as e:
        logger.warning("gateway router: %s unreadable (%s); using the defaults", path, e)
        saved = {}
    return {**DEFAULTS, **saved}


def enabled() -> bool:
    return bool(config().get("enabled"))


def disabled_models(cfg: Dict) -> set:
    """Model ids auto must never pick ("disabled" in the settings: a list, or one id)."""
    v = cfg.get("disabled") or []
    return {v} if isinstance(v, str) else {str(x) for x in v if x}


def _log(entry: Dict) -> None:
    try:
        d = os.path.join(_data_dir(), "logs")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "gateway_router.jsonl")
        if os.path.exists(p) and os.path.getsize(p) > 2_000_000:
            os.replace(p, p + ".1")
        with open(p, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass
    logger.info("gateway auto -> %s (%s)", entry.get("model"), entry.get("reason"))


SESSION_RE = re.compile(r"^ses_[A-Za-z0-9]{1,80}$")


def session_ids(headers) -> Tuple[Optional[str], Optional[str]]:
    """(session, parent): opencode's session ids from the request headers, each only when it is a well-formed id.
    ``x-opencode-session-id`` first, then ``X-Session-Id``; the parent is set for a sub-agent's chat."""
    def pick(*names):
        for n in names:
            v = str(headers.get(n) or "")
            if SESSION_RE.fullmatch(v):
                return v
        return None
    return pick("x-opencode-session-id", "x-session-id"), pick("x-opencode-parent-session-id")


def _log_path() -> str:
    return os.path.join(_data_dir(), "logs", "gateway_router.jsonl")


_stats_cache: Dict = {"key": None, "rows": []}
STATS_MAX_LINES = 20000
STATS_MAX_BYTES = 8_000_000


def _recent_rows() -> List[Dict]:
    """The newest decisions (at most STATS_MAX_LINES, from the last STATS_MAX_BYTES of the log), cached until the log
    changes (size and modification time)."""
    p = _log_path()
    try:
        st = os.stat(p)
    except OSError:
        return []
    key = (st.st_size, st.st_mtime_ns, p)
    with _lock:
        if _stats_cache["key"] == key:
            return _stats_cache["rows"]
    rows: List[Dict] = []
    try:
        with open(p, "rb") as f:
            start = max(0, st.st_size - STATS_MAX_BYTES)
            f.seek(start)
            data = f.read()
        lines = data.split(b"\n")
        if start:
            lines = lines[1:]               # the first line is cut
        for line in lines[-STATS_MAX_LINES:]:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                rows.append(r)
    except OSError:
        return []
    with _lock:
        _stats_cache.update(key=key, rows=rows)
    return rows


def _model_shares(rows: List[Dict]) -> List[Dict]:
    counts: Dict[str, int] = {}
    for r in rows:
        m = r.get("model") or ""
        if m:
            counts[m] = counts.get(m, 0) + 1
    total = sum(counts.values())
    return [{"model": m, "count": n, "share": round(n / total, 4)}
            for m, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def aggregate_session(rows: List[Dict], session_id: str) -> Dict:
    """Totals for one opencode session from decision rows (oldest first): its own requests, and its sub-agents'
    (rows whose ``parent`` is this session). A request that was refused (no model) counts in ``requests`` but has no
    model."""
    own = [r for r in rows if r.get("session") == session_id]
    kids = [r for r in rows if r.get("parent") == session_id and r.get("session") != session_id]
    routes: Dict[str, int] = {}
    for r in own:
        k = r.get("route") or "?"
        routes[k] = routes.get(k, 0) + 1
    last = None
    if own:
        r = own[-1]
        eff = re.search(r" at (\w+) effort", str(r.get("reason") or ""))
        last = {"at": r.get("at"), "model": r.get("model"), "route": r.get("route"), "level": r.get("level"),
                "effort": eff.group(1) if eff else None, "how": r.get("how"), "reason": r.get("reason"),
                "tokens": r.get("tokens")}
    return {"session": session_id, "requests": len(own), "models": _model_shares(own), "routes": routes,
            "last": last, "children": {"requests": len(kids), "models": _model_shares(kids)}}


def session_stats(session_id: str) -> Dict:
    return aggregate_session(_recent_rows(), session_id)


def _desc_path() -> str:
    return os.path.join(_data_dir(), "gateway_router_images.json")


def _desc_cache() -> Dict[str, str]:
    try:
        with open(_desc_path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _desc_save(fresh: Dict[str, str]) -> None:
    """Add new descriptions to the cache file: read again and merged under a lock, so two requests describing at
    the same time do not drop each other's, and written whole (a temp file renamed over it). The newest
    DESCRIPTION_CACHE_MAX are kept."""
    with _desc_lock:
        cache = _desc_cache()
        for k, v in fresh.items():
            cache.pop(k, None)
            cache[k] = v
        if len(cache) > DESCRIPTION_CACHE_MAX:
            cache = dict(list(cache.items())[-DESCRIPTION_CACHE_MAX:])
        path = _desc_path()
        try:
            with open(path + ".tmp", "w") as f:
                json.dump(cache, f)
            os.replace(path + ".tmp", path)
        except OSError:
            pass


# ── in-flight requests per endpoint (all gateway traffic, not only auto) ──

def slug_of(model_id: str) -> str:
    return (model_id or "").split(":", 1)[0]


def begin(model_id: str) -> None:
    with _lock:
        s = slug_of(model_id)
        _inflight[s] = _inflight.get(s, 0) + 1


def end(model_id: str) -> None:
    with _lock:
        s = slug_of(model_id)
        _inflight[s] = max(0, _inflight.get(s, 0) - 1)


def _busy(cfg: Dict, model_id: str) -> bool:
    limit = (cfg.get("concurrency") or {}).get(slug_of(model_id))
    return bool(limit) and _inflight.get(slug_of(model_id), 0) >= int(limit)


def _reachable(url: str) -> bool:
    """Can a TCP connection be made to the model's server (cached for a few seconds)?"""
    now = time.time()
    hit = _online.get(url)
    if hit and now - hit[0] < ONLINE_TTL_S:
        return hit[1]
    u = urlparse(url)
    ok = True
    if u.scheme not in ("http", "https"):
        # An add-on's endpoint (mod://chatgpt/v1) has no host to open a socket to: "chatgpt" was looked up as a
        # host name, so ChatGPT always read as offline and auto:remote fell back to a local model (88 times in the
        # decision log by 2026-11-01).
        _online[url] = (now, True)
        return True
    if u.hostname:
        try:
            with socket.create_connection((u.hostname, u.port or (443 if u.scheme == "https" else 80)), timeout=2):
                pass
        except OSError:
            ok = False
    _online[url] = (now, ok)
    return ok


# ── reading the request ───────────────────────────────────────────────────

def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


IMAGE_TYPES = ("image_url", "input_image", "image")


def _is_image(part) -> bool:
    """An image content part: OpenAI chat ``image_url``, OpenAI Responses ``input_image``, or an Anthropic-style
    ``image`` block (some clients send those inside an OpenAI request)."""
    return isinstance(part, dict) and part.get("type") in IMAGE_TYPES


def image_url_of(part: Dict) -> str:
    """The image as a URL (an http(s) link or a data: URL), whatever shape of part it came in; "" when it has none."""
    if not _is_image(part):
        return ""
    if part.get("type") == "image":
        src = part.get("source") or {}
        if isinstance(src, dict):
            if src.get("type") == "base64" and src.get("data"):
                return f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}"
            if src.get("url"):
                return str(src["url"])
        return ""
    v = part.get("image_url")
    if isinstance(v, dict):
        v = v.get("url")
    return str(v or "")


def image_ref(url: str) -> str:
    """A short, stable name for an image (from its bytes, so the same image always gets the same one)."""
    return hashlib.sha256((url or "").encode()).hexdigest()[:12]


def _images_in(messages: List[Dict]) -> int:
    n = 0
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            n += sum(1 for p in c if _is_image(p))
    return n


IMAGE_TOKENS = 1500     # what one image costs a model, about; its base64 data is far longer and is not text


def _without_images(messages: List[Dict]) -> List[Dict]:
    out = []
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            m = dict(m, content=[{"type": p["type"]} if _is_image(p) else p for p in c])
        out.append(m)
    return out


def estimate_tokens(payload: Dict) -> int:
    """Rough: about 3.5 characters a token, over the messages and the tool definitions, and a fixed amount for each
    image. Counting an image's base64 as text made a conversation with 3 screenshots read as 443k tokens on
    2026-11-02, too long for every model but the long-context one."""
    messages = payload.get("messages") or []
    chars = len(json.dumps(_without_images(messages))) + len(json.dumps(payload.get("tools") or []))
    return int(chars / 3.5) + IMAGE_TOKENS * _images_in(messages)


def conversation_key(messages: List[Dict]) -> str:
    """The same conversation, step after step: its first system prompt and first user message."""
    sys_ = next((_text_of(m.get("content")) for m in messages if m.get("role") == "system"), "")
    user = next((_text_of(m.get("content")) for m in messages if m.get("role") == "user"), "")
    return hashlib.sha256((sys_[:2000] + "\0" + user[:4000]).encode()).hexdigest()


def _last_user(messages: List[Dict]) -> Optional[str]:
    """The user's newest message, if the request ends with it (not with a tool result)."""
    if messages and messages[-1].get("role") == "user":
        return _text_of(messages[-1].get("content"))
    return None


RANK = ["chat", "easy", "hard"]       # a conversation's route only moves right


def _chat_ok(messages: List[Dict]) -> bool:
    """The chat model has no tools and no eyes: only for conversations that have used neither."""
    return not _images_in(messages) and not any(
        m.get("role") in ("tool", "function") or m.get("tool_calls") or m.get("function_call") for m in messages)


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def off_hours(cfg: Dict, model_id: str, at: Optional[float] = None) -> bool:
    """Is this model's endpoint inside hours it must not be used ("unavailable")?"""
    spans = (cfg.get("unavailable") or {}).get(slug_of(model_id)) or []
    if isinstance(spans, str):
        spans = [spans]
    if not spans:
        return False
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(str(cfg.get("timezone") or "America/New_York"))
    except Exception:
        tz = None
    now = datetime.fromtimestamp(time.time() if at is None else at, tz)
    day, minute = DAYS[now.weekday()], now.hour * 60 + now.minute
    for span in spans:
        m = re.fullmatch(r"\s*(\*|[A-Za-z]{3})\w*\s+(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(span))
        if not m:
            continue
        if m.group(1) != "*" and m.group(1).lower() != day:
            continue
        start, stop = int(m.group(2)) * 60 + int(m.group(3)), int(m.group(4)) * 60 + int(m.group(5))
        if start <= minute < stop:
            return True
    return False


def _longs(cfg: Dict) -> List[str]:
    v = cfg.get("long") or []
    return [v] if isinstance(v, str) else [str(x) for x in v]


def context_of(cfg: Dict, model_id: str) -> Optional[int]:
    name = model_id.split(":", 1)[1] if ":" in model_id else model_id
    table = cfg.get("context") or {}
    return next((v for k, v in table.items() if name == k or name.startswith(k + ":")), None)


def max_prompt_of(cfg: Dict, model_id: str) -> Optional[int]:
    """The "max_prompt" setting for a model: by its id, then its endpoint slug, then its model name."""
    table = cfg.get("max_prompt") or {}
    name = model_id.split(":", 1)[1] if ":" in model_id else model_id
    for key in (model_id, slug_of(model_id)):
        if key in table:
            return int(table[key])
    return next((int(v) for k, v in table.items() if name == k or name.startswith(k + ":")), None)


# Out of memory: a model whose server answered a prompt with an out-of-memory error is not sent prompts that large
# again for "oom_ttl_s" (model id -> (prompt tokens it failed on, until)). Asked for on 2026-12-03, after six
# opencode requests of about 60k tokens each waited about a minute for arrietty's "ROCm error: out of memory".
_oom: Dict[str, Tuple[int, float]] = {}
OOM_RE = re.compile(r"out of memory|outofmemory|hipErrorOutOfMemory|cudaErrorMemoryAllocation|"
                    r"failed to allocate|requires more system memory|insufficient memory", re.I)


def is_oom(text) -> bool:
    """Does an upstream error body read as the model's server running out of (GPU) memory?"""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text[:4000]).decode("utf-8", "replace")
    return bool(OOM_RE.search(str(text or "")[:4000]))


def note_oom(model_id: str, tokens: int, cfg: Optional[Dict] = None) -> None:
    """Remember that this model ran out of memory on a prompt of about ``tokens``."""
    ttl = float((cfg or config()).get("oom_ttl_s") or 1800)
    with _lock:
        prev = _oom.get(model_id)
        low = min(int(tokens), prev[0]) if prev and prev[1] > time.time() else int(tokens)
        _oom[model_id] = (low, time.time() + ttl)
    logger.warning("gateway: %s ran out of memory on about %d tokens; not sent prompts that large for %ds",
                   model_id, tokens, int(ttl))


def _oom_limit(model_id: str) -> Optional[int]:
    """A window learned from an out-of-memory answer: a tenth under the prompt that failed."""
    got = _oom.get(model_id)
    if not got:
        return None
    if got[1] <= time.time():
        with _lock:
            _oom.pop(model_id, None)
        return None
    return int(got[0] * 0.9)


def window_of(cfg: Dict, model_id: str) -> Optional[int]:
    """The most tokens (prompt and answer) a model can be sent now: a tenth under its trained context (the token
    count is an estimate), its "max_prompt", and what it ran out of memory on lately, whichever is least. None when
    nothing is known."""
    c, mp, oom = context_of(cfg, model_id), max_prompt_of(cfg, model_id), _oom_limit(model_id)
    sizes = [int(c * 0.9)] if c else []
    sizes += [x for x in (mp, oom) if x]
    return min(sizes) if sizes else None


def is_cloud(cfg: Dict, model_id: str) -> bool:
    """A cloud model: on an endpoint listed in "cloud", or one of auto:remote's models."""
    remote = {e["model"] for e in (_remote_entry(cfg.get("remote") or {}, r) for r in RANK) if e}
    return slug_of(model_id) in set(cfg.get("cloud") or []) or model_id in remote


# ── the outside world: injectable for tests ───────────────────────────────

Complete = Callable[[str, List[Dict], Optional[str], int], Awaitable[str]]


# An embeddings endpoint that cannot be reached (the PC asleep, Ollama stopped) used to cost every auto request a
# 60 second connect timeout before routing. Connecting gets a few seconds, and an endpoint that fails to connect is
# skipped for a few minutes, so auto routes straight to the strong model meanwhile.
EMBED_CONNECT_S = 4.0
EMBED_DOWN_S = 300.0
_embed_down_until: Dict[str, float] = {}


class EmbeddingsDown(RuntimeError):
    pass


async def _embed(cfg: Dict, owner: Optional[str], texts: List[str]) -> List[List[float]]:
    """Embeddings from the endpoint that serves cfg["embed_via"], Ollama native or OpenAI-style."""
    import httpx
    from src import openai_gateway as gw
    via = str(cfg.get("embed_via"))
    if time.monotonic() < _embed_down_until.get(via, 0.0):
        raise EmbeddingsDown("embeddings endpoint did not connect recently, skipped")
    url, headers, _model, _tr = await asyncio.to_thread(gw.resolve, cfg["embed_via"], owner)
    texts = [str(cfg.get("embed_prefix") or "") + t for t in texts]
    try:
        return await _embed_post(httpx, url, headers, cfg, texts)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        _embed_down_until[via] = time.monotonic() + EMBED_DOWN_S
        raise


async def _embed_post(httpx, url: str, headers: Dict, cfg: Dict, texts: List[str]) -> List[List[float]]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=EMBED_CONNECT_S)) as c:
        if url.endswith("/chat/completions"):
            r = await c.post(url[: -len("/chat/completions")] + "/embeddings", headers=headers,
                             json={"model": cfg["embed_model"], "input": texts})
            r.raise_for_status()
            return [d["embedding"] for d in r.json()["data"]]
        base = url.split("/api/")[0] if "/api/" in url else url.rstrip("/")
        r = await c.post(base + "/api/embed", headers=headers, json={"model": cfg["embed_model"], "input": texts})
        r.raise_for_status()
        return r.json()["embeddings"]


def _listed(cfg: Dict, key: str, model_id: str) -> bool:
    """Is the model in the settings list ``key`` (by its full id or by its bare name)?"""
    v = cfg.get(key) or []
    names = {v} if isinstance(v, str) else {str(x) for x in v if x}
    bare = model_id.split(":", 1)[1] if ":" in model_id else model_id
    return model_id in names or bare in names


async def _supports_images(model_id: str, owner: Optional[str]) -> bool:
    """Does the model read images? The settings first ("vision", "text_only"), then the server: Ollama's /api/show
    "capabilities", then llama-server's /props "modalities". A server that says neither is assumed to."""
    cfg = config()
    if _listed(cfg, "vision", model_id):
        return True
    if _listed(cfg, "text_only", model_id):
        return False
    if model_id in _vision:
        return _vision[model_id]
    import httpx
    from src import openai_gateway as gw
    ok = True
    try:
        url, headers, model, _tr = await asyncio.to_thread(gw.resolve, model_id, owner)
        u = urlparse(url)
        if u.scheme in ("http", "https"):
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(f"{u.scheme}://{u.netloc}/api/show", headers=headers, json={"model": model})
                if r.status_code == 200 and isinstance(r.json().get("capabilities"), list):
                    ok = "vision" in r.json()["capabilities"]
                else:
                    # llama-server (llama.cpp): a model loaded without its vision projector cannot take an image
                    r = await c.get(f"{u.scheme}://{u.netloc}/props", headers=headers)
                    mods = r.json().get("modalities") if r.status_code == 200 else None
                    if isinstance(mods, dict) and "vision" in mods:
                        ok = bool(mods["vision"])
    except Exception:
        pass
    _vision[model_id] = ok
    return ok


async def _url_of(model_id: str, owner: Optional[str]) -> str:
    from src import openai_gateway as gw
    return (await asyncio.to_thread(gw.resolve, model_id, owner))[0]


# ── easy or hard ──────────────────────────────────────────────────────────

def _cos(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _top3(q: List[float], vecs: List[List[float]]) -> float:
    """The mean of the three closest examples."""
    best = sorted((_cos(q, v) for v in vecs), reverse=True)[:3]
    return sum(best) / len(best) if best else -1.0


# a file name or a path in the message means it is about the workspace, not a plain question. A path has text on
# both sides of a slash, so "/no_think" or "/help" at the start of a message is not one
_NAMES_A_FILE = re.compile(r"(?:^|[\s`'\"(])(?:~?/?[\w.-]+/[\w./-]+|[\w-]+\.[A-Za-z][A-Za-z0-9]{0,5})(?=$|[\s`'\")?,:;!])")


async def classify(cfg: Dict, owner: Optional[str], text: str, complete: Complete,
                   embed=None) -> Tuple[str, str, Optional[float]]:
    """("chat" | "easy" | "hard", how it was decided, the hard-minus-easy margin)."""
    cacheable = embed is None
    embed = embed or (lambda texts: _embed(cfg, owner, texts))
    ex = cfg.get("examples") or DEFAULTS["examples"]
    chat_ex = list(ex.get("chat") or [])
    off = disabled_models(cfg)
    try:
        if cfg.get("embed_via") in off:
            raise RuntimeError("embed_via is turned off for auto")
        key = json.dumps(ex, sort_keys=True) + cfg.get("embed_model", "") + str(cfg.get("embed_prefix"))
        if key not in _example_vecs:
            vecs = await embed(chat_ex + ex["easy"] + ex["hard"])
            _example_vecs.clear()
            _example_vecs[key] = vecs
        vecs = _example_vecs[key]
        qkey = hashlib.sha256((key + "\0" + str(cfg.get("embed_via")) + "\0" + text[:2000]).encode()).hexdigest()
        with _lock:
            q = _query_vecs.get(qkey) if cacheable else None
            if q is not None:
                _query_vecs.move_to_end(qkey)
        if q is None:
            q = (await embed([text[:2000]]))[0]
            if cacheable:
                with _lock:
                    _query_vecs[qkey] = q
                    while len(_query_vecs) > QUERY_VEC_CACHE_MAX:
                        _query_vecs.popitem(last=False)
    except Exception as e:
        return "hard", f"embeddings unavailable ({type(e).__name__}), so the strong model", None
    nc, ne = len(chat_ex), len(ex["easy"])
    chat_v, easy_v, hard_v = vecs[:nc], vecs[nc:nc + ne], vecs[nc + ne:]
    margin = _top3(q, hard_v) - _top3(q, chat_v + easy_v)
    if abs(margin) >= float(cfg.get("tie_margin", 0.01)):
        if margin > 0:
            return "hard", "embeddings", round(margin, 4)
        how = "embeddings"
        if chat_ex and cfg.get("chat"):
            chat_by = _top3(q, chat_v) - _top3(q, easy_v)
            if chat_by >= float(cfg.get("chat_margin", 0.03)) and not _NAMES_A_FILE.search(text):
                return "chat", f"embeddings, a plain question by {chat_by:.3f}", round(margin, 4)
            how = f"embeddings, not a plain question ({chat_by:+.3f})"
        return "easy", how, round(margin, 4)
    if cfg.get("tiebreak") in off:
        return "hard", "near tie and the tiebreaker is turned off for auto", round(margin, 4)
    try:
        said = await complete(cfg["tiebreak"], [{"role": "user", "content": (
            "/no_think Is this request EASY (a quick answer, a small edit, a lookup) or HARD (multi-step coding, "
            "debugging, design or long reasoning)? Reply with one word: EASY or HARD.\n\nRequest:\n" + text[:2000])}],
            owner, 8)
    except Exception as e:
        return "hard", f"near tie and the tiebreaker failed ({type(e).__name__})", round(margin, 4)
    said = re.sub(r"<think>.*?</think>", "", said or "", flags=re.S).strip().lower()
    return ("easy" if said.startswith("easy") else "hard"), "near tie, tiebreaker", round(margin, 4)


# ── images for a model that cannot read them ──────────────────────────────

DESCRIBE_PROMPT = (
    "Describe this image for someone who cannot see it, so they can answer the question below. First a detailed "
    "description: what it is, its layout and every detail that matters. Then a line \"Visible text:\" followed by "
    "a verbatim transcript of all the text in it (code, numbers, labels, error messages), copied exactly, line by "
    "line, or \"none\". Do not guess at anything you cannot read.")
OCR_MAX_BYTES = 20 * 1024 * 1024
OCR_TIMEOUT_S = 30


def _tesseract() -> Optional[str]:
    """The tesseract binary, when it is installed (it is never installed by Odysseus)."""
    import shutil
    return shutil.which("tesseract")


def _ocr_sync(url: str) -> str:
    import base64
    import subprocess
    exe = _tesseract()
    if not exe or not url.startswith("data:") or "," not in url:
        raise RuntimeError("no OCR for this image")
    head, data = url.split(",", 1)
    raw = base64.b64decode(data) if ";base64" in head else data.encode()
    if len(raw) > OCR_MAX_BYTES:
        raise RuntimeError("image too large for OCR")
    r = subprocess.run([exe, "stdin", "stdout"], input=raw, capture_output=True, timeout=OCR_TIMEOUT_S)
    if r.returncode != 0:
        raise RuntimeError("tesseract failed")
    return r.stdout.decode("utf-8", "replace").strip()


async def _ocr(url: str) -> str:
    """The text in an image (data: URLs only), read by tesseract in a thread."""
    return await asyncio.to_thread(_ocr_sync, url)


async def describe_images(cfg: Dict, owner: Optional[str], messages: List[Dict], complete: Complete) -> Tuple[List[Dict], int, int]:
    """(messages with each image replaced by a text description, images, newly described).

    Each image becomes ``[image N (ref R), described by <describer>: <description and its visible text>]``; R names
    the image by its bytes. Descriptions are cached by image and question, so a client that sends the whole
    conversation again on every step gets them from the cache. At most ``max_images`` new images are described per
    request (the newest; the same image twice is described once); the others get a note. When the describer cannot
    answer, tesseract reads the text, if it is installed and ``ocr_fallback`` is on."""
    cache = _desc_cache()
    describer = str(cfg.get("describer") or "")
    try:
        limit = max(0, int(cfg.get("max_images", 4)))
    except (TypeError, ValueError):
        limit = 4
    found = []          # (message index, url, key), in order
    for mi, m in enumerate(messages):
        c = m.get("content") if isinstance(m, dict) else None
        if not isinstance(c, list):
            continue
        question = _text_of(c)[:1500]
        for p in c:
            if _is_image(p):
                url = image_url_of(p)
                key = hashlib.sha256(url.encode()).hexdigest()[:32] + ":" + hashlib.sha256(question.encode()).hexdigest()[:8]
                found.append((mi, url, key, question))
    if not found:
        return messages, 0, 0
    allowed, seen = set(), set()
    for _mi, url, key, _q in reversed(found):
        if key in cache or key in seen or not url:
            continue
        seen.add(key)
        if len(allowed) < limit:
            allowed.add(key)
    fresh: Dict[str, str] = {}
    texts: List[str] = []
    for n, (_mi, url, key, question) in enumerate(found, 1):
        ref = image_ref(url)
        text = cache.get(key) or fresh.get(key)
        if text is not None:
            texts.append(f"[image {n} (ref {ref}), described by {describer}: {text}]")
            continue
        if not url:
            texts.append(f"[image {n}: an image with no data, not described]")
            continue
        if key not in allowed:
            texts.append(f"[image {n} (ref {ref}): not described, more than {limit} new images in one request]")
            continue
        try:
            if not describer:
                raise RuntimeError("no describer is set")
            if describer in disabled_models(cfg):
                raise RuntimeError("the describer is turned off for auto")
            said = await complete(describer, [{"role": "user", "content": [
                {"type": "text", "text": DESCRIBE_PROMPT + (f"\n\nThe question: {question}" if question else "")},
                {"type": "image_url", "image_url": {"url": url}}]}], owner, 1200)
            said = re.sub(r"<think>.*?</think>", "", said or "", flags=re.S).strip() or "(no description)"
            fresh[key] = said
            texts.append(f"[image {n} (ref {ref}), described by {describer}: {said}]")
        except Exception as e:
            note = f"(the image could not be described: {type(e).__name__})"
            if cfg.get("ocr_fallback", True) and _tesseract():
                try:
                    ocr = await _ocr(url)
                    texts.append(f"[image {n} (ref {ref}), no description; text read by OCR: {ocr or '(no text found)'}]")
                    continue
                except Exception:
                    pass
            texts.append(f"[image {n} (ref {ref}), described by {describer}: {note}]")
    out, k = [], 0
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if not isinstance(c, list) or not any(_is_image(p) for p in c):
            out.append(m)
            continue
        parts = []
        for p in c:
            if _is_image(p):
                parts.append({"type": "text", "text": texts[k]})
                k += 1
            else:
                parts.append(p)
        out.append({**m, "content": parts})
    if fresh:
        _desc_save(fresh)
    return out, len(found), len(fresh)


async def relay_images(payload: Dict, owner: Optional[str], complete: Complete,
                       supports_images=None) -> Tuple[Dict, Optional[Dict]]:
    """For a model asked for by name (not auto): (the payload, with its images described when the model cannot read
    them, what was done or None). Only when ``describe_images`` and ``describe_direct`` are on and the model is known
    not to read images (a server that does not say is trusted to); never raises for a describing problem."""
    messages = payload.get("messages") or []
    if not _images_in(messages):
        return payload, None
    cfg = config()
    if not (cfg.get("describe_images", True) and cfg.get("describe_direct", True)):
        return payload, None
    model_id = str(payload.get("model") or "")
    supports_images = supports_images or (lambda mid: _supports_images(mid, owner))
    if await supports_images(model_id):
        return payload, None
    out, n, fresh = await describe_images(cfg, owner, messages, complete)
    info = {"images": n, "described": fresh, "reason": f"{n} image(s) described by {cfg.get('describer')}"}
    logger.info("gateway: %s cannot read images; %s (%d new)", model_id, info["reason"], fresh)
    return dict(payload, messages=out), info


# ── the decision ──────────────────────────────────────────────────────────

def _remote_entry(table: Dict, r: str) -> Optional[Dict]:
    v = table.get(r)
    if isinstance(v, str):
        v = {"model": v}
    if isinstance(v, dict) and v.get("model"):
        effort = str(v.get("effort") or "").strip().lower()
        return {"model": str(v["model"]), "effort": effort if effort in EFFORTS else None}
    return None


def remote_pick(cfg: Dict, route_: str) -> Optional[Dict]:
    """auto:remote's {"model", "effort"} for a route, from the settings; a route with none set falls back to the one
    above it (chat, then easy, then hard), so a settings file that lists only "hard" still works.

    Models in "disabled" are never returned. The order is the route's own entry (or the one above it, as said), then
    the next weaker routes (hard, easy, chat), then stronger ones; the effort stays the one of the route asked for.
    "skipped" lists the disabled models passed over; "model" is "" when every entry is disabled."""
    table = cfg.get("remote") or {}
    off = disabled_models(cfg)
    order = RANK[RANK.index(route_):] if route_ in RANK else ["hard"]
    wanted = next((e for e in map(lambda r: _remote_entry(table, r), order) if e), None)
    if not wanted:
        return None
    if route_ in RANK:
        i = RANK.index(route_)
        tries = [route_] + RANK[:i][::-1] + RANK[i + 1:]
    else:
        tries = ["hard", "easy", "chat"]
    skipped: List[str] = []
    for r in tries:
        e = _remote_entry(table, r)
        if r == route_ and not e:
            e = wanted
        if not e:
            continue
        if e["model"] in off:
            if e["model"] not in skipped:
                skipped.append(e["model"])
            continue
        return {"model": e["model"], "effort": wanted["effort"], **({"skipped": skipped} if skipped else {})}
    return {"model": "", "effort": None, "skipped": skipped}


async def route(payload: Dict, owner: Optional[str], complete: Complete, embed=None,
                reachable=None, supports_images=None, conversation: Optional[str] = None,
                no_chat: str = "", cap_easy: bool = False, session: Optional[str] = None,
                parent: Optional[str] = None) -> Tuple[Dict, Dict]:
    """(the payload to send, with "model" set to a real model, decision). Never raises for a routing problem: the
    strong model is the answer when in doubt (except at auto:fast, which never uses it). When no model can take the
    request (too long for every one that can be used now, or all of them offline), the decision has "error", with
    "status" and "code", for the client, and nothing should be sent.

    ``conversation`` names the conversation when the caller knows it (Odysseus's own chat passes its chat id), so
    the label is kept per chat; without it the conversation is recognized by its first system prompt and first user
    message, as a client of the gateway sends the whole thing again each step. ``no_chat``, when set, is why this turn
    cannot go to the chat model (it has no tools and cannot read files): "this turn uses tools" in an agent-mode chat
    turn, "this turn has attachments". ``cap_easy`` keeps this turn off the strong model, like auto:fast does (not at
    auto:hard, which asked for it): a spoken call turn, where the answer has to be quick and the hard work is handed
    to another agent. The conversation keeps its own label. ``session`` and ``parent`` are the client's session ids
    (``session_ids``), kept in the log for per-chat totals."""
    cfg = config()
    off = disabled_models(cfg)
    level = level_of(payload.get("model")) or "default"
    reachable = reachable or (lambda mid: _url_of(mid, owner))
    supports_images = supports_images or (lambda mid: _supports_images(mid, owner))
    messages = payload.get("messages") or []
    key = conversation or conversation_key(messages)
    tokens = estimate_tokens(payload)
    now = time.time()
    with _lock:
        for k in [k for k, v in _sticky.items() if now - v["at"] > STICKY_TTL_S]:
            _sticky.pop(k, None)
        st = _sticky.get(key)

    last = _last_user(messages)
    call_remote = cap_easy and level == "remote"
    label, how, margin = (st or {}).get("route"), "kept for this conversation", None
    new_message = last is not None and (not st or hashlib.sha256(last.encode()).hexdigest() != st.get("seen"))
    if level == "hard":
        label, how, new_message = "hard", "auto:hard", False
    elif new_message and label != "hard":
        got, how, margin = await classify(cfg, owner, last, complete, embed=embed)
        if got == "chat" and not call_remote and not _chat_ok(messages):
            got, how = "easy", how + ", but the conversation has used tools or has images"
        label = max(label or got, got, key=RANK.index)
    # The chat model has no tools and no eyes, so a turn that needs them moves up. auto:remote's plain-question model
    # (Luna) takes tools and images like the others, so in a call a plain question stays plain: a call that only
    # hands work to another agent should stay on the fast voice.
    if no_chat and label == "chat" and not call_remote:
        label, how = "easy", f"{how}, but {no_chat}"
    label = label or ("easy" if level == "fast" else "hard")
    with _lock:
        if len(_sticky) >= STICKY_MAX:
            _sticky.pop(next(iter(_sticky)))
        _sticky[key] = {"route": label, "at": now,
                        "seen": hashlib.sha256((last or "").encode()).hexdigest() if new_message else (st or {}).get("seen")}

    # the conversation keeps its own label; auto:fast only caps what is used this time
    capped_by = "auto:fast" if level == "fast" else ("the voice call" if cap_easy and level != "hard" else "")
    used = "easy" if capped_by and label == "hard" else label
    pick = remote_pick(cfg, used) if level == "remote" else None
    reason = [f"{label} ({how})" + (f", capped at easy by {capped_by}" if used != label else "")]
    for m in (pick or {}).get("skipped") or []:
        reason.append(f"{m} is turned off for auto")
    if pick and not pick["model"]:
        pick, model = None, ""
    else:
        model = (pick or {}).get("model") or {"hard": cfg["strong"], "chat": cfg.get("chat")}.get(used) or cfg["fast"]
    if model in off:
        if f"{model} is turned off for auto" not in reason:
            reason.append(f"{model} is turned off for auto")
        model = cfg["fast"] if model == cfg.get("chat") else model
    if pick:
        reason.append(f"auto:remote, {model}" + (f" at {pick['effort']} effort" if pick.get("effort") else ""))
    if model and model == cfg.get("chat"):
        tokens = estimate_tokens({"messages": messages})      # its tools are removed, so they do not count
    reserve = int(cfg.get("answer_reserve") or 0)
    cloud_ok = level == "remote"

    def fits(m: str) -> bool:
        w = window_of(cfg, m)
        return not (w and tokens + reserve > w)

    def size_note(m: str) -> str:
        oom = _oom_limit(m)
        w = window_of(cfg, m)
        if oom and w == oom:
            return f"{m} ran out of memory on a prompt this long lately"
        return f"{m} reads at most {w} tokens"
    too_long = False
    if model and not fits(model):
        if model == cfg.get("chat"):
            model, tokens = cfg["fast"], estimate_tokens(payload)
            reason.append(f"too long for {cfg['chat']}, so the fast model")
        if not fits(model):
            too_long = True
            # the conversation keeps its label, but not a model it no longer fits: the best one that fits is used
            reason.append(f"about {tokens} tokens (and {reserve} for the answer) is too long for {label}'s model "
                          f"({size_note(model)}), so a long-context one")
    # the model picked, then (when too long) the long-context ones, the strong one, then the fallback list and the
    # fast one; each must be able to read the conversation, be inside its hours, not busy and online. Cloud models
    # only at auto:remote.
    wider = (_longs(cfg) + [cfg.get("strong")]) if too_long else []
    cands: List[str] = []
    for m in [model] + wider + list(cfg.get("fallback") or []) + ([cfg.get("fast")] if too_long else []):
        if not m:
            continue
        if m in off:
            if f"{m} is turned off for auto" not in reason:
                reason.append(f"{m} is turned off for auto")
            continue
        if not cloud_ok and is_cloud(cfg, m):
            if f"{m} is a cloud model, used only by auto:remote" not in reason:
                reason.append(f"{m} is a cloud model, used only by auto:remote")
            continue
        if m not in cands:
            cands.append(m)
    chosen, waiting, error = None, None, None
    for cand in cands:
        if not fits(cand):
            if too_long and cand != model:
                reason.append(f"{size_note(cand)}")
            continue
        if off_hours(cfg, cand):
            reason.append(f"{slug_of(cand)} is not used at this hour")
            continue
        if _busy(cfg, cand):
            reason.append(f"{slug_of(cand)} is busy")
            waiting = waiting or cand
            continue
        try:
            if not await asyncio.to_thread(_reachable, await reachable(cand)):
                reason.append(f"{slug_of(cand)} is offline")
                continue
        except Exception:
            reason.append(f"{cand} is not available")
            continue
        chosen = cand
        break
    if not chosen and waiting:
        chosen = waiting
        reason.append(f"nothing else can take it, so it waits for {slug_of(waiting)}")
    if chosen:
        if too_long:
            reason.append(f"{chosen} reads it")
        model = chosen
    elif (cands and not any(fits(m) for m in cands)) or too_long:
        largest = max([w for w in (window_of(cfg, m) for m in cands) if w] or [0])
        why = "; ".join(reason[1:]) or "none can read it"
        # said at once, not after a request that waits a minute for the server to run out of memory; the words
        # "maximum context length" make clients such as opencode compact the conversation
        error = {"status": 400, "code": "context_length_exceeded",
                 "error": f"prompt of {tokens} tokens is larger than any local model's window (max {largest}, with "
                          f"{reserve} kept for the answer): more than the maximum context length of any model the "
                          f"auto model can use now ({why}). Compact the conversation or start a new one."}
    else:
        error = {"status": 503, "code": "model_unavailable",
                 "error": "No model the auto model can use is available now (" + "; ".join(reason[1:]) + ")."}
    out = dict(payload, model=model)
    if pick and model == pick["model"] and pick.get("effort") and not payload.get("reasoning_effort"):
        out["reasoning_effort"] = pick["effort"]
    # only the dedicated tool-less chat model loses the tools; when the chat route points at the same model as
    # fast or strong (one model for everything), the tools must stay or agents stop working
    if model == cfg.get("chat") and model not in (cfg.get("fast"), cfg.get("strong")):
        for k in ("tools", "tool_choice", "parallel_tool_calls", "functions", "function_call"):
            out.pop(k, None)
    images = _images_in(messages)
    described = 0
    if error:
        decision = {"at": round(now, 3), "conversation": key[:12], "model": "", "route": used, "level": level,
                    "label": label, "how": how, "margin": margin, "tokens": tokens, "images": images,
                    "described": 0, "reason": "; ".join(reason), "session": session, "parent": parent, **error}
        _log(decision)
        return out, decision
    if images and cfg.get("describe_images", True) and not await supports_images(model):
        out["messages"], images, described = await describe_images(cfg, owner, messages, complete)
        reason.append(f"{images} image(s) described by {cfg['describer']}")
    decision = {"at": round(now, 3), "conversation": key[:12], "model": model, "route": used, "level": level,
                "label": label, "how": how, "margin": margin,
                "tokens": tokens, "images": images, "described": described, "reason": "; ".join(reason),
                "session": session, "parent": parent}
    _log(decision)
    return out, decision
