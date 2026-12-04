# app.py — slim orchestrator
import mimetypes
import os


def register_static_mime_types() -> None:
    """Force stable JS module MIME types across platforms.

    Some native Windows setups inherit stale/incorrect registry mappings for
    ``.js``/``.mjs``, which can make Starlette serve ES modules with a non-JS
    ``Content-Type`` and cause the UI to load but fail on click. Re-register the
    standard MIME types at startup so static assets are served consistently.
    """

    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("application/javascript", ".mjs")


register_static_mime_types()

# Windows: force HuggingFace/fastembed to COPY model files instead of symlinking.
# On a network-share/UNC data dir Windows can't follow HF's symlinks ([WinError
# 1463]), so the ONNX embedding model fails to load. huggingface_hub reads this
# at import time, so set it before anything pulls it in. (Mirrored in
# src/embeddings.py for non-server entrypoints.)
if os.name == "nt":
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# Only <app root>/.env (or ODYSSEUS_ENV_FILE), never a .env in a parent
# folder: see src/env_file.py.
from src.env_file import load_env_file
load_env_file()

import asyncio
import logging
import secrets
import time
from datetime import datetime
from typing import Dict

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

# Core imports
from core.constants import (
    BASE_DIR, STATIC_DIR, SESSIONS_FILE,
    REQUEST_TIMEOUT, OPENAI_API_KEY, AUTH_FILE,
)
from core.database import SessionLocal, ApiToken
from core.middleware import (ModAwareCORSMiddleware, SecurityHeadersMiddleware, auth_error_response,
                             is_cors_preflight, is_openai_api_path, openai_auth_error)
from core.auth import AuthManager, normalize_known_username
from core.exceptions import (
    SessionNotFoundError, InvalidFileUploadError,
    LLMServiceError, WebSearchError,
)

import bcrypt as _bcrypt

from src.app_helpers import abs_join
from src.generated_images import GENERATED_IMAGE_HEADERS, resolve_generated_image_path
from starlette.responses import RedirectResponse

# ========= LOGGING =========
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
)
logger = logging.getLogger(__name__)
# Redact URL-embedded secrets (MCP tokens, ?token=...) from every log record,
# including uvicorn.access and httpx request lines.
from core.log_safety import install_log_redaction
install_log_redaction()

# ========= APP =========
# Lifespan is defined below (after all helpers it references are in scope)
# and passed to FastAPI so we can use the modern context-manager lifecycle
# instead of the deprecated @app.on_event("startup"/"shutdown") decorators.
app = FastAPI(
    title="AI Chat Application",
    description="Comprehensive AI chat with memory, research, and multi-modal capabilities",
    version="1.0.0",
)

# ========= CORS =========
allowed_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost,http://127.0.0.1").split(",")
# Starlette's CORSMiddleware, except for a sandboxed mod page's requests to its
# own /mods/<id>/~<token>/ URLs, whose CORS the mod proxy answers itself.
app.add_middleware(
    ModAwareCORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=[
        "Accept",
        "Authorization",
        "Content-Type",
        "X-API-Key",
        "X-Auth-Token",
        "X-Odysseus-Internal-Token",
        "X-Odysseus-Owner",
        "X-Requested-With",
        "X-TZ-Offset",
    ],
)

# ========= RESPONSE COMPRESSION (gzip) =========
# The frontend's text assets (style.css, index.html, the JS bundles) shipped
# uncompressed on every cold load. gzip cuts CSS/JS/HTML by ~75-85% on the wire
# with no behavioural change. Starlette's GZipMiddleware excludes
# `text/event-stream` by default, so the SSE streams (chat, shell, research,
# model-probe — all served with media_type="text/event-stream") are never
# compressed or buffered; only complete bodies over minimum_size are. The
# security-header middleware composes cleanly on top.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

# ========= SECURITY HEADERS MIDDLEWARE =========
app.add_middleware(SecurityHeadersMiddleware)


# ========= REQUEST TIMEOUT (FALLBACK FOR HUNG HANDLERS) =========
# If a single request takes longer than REQUEST_HARD_TIMEOUT, abort it and
# return 504 instead of holding the event loop hostage. Whitelisted paths
# (streaming, long-running shell exec, research) are exempt because they
# legitimately stay open. Without this, a single hung subprocess.run or
# missing-timeout httpx call locks up the entire server for everyone.
import asyncio as _asyncio
from starlette.middleware.base import BaseHTTPMiddleware as _BaseHTTPMiddleware
from starlette.responses import JSONResponse as _JSONResponse

REQUEST_HARD_TIMEOUT = float(os.getenv("REQUEST_HARD_TIMEOUT", "45"))
_TIMEOUT_EXEMPT_PREFIXES = (
    "/api/chat",            # streaming
    "/api/shell/stream",    # SSE
    "/api/research",        # multi-minute jobs
    "/api/v1/research",     # deep research for LLM agents: ?wait= holds a report call up to 300 s
    "/api/model/download",  # tmux setup may run pip installs
    "/api/model/probe",     # SSE; iterates models with up to 8s timeout each
    "/api/model-endpoints", # /probe sub-route also iterates models
    "/api/cookbook/setup",  # remote pacman/apt installs
    "/api/upload",          # large files
    "/api/image",           # diffusion proxies (inpaint/harmonize/upscale/etc.) — own 120s httpx timeout
    "/v1/",                 # OpenAI-compatible gateway: a model can take minutes to load or read a long prompt before its first byte; the gateway has its own timeouts
    "/ide/",                # the code editor proxy: long polls and big downloads stream
    "/mods/",               # mods (src/mods/proxy.py): camera streams, SSE, uploads
    "/api/mods/",           # installing a mod clones and runs its setup
    "/api/ext/",            # the browser extension: its ask is an SSE reply, its voice routes speak and listen
)


class _RequestTimeoutMiddleware(_BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path or ""
        if any(path.startswith(p) for p in _TIMEOUT_EXEMPT_PREFIXES):
            return await call_next(request)
        try:
            return await _asyncio.wait_for(call_next(request), timeout=REQUEST_HARD_TIMEOUT)
        except _asyncio.TimeoutError:
            return _JSONResponse(
                {"detail": f"Request exceeded {REQUEST_HARD_TIMEOUT:.0f}s timeout"},
                status_code=504,
            )


class _InteractiveActivityMiddleware(_BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        from src.interactive_gate import should_track_interactive_request, track_interactive_request

        path = request.url.path or ""
        if not should_track_interactive_request(path, request.method):
            return await call_next(request)
        async with track_interactive_request(path, request.method):
            return await call_next(request)


app.add_middleware(_RequestTimeoutMiddleware)
app.add_middleware(_InteractiveActivityMiddleware)

# ========= AUTH =========
from routes.auth_routes import setup_auth_routes, SESSION_COOKIE

auth_manager = AuthManager()
app.state.auth_manager = auth_manager
AUTH_ENABLED = os.getenv("AUTH_ENABLED", "true").lower() != "false"
LOCALHOST_BYPASS = os.getenv("LOCALHOST_BYPASS", "false").lower() == "true"
if LOCALHOST_BYPASS:
    logger.warning("LOCALHOST_BYPASS is enabled, loopback requests bypass authentication. Do not expose this instance to a network.")

if AUTH_ENABLED:
    AUTH_EXEMPT_EXACT = {
        "/api/auth/setup",
        "/api/auth/signup",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/status",
        # The Google endpoints have to work while logged out: that is the
        # entire point of them. /google/start and /google/callback carry
        # their own state token, and /google/config only reports whether the
        # button should be drawn.
        "/api/auth/google/config",
        "/api/auth/google/start",
        "/api/auth/google/callback",
        "/api/auth/features",
        "/api/auth/settings",
        "/api/auth/integrations/presets",
        "/api/health",
        "/api/version",
        "/login",
    }
    # /sw.js is the service worker, served from the root so it gets root scope.
    # It has to be fetchable before anyone is logged in: redirecting it to
    # /login makes registration fail, which silently costs both offline caching
    # and push notifications. It is the same public asset as /static/sw.js.
    # /api/mods/v1/ is the mod API: mods have no session, and every route
    # there checks the mod's own bearer token and permissions
    # (src/mods/routes.py).
    AUTH_EXEMPT_PREFIXES = ["/static", "/sw.js", "/api/mods/v1/"]
    # Dynamic paths whose own handler proves identity via a path-embedded
    # secret instead of the session/bearer auth. The route handler at
    # routes/task_routes.py validates the per-task `webhook_token` itself
    # and returns 404 on mismatch, so the path is the credential — the
    # UI labels these URLs "no auth needed" precisely because external
    # callers (Zapier, n8n, curl) can't supply a session cookie. Without
    # this exemption AuthMiddleware rejects every POST with 401 before
    # the token is ever checked.
    import re as _re
    AUTH_EXEMPT_PATTERNS = [
        _re.compile(r"^/api/tasks/[^/]+/webhook/[^/]+/?$"),
        # Adding a device: the install script and the phone's pairing page run
        # on a device that is not logged in. The one-time code in the path is
        # the credential; routes/enroll_routes.py checks it and 404s otherwise.
        _re.compile(r"^/enroll/[a-z2-9]{16}/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)?/?$"),
        # A mod's webhooks (the Phone & Messages mod's texts from the phone,
        # Twilio's calls, Linphone's provisioning): /mods/<id>/public/...
        # reaches the mod without a sign-in only when it was granted
        # public.http; src/mods/proxy.py checks that and the mod checks its
        # own secrets (docs/mods.md, "Public paths").
        _re.compile(r"^/mods/[a-z][a-z0-9-]{1,31}/public/.*$"),
        # The phone's SMS Forwarder still posts to the address it had before
        # texting became a mod; src/mods/legacy_urls.py hands it to the mod,
        # which checks the secret in the path as before.
        _re.compile(r"^/api/sms/inbound/[A-Za-z0-9_-]{32,64}/?$"),
        # A mod's page and its requests, loaded in a sandboxed frame that
        # sends no cookie. The signed frame token after "~" is the
        # credential; src/mods/proxy.py checks it and refuses anything else.
        _re.compile(r"^/mods/[a-z][a-z0-9-]{1,31}/~[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(/.*)?$"),
    ]

    def _is_auth_exempt(path: str) -> bool:
        if path in AUTH_EXEMPT_EXACT:
            return True
        if any(path.startswith(p) for p in AUTH_EXEMPT_PREFIXES):
            return True
        return any(p.match(path) for p in AUTH_EXEMPT_PATTERNS)

    # In-memory token cache: prefix → list[(token_id, token_hash, owner, scopes)]. The DB
    # query was running on every API-bearer request and scanning bcrypt
    # checks linearly. With this cache, we hit the DB only when the cache
    # version bumps (token created/revoked) — see _token_cache_invalidate
    # in app.state, called by routes/api_token_routes.
    _token_cache: dict = {}
    _token_cache_lock = _asyncio.Lock()
    _token_cache_dirty = True
    TOKEN_MISS_REFRESH_S = 10.0
    TOKEN_CACHE_MAX_AGE_S = 60.0
    _token_miss_refresh = [0.0]
    _token_cache_loaded = [0.0]

    def _token_cache_invalidate():
        nonlocal_dict = app.state.__dict__
        nonlocal_dict["_token_cache_dirty"] = True
    app.state.invalidate_token_cache = _token_cache_invalidate
    app.state._token_cache = _token_cache
    app.state._token_cache_loaded = _token_cache_loaded
    app.state._token_miss_refresh = _token_miss_refresh
    app.state._token_cache_dirty = True

    def _refresh_token_cache():
        """Rebuild the prefix→[(id,hash)] map from the DB."""
        from collections import defaultdict
        new_map = defaultdict(list)
        db = SessionLocal()
        try:
            rows = db.query(ApiToken).filter(ApiToken.is_active == True).all()
            for r in rows:
                owner_key = normalize_known_username(auth_manager.users, getattr(r, "owner", None))
                if not owner_key:
                    logger.warning(
                        "Ignoring active API token '%s' for unknown auth user '%s'",
                        getattr(r, "id", ""),
                        getattr(r, "owner", None),
                    )
                    continue
                scopes = [s.strip() for s in (getattr(r, "scopes", "") or "chat").split(",") if s.strip()]
                new_map[r.token_prefix].append((r.id, r.token_hash, owner_key, scopes))
        finally:
            db.close()
        _token_cache.clear()
        _token_cache.update(new_map)
        app.state._token_cache_dirty = False
        _token_cache_loaded[0] = time.monotonic()

    # Headers that prove a request was forwarded by a proxy/tunnel (cloudflared,
    # nginx, Caddy, Tailscale Funnel, …). cloudflared connects to the app FROM
    # 127.0.0.1, so without this check every tunneled request would look like
    # loopback and could bypass auth.
    _PROXY_FWD_HEADERS = (
        "cf-connecting-ip", "cf-ray", "cf-visitor",
        "x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded",
    )

    def _is_trusted_loopback(request: Request) -> bool:
        """True ONLY for a DIRECT loopback connection with no proxy/tunnel
        forwarding headers. A bare ``client.host in ('127.0.0.1','::1')`` check is
        unsafe behind a Cloudflare tunnel / reverse proxy: those connect from
        loopback, so a remote visitor would otherwise inherit local trust and
        slip past LOCALHOST_BYPASS or spoof the internal-tool path. Odysseus's own
        in-process agent loopback calls carry none of these headers, so they still
        qualify."""
        host = request.client.host if request.client else None
        if host not in ("127.0.0.1", "::1"):
            return False
        for _h in _PROXY_FWD_HEADERS:
            if request.headers.get(_h):
                return False
        return True

    class AuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            path = request.url.path
            # A genuine CORS preflight (OPTIONS + Access-Control-Request-Method)
            # carries no credentials by design and must reach CORSMiddleware to be
            # answered. AuthMiddleware is the outermost middleware, so gating the
            # preflight on auth 401s it before CORS can respond -- which blocks
            # every cross-origin browser/WebView client before the real request
            # is sent. Let real preflights through (only OPTIONS w/ the ACRM
            # header; never a credentialed request).
            if is_cors_preflight(request.method, request.headers):
                return await call_next(request)
            if _is_auth_exempt(path):
                return await call_next(request)
            # In-process internal-tool token bypass. Used by the agent
            # tool layer when it HTTP-loopbacks to admin-gated routes
            # (no admin cookie available in that context). Restricted to
            # loopback clients + matching token to keep it locked down.
            try:
                from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN as _ITT
                _hdr = request.headers.get(INTERNAL_TOOL_HEADER)
                if _hdr and secrets.compare_digest(_hdr, _ITT) and _is_trusted_loopback(request):
                    # Impersonation: when the agent's loopback call sets
                    # X-Odysseus-Owner, attribute the request to that user only
                    # if they exist. Authorization checks remain separate; this
                    # is just owner attribution for notes/calendar/etc.
                    _impersonate = (request.headers.get("X-Odysseus-Owner") or "").strip()
                    _auth_mgr = getattr(request.app.state, "auth_manager", None) or auth_manager
                    if _impersonate and _impersonate in getattr(_auth_mgr, "users", {}):
                        request.state.current_user = _impersonate
                    else:
                        request.state.current_user = "internal-tool"
                    request.state.api_token = False
                    return await call_next(request)
            except Exception:
                pass
            # Allow DIRECT localhost requests (internal service calls from
            # heartbeats etc.). Tunnel/proxy-forwarded requests are excluded by
            # _is_trusted_loopback so LOCALHOST_BYPASS can't be abused over a
            # Cloudflare tunnel / reverse proxy. Keep LOCALHOST_BYPASS=false for
            # network-exposed deployments regardless.
            if LOCALHOST_BYPASS and _is_trusted_loopback(request):
                return await call_next(request)
            if not auth_manager.is_configured:
                # No users yet — redirect to login for first-time setup
                if is_openai_api_path(path):
                    return openai_auth_error(
                        "Odysseus has no users yet; finish setup in the browser, then send an API token.",
                        "setup_required")
                if not path.startswith("/api/"):
                    return RedirectResponse(url="/login", status_code=302)
                return JSONResponse(status_code=401, content={"error": "Setup required"})

            # --- Bearer token auth (API tokens for external integrations) ---
            auth_header = request.headers.get("authorization", "")
            if auth_header.startswith("Bearer ody_"):
                raw_token = auth_header[7:]
                # Sanity check: tokens are "ody_" + 43 chars of base64
                if len(raw_token) < 12 or len(raw_token) > 100:
                    if is_openai_api_path(path):
                        return openai_auth_error("Invalid API token.")
                    return auth_error_response(request, 401, "Invalid API token")
                prefix = raw_token[:8]
                try:
                    if time.monotonic() - _token_cache_loaded[0] > TOKEN_CACHE_MAX_AGE_S:
                        # Tokens revoked outside this process (scripts/odysseus-token) stop working within a minute.
                        app.state._token_cache_dirty = True
                    if app.state._token_cache_dirty:
                        async with _token_cache_lock:
                            if app.state._token_cache_dirty:
                                await _asyncio.to_thread(_refresh_token_cache)
                    candidates = list(_token_cache.get(prefix, ()))
                    if not candidates and time.monotonic() - _token_miss_refresh[0] > TOKEN_MISS_REFRESH_S:
                        # A token made outside this process (scripts/ody-token) is not in the cache yet. Re-read
                        # the table, at most once every TOKEN_MISS_REFRESH_S, so unknown tokens cannot force a DB
                        # read per request.
                        _token_miss_refresh[0] = time.monotonic()
                        async with _token_cache_lock:
                            await _asyncio.to_thread(_refresh_token_cache)
                        candidates = list(_token_cache.get(prefix, ()))
                    matched_id = None
                    matched_owner = None
                    matched_scopes = []
                    for tid, thash, owner, scopes in candidates:
                        if _bcrypt.checkpw(raw_token.encode(), thash.encode()):
                            matched_id = tid
                            matched_owner = owner
                            matched_scopes = scopes or []
                            break
                    if matched_id:
                        # Update last_used_at off the hot path. Doing it
                        # inline used to keep the request open across an
                        # extra commit; do it fire-and-forget instead.
                        async def _touch_last_used(tid: str):
                            def _do():
                                _db = SessionLocal()
                                try:
                                    _db.query(ApiToken).filter(ApiToken.id == tid).update(
                                        {"last_used_at": datetime.utcnow()}
                                    )
                                    _db.commit()
                                finally:
                                    _db.close()
                            try:
                                await _asyncio.to_thread(_do)
                            except Exception:
                                pass
                        _asyncio.create_task(_touch_last_used(matched_id))
                        # Keep bearer-token callers out of normal cookie/user
                        # routes. API-aware routes can read api_token_owner.
                        # A token scoped only "overlay" (the desktop music
                        # overlay) may use the overlay's own routes and
                        # nothing else: other routes attribute API tokens to
                        # their owner, so it could otherwise list their chats.
                        if set(matched_scopes) == {"overlay"} and not path.startswith("/api/overlay/"):
                            return JSONResponse(status_code=403,
                                                content={"error": "This token only works for the overlay"})
                        # Likewise a token scoped only "location" (the car's
                        # logging app reporting where the car is) may only
                        # post or forget its own position at /api/location.
                        if set(matched_scopes) == {"location"} and not (
                                path == "/api/location" or path.startswith("/api/location/")):
                            return JSONResponse(status_code=403,
                                                content={"error": "This token only works for /api/location"})
                        # And a token scoped only "ext" (the Ask Odysseus browser
                        # extension) reaches /api/ext/* and nothing else.
                        from core.middleware import ext_token_fenced
                        if ext_token_fenced(matched_scopes, path):
                            return JSONResponse(status_code=403,
                                                content={"error": "This token only works for /api/ext"})
                        # A token scoped only "research" (deep research for LLM
                        # agents) reaches /api/v1/research and nothing else.
                        from core.middleware import research_token_fenced
                        if research_token_fenced(matched_scopes, path):
                            return JSONResponse(status_code=403,
                                                content={"error": "This token only works for /api/v1/research"})
                        # A token scoped only "websearch" (plain web search for programs) reaches
                        # /api/v1/websearch and nothing else.
                        from core.middleware import websearch_token_fenced
                        if websearch_token_fenced(matched_scopes, path):
                            return JSONResponse(status_code=403,
                                                content={"error": "This token only works for /api/v1/websearch"})
                        # A token with only mod-served scopes ("sms:read": the
                        # phone mod's recent texts) reaches /mods/* and nothing else.
                        from core.middleware import mod_token_fenced
                        if mod_token_fenced(matched_scopes, path):
                            return JSONResponse(status_code=403,
                                                content={"error": "This token only works for the mods that serve its scopes"})
                        request.state.current_user = "api"
                        request.state.api_token = True
                        request.state.api_token_id = matched_id
                        request.state.api_token_owner = matched_owner
                        request.state.api_token_scopes = matched_scopes
                        return await call_next(request)
                except Exception:
                    logger.warning("API token auth error", exc_info=False)
                # Invalid bearer token — reject immediately
                if is_openai_api_path(path):
                    return openai_auth_error("Invalid API token.")
                return auth_error_response(request, 401, "Invalid API token")

            # --- Cookie-based session auth ---
            token = request.cookies.get(SESSION_COOKIE)
            if not auth_manager.validate_token(token):
                # /v1/ is for programs: a 401 they can read, not a login page.
                # (An empty "Authorization: Bearer " lands here too.)
                if is_openai_api_path(path):
                    return openai_auth_error(
                        "No API key provided. Send 'Authorization: Bearer <token>' with an Odysseus API token "
                        "that has the chat scope.", "missing_api_key")
                if path.startswith("/api/"):
                    return auth_error_response(request, 401, "Not authenticated")
                return RedirectResponse(url="/login", status_code=302)

            # When a browser page on each machine last talked to us, so the
            # desktop overlay can close itself once Odysseus is closed there.
            if path.startswith("/api/") and request.client:
                app.state.__dict__.setdefault("browser_seen", {})[request.client.host] = time.time()
            # Attach current username to request state for downstream routes
            request.state.current_user = auth_manager.get_username_for_token(token)
            request.state.api_token = False
            return await call_next(request)

    app.add_middleware(AuthMiddleware)
    logger.info("Auth middleware enabled (AUTH_ENABLED=true)")
else:
    logger.info("Auth middleware disabled (set AUTH_ENABLED=true to enable)")

# Outermost: requests from the public internet (Tailscale Funnel) reach the
# phone call webhooks and nothing else (core/middleware.py).
from core.middleware import FunnelGuardMiddleware
app.add_middleware(FunnelGuardMiddleware)

# ========= STATIC FILES =========
os.makedirs(STATIC_DIR, exist_ok=True)


class _RevalidatingStatic(StaticFiles):
    """Serve static assets normally, but force the browser to REVALIDATE
    source files (.js/.css/.html) on every load instead of serving a stale
    copy from disk cache. The app ships raw ES modules with no build step or
    versioned URLs, so browsers were caching modules across deploys — a code
    change wouldn't appear without a manual hard-refresh. `no-cache` keeps the
    cached bytes but requires a conditional request; unchanged files still
    return a cheap 304 (ETag/Last-Modified are preserved)."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if path.endswith((".js", ".css")):
            # A URL stamped with the file's current content hash (core/asset_versions.py)
            # can never change, so it is cached for good. Anything else revalidates.
            from core.asset_versions import cache_header_for
            qs = scope.get("query_string", b"").decode("latin-1")
            resp.headers["Cache-Control"] = cache_header_for(path, qs, "static")
        elif path.endswith(".html"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", _RevalidatingStatic(directory="static"), name="static")

# ========= GENERATED IMAGES =========
@app.get("/api/generated-image/{filename}")
async def serve_generated_image(filename: str, request: Request):
    """Serve generated images from the data directory."""
    img_path = resolve_generated_image_path(filename)
    # SECURITY: filename is the only key, so anyone who knows / guesses a
    # 12-hex content hash could pull another user's image bytes. Require
    # auth and verify ownership via the gallery row (when one exists).
    try:
        from src.auth_helpers import get_current_user
        from core.database import SessionLocal as _SL, GalleryImage as _GI
        _user = get_current_user(request)
        if _user:
            _db = _SL()
            try:
                _row = _db.query(_GI).filter(_GI.filename == filename).first()
                # Generated-but-not-yet-imported images have no row → allow.
                # Row exists with a different owner → 404 (don't confirm existence).
                if _row is not None and _row.owner and _row.owner != _user:
                    raise HTTPException(status_code=404, detail="Image not found")
            finally:
                _db.close()
    except HTTPException:
        raise
    except Exception:
        pass
    ext = filename.rsplit('.', 1)[-1].lower()
    mime = {
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "webp": "image/webp", "gif": "image/gif",
        "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm",
        "mkv": "video/x-matroska", "m4v": "video/mp4",
    }.get(ext, "application/octet-stream")
    # Generated-image filenames are content hashes → the bytes for a given
    # filename never change. Cache them hard so the gallery doesn't
    # re-download every full-size image each time it's opened. `immutable`
    # tells the browser it never needs to revalidate within the max-age.
    return FileResponse(
        str(img_path),
        media_type=mime,
        headers=GENERATED_IMAGE_HEADERS,
    )

# ========= YOUTUBE INIT =========
from services.youtube import init_youtube
init_youtube()

# ========= RAG (vector document RAG) =========
# VectorRAG (ChromaDB-backed personal-document semantic search). Initialized
# lazily via get_rag_manager() — returns None if ChromaDB isn't reachable
# (no server running on the configured host:port), in which case personal-doc
# routes return a clean 503 instead of busy-retrying every request.
#
# Note: this was previously hardcoded off because chromadb 1.4.1 / pydantic
# 2.12 were mutually incompatible at the time. With the current pins
# (chromadb 1.5.x + pydantic 2.13.x) the init works and Personal Docs
# (POST /api/personal/add_directory etc.) is functional again.
from src.rag_singleton import get_rag_manager
rag_manager = get_rag_manager()
rag_available = rag_manager is not None
if rag_available:
    logger.info("Vector document RAG initialized")
else:
    logger.info(
        "Vector document RAG not available at startup "
        "(ChromaDB may not be reachable yet — routes will retry lazily)"
    )

# ========= IMPORT CONFIG =========
from src.config import config

# ========= COMPONENT INITIALIZATION =========
from src.app_initializer import initialize_managers

components = initialize_managers(BASE_DIR, rag_manager)

session_manager   = components["session_manager"]
from src.assistant_log import set_session_manager as _set_asst_sm
_set_asst_sm(session_manager)
# Set the global session manager singleton (used by core.models.Session.add_message)
from core.models import set_session_manager_instance
set_session_manager_instance(session_manager)
app.state.session_manager = session_manager
memory_manager    = components["memory_manager"]
memory_vector     = components.get("memory_vector")
upload_handler    = components["upload_handler"]
personal_docs_mgr = components["personal_docs_manager"]
api_key_manager   = components["api_key_manager"]
preset_manager    = components["preset_manager"]
chat_processor    = components["chat_processor"]
research_handler  = components["research_handler"]
app.state.research_handler = research_handler
chat_handler      = components["chat_handler"]
model_discovery   = components["model_discovery"]
skills_manager    = components["skills_manager"]

# TTS
from services.tts import get_tts_service

tts_service = get_tts_service()
logger.info("TTS service initialized (provider managed via admin settings)")

# ========= EXCEPTION HANDLERS =========
@app.exception_handler(SessionNotFoundError)
async def session_not_found_handler(request: Request, exc: SessionNotFoundError):
    return JSONResponse(status_code=404, content={"error": "SESSION_NOT_FOUND", "message": str(exc)})

@app.exception_handler(InvalidFileUploadError)
async def invalid_file_upload_handler(request: Request, exc: InvalidFileUploadError):
    return JSONResponse(status_code=400, content={"error": "INVALID_FILE_UPLOAD", "message": str(exc)})

@app.exception_handler(LLMServiceError)
async def llm_service_error_handler(request: Request, exc: LLMServiceError):
    return JSONResponse(status_code=502, content={"error": "LLM_SERVICE_ERROR", "message": str(exc)})

@app.exception_handler(WebSearchError)
async def web_search_error_handler(request: Request, exc: WebSearchError):
    return JSONResponse(status_code=502, content={"error": "WEB_SEARCH_ERROR", "message": str(exc)})

# ========= WEBHOOK MANAGER =========
from src.webhook_manager import WebhookManager

webhook_manager = WebhookManager(api_key_manager=api_key_manager)

# ========= INCLUDE ROUTERS =========

# Auth
auth_router = setup_auth_routes(auth_manager)
app.include_router(auth_router)

# Uploads
from routes.upload_routes import setup_upload_routes
upload_router, upload_cleanup_func = setup_upload_routes(upload_handler)
app.include_router(upload_router)
upload_cleanup_task = None

# Emoji SVG proxy (same-origin, lazy-cached Twemoji) — lets the chat render
# emojis as flat SVG instead of system color glyphs.
from routes.emoji_routes import setup_emoji_routes
app.include_router(setup_emoji_routes())

# Sessions
from routes.session_routes import setup_session_routes
session_config = {"REQUEST_TIMEOUT": REQUEST_TIMEOUT, "OPENAI_API_KEY": OPENAI_API_KEY, "SESSIONS_FILE": SESSIONS_FILE}
app.include_router(setup_session_routes(session_manager, session_config, webhook_manager=webhook_manager))

# Admin Danger Zone wipes (Settings → System → Danger Zone)
from routes.admin_wipe_routes import setup_admin_wipe_routes
app.include_router(setup_admin_wipe_routes(session_manager))

# Memory
from routes.memory_routes import setup_memory_routes
memory_router = setup_memory_routes(memory_manager, session_manager, memory_vector=memory_vector)
app.include_router(memory_router)
from routes.skills_routes import setup_skills_routes
app.include_router(setup_skills_routes(skills_manager))

# Chat
from routes.chat_routes import setup_chat_routes
app.include_router(setup_chat_routes(
    session_manager, chat_handler, chat_processor,
    memory_manager, research_handler, upload_handler,
    memory_vector=memory_vector,
    webhook_manager=webhook_manager,
    skills_manager=skills_manager,
))

# Research (background deep-research tasks)
from routes.research_routes import setup_research_routes
app.include_router(setup_research_routes(research_handler, session_manager=session_manager))
# Deep research for programs and LLM agents: API tokens with the "research"
# scope, acting as their owner (routes/research_api_routes.py).
from routes.research_api_routes import setup_research_api_routes
app.include_router(setup_research_api_routes(research_handler))
# Plain web search (results only, no page fetching) and one-page fetch for programs: API tokens with the
# "websearch" scope (routes/websearch_api_routes.py). JD Admin's applicant research uses it.
from routes.websearch_api_routes import setup_websearch_api_routes
app.include_router(setup_websearch_api_routes())

# The service worker must be served from the root to get root scope. Mounted
# under /static it is confined to /static/, so it never controls the app at /
# — which silently breaks both offline caching and push subscription, with no
# error anywhere to explain it.
@app.get("/sw.js", include_in_schema=False)
async def _service_worker():
    from fastapi.responses import FileResponse
    from src.constants import STATIC_DIR
    import os as _os
    return FileResponse(
        _os.path.join(STATIC_DIR, "sw.js"),
        media_type="text/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


# Web Push subscriptions — notifications with no third-party app installed.
from routes.push_routes import setup_push_routes
app.include_router(setup_push_routes())
# Moving a voice call to another open Odysseus page (callHandoff.js).
from routes.call_routes import setup_call_routes
app.include_router(setup_call_routes())
from routes.device_routes import setup_device_routes
app.include_router(setup_device_routes())
from routes.enroll_routes import setup_enroll_routes
app.include_router(setup_enroll_routes())
# The guided setup checklist (Settings > Setup), computed from real state.
from routes.setup_routes import setup_setup_routes
app.include_router(setup_setup_routes())
# Sending a text through the phone's reply URL when no Phone & Messages mod
# is installed (routes/sms_routes.py). Texting the agent, phone calls, the SIP
# line and Google Meet are the Phone & Messages mod (Jaron-Wilson/odysseus-phone).
from routes.sms_routes import setup_sms_routes
app.include_router(setup_sms_routes())
# Google products behind one Google connection (routes/google_routes.py, docs/google.md)
from routes.google_routes import setup_google_routes
app.include_router(setup_google_routes())
from routes.special_chat_routes import setup_special_chat_routes
app.include_router(setup_special_chat_routes(session_manager))
from routes.mail_listener_routes import setup_mail_listener_routes
app.include_router(setup_mail_listener_routes())
from routes.cloud_browser_routes import setup_cloud_browser_routes
app.include_router(setup_cloud_browser_routes())

# claude_code plan approvals — the only path that can authorise an execute run.
from routes.claude_code_routes import setup_claude_code_routes
app.include_router(setup_claude_code_routes())
# Background hosting-service tracker (routes/hosting_routes.py)
from routes.hosting_routes import setup_hosting_routes
app.include_router(setup_hosting_routes())
# Read-only transcript viewer: parsed coder-run out.jsonl (routes/transcript_routes.py).
from routes.transcript_routes import setup_transcript_routes
app.include_router(setup_transcript_routes())
from routes.chat_media_routes import setup_chat_media_routes
app.include_router(setup_chat_media_routes())
from routes.pdf_view_routes import setup_pdf_view_routes
app.include_router(setup_pdf_view_routes())
from routes.overlay_routes import setup_overlay_routes
app.include_router(setup_overlay_routes())
from routes.chat_prefs_routes import setup_chat_prefs_routes
app.include_router(setup_chat_prefs_routes())
# Opt-in per-device location, for "how long from here to X" (src/user_location.py).
from routes.location_routes import setup_location_routes
app.include_router(setup_location_routes())
# The "Ask Odysseus" browser extension's side panel (an "ext" API token)
from routes.ext_routes import setup_ext_routes
app.include_router(setup_ext_routes(upload_handler))
# Approvals: Ask or Auto, the safety check model, the Auto mode log (src/auto_mode.py).
from routes.auto_mode_routes import setup_auto_mode_routes
app.include_router(setup_auto_mode_routes())
# Settings "Go to...": the Utility model picks a setting (routes/settings_locate_routes.py).
from routes.settings_locate_routes import setup_settings_locate_routes
app.include_router(setup_settings_locate_routes())


from routes.deploy_routes import setup_deploy_routes
app.include_router(setup_deploy_routes())
# DevOps is the DevOps mod now (github.com/Jaron-Wilson/odysseus-devops); its numbers stay here,
# for mods with stats.read: GET /api/mods/v1/stats?scope=devops (src/mods/routes.py, src/devops_stats.py).
# Usage and cost: the price table, per-user spend, budgets (routes/usage_routes.py).
from routes.usage_routes import setup_usage_routes
app.include_router(setup_usage_routes())
# What's new: the merged PRs, and chats about them (routes/whats_new_routes.py).
from routes.whats_new_routes import setup_whats_new_routes
app.include_router(setup_whats_new_routes(session_manager))
# The integrated IDE: /ide/ proxies code-server, /api/ide/* backs the Code panel.
from routes.ide_routes import setup_ide_routes
app.include_router(setup_ide_routes())
# /claude attach and Claude direct: a chat carries on a Claude Code session, admin only
# (routes/claude_sessions_routes.py). The Claude sessions page is the Programming mod now.
from routes.claude_sessions_routes import setup_claude_sessions_routes
app.include_router(setup_claude_sessions_routes())
# PC game streaming is the Games mod now (github.com/Jaron-Wilson/odysseus-games): its tab replaces
# the `games` page, and it finds the PC through GET /api/mods/v1/machines (machines.read).

# Mods: /mods/<id>/ (the proxy), /api/mods (manage), /api/mods/v1 (the mod API).
from src.mods.routes import setup_mods_routes
app.include_router(setup_mods_routes(auth_manager))
from src.mods.legacy_urls import setup_legacy_url_routes
app.include_router(setup_legacy_url_routes())


@app.get("/api/version")
async def api_version():
    """The code this server process started with (src/build_info.py)."""
    from src import build_info
    return build_info.INFO
from routes.screen_control_routes import setup_screen_control_routes
app.include_router(setup_screen_control_routes())

# History
from routes.history_routes import setup_history_routes
app.include_router(setup_history_routes(session_manager))
from routes.thread_routes import setup_thread_routes
app.include_router(setup_thread_routes(session_manager))

# Search
from routes.search_routes import setup_search_routes
app.include_router(setup_search_routes(config))

# Presets
from routes.preset_routes import setup_preset_routes
app.include_router(setup_preset_routes(preset_manager))

# Diagnostics
from routes.diagnostics_routes import setup_diagnostics_routes
app.include_router(setup_diagnostics_routes(rag_manager, rag_available, research_handler, memory_vector))

# Cleanup
from routes.cleanup_routes import setup_cleanup_routes
app.include_router(setup_cleanup_routes(session_manager))

# Personal docs
from routes.personal_routes import setup_personal_routes
app.include_router(setup_personal_routes(personal_docs_mgr, rag_manager, rag_available))

# Embedding model management
from routes.embedding_routes import setup_embedding_routes
app.include_router(setup_embedding_routes())

# Models
from routes.model_routes import setup_model_routes
app.include_router(setup_model_routes(model_discovery))

# GitHub Copilot device-flow login
from routes.copilot_routes import setup_copilot_routes
app.include_router(setup_copilot_routes())

# ChatGPT Subscription device-flow login
from routes.chatgpt_subscription_routes import setup_chatgpt_subscription_routes
app.include_router(setup_chatgpt_subscription_routes())

# Sign in with ChatGPT is the ChatGPT add-on now (Jaron-Wilson/odysseus-chatgpt):
# its models are an endpoint mod://chatgpt/v1 (src/mods/llm_endpoints.py).

# TTS
from routes.tts_routes import setup_tts_routes
app.include_router(setup_tts_routes(tts_service))

# STT
from services.stt import get_stt_service
stt_service = get_stt_service()
from routes.stt_routes import setup_stt_routes
app.include_router(setup_stt_routes(stt_service))
logger.info("STT service initialized (provider managed via settings)")

# Ask Odysseus side panel: voices, read aloud and local speech to text
from routes.ext_voice_routes import setup_ext_voice_routes
app.include_router(setup_ext_voice_routes(tts_service, stt_service))

# Documents (artifacts/canvas)
from routes.document_routes import setup_document_routes
document_router = setup_document_routes(session_manager, upload_handler)
app.include_router(document_router)

# Signatures (reusable image stamps)
from routes.signature_routes import setup_signature_routes
app.include_router(setup_signature_routes())

# Gallery (image library)
from routes.gallery_routes import setup_gallery_routes
app.include_router(setup_gallery_routes())

# Persisted image-editor drafts (server-backed projects)
from routes.editor_draft_routes import setup_editor_draft_routes
app.include_router(setup_editor_draft_routes())

# Scheduled tasks + event bus
from src.task_scheduler import TaskScheduler
task_scheduler = TaskScheduler(session_manager)
from src.event_bus import set_task_scheduler
set_task_scheduler(task_scheduler)
from routes.task_routes import setup_task_routes
app.include_router(setup_task_routes(task_scheduler))

from routes.assistant_routes import setup_assistant_routes
app.include_router(setup_assistant_routes(task_scheduler))

# Calendar (CalDAV)
from routes.calendar_routes import setup_calendar_routes
calendar_router = setup_calendar_routes()
app.include_router(calendar_router)

# Shell (user-facing command execution)
from routes.shell_routes import setup_shell_routes
app.include_router(setup_shell_routes())

# Cookbook (model download/serve/cache, cookbook state sync)
from routes.cookbook_routes import setup_cookbook_routes
app.include_router(setup_cookbook_routes())

# Hardware model fitting (cookbook "What Fits?" tab)
from routes.hwfit_routes import setup_hwfit_routes
app.include_router(setup_hwfit_routes())

# Model A/B Comparison
from routes.compare_routes import setup_compare_routes
app.include_router(setup_compare_routes(session_manager))

# User Preferences
from routes.prefs_routes import setup_prefs_routes
app.include_router(setup_prefs_routes())

# Backup (export/import user data)
from routes.backup_routes import setup_backup_routes
app.include_router(setup_backup_routes(memory_manager, preset_manager, skills_manager))

from routes.font_routes import setup_font_routes
app.include_router(setup_font_routes())


# MCP (Model Context Protocol)
from src.mcp_manager import McpManager
from src.agent_tools import set_mcp_manager
from routes.mcp_routes import setup_mcp_routes

mcp_manager = McpManager()
set_mcp_manager(mcp_manager)
app.include_router(setup_mcp_routes(mcp_manager))
# Mounted here, not with the other routers above: it needs mcp_manager, which
# is not constructed until this point.
from routes.media_routes import setup_media_routes
app.include_router(setup_media_routes(mcp_manager))
from routes.device_media_routes import setup_device_media_routes
app.include_router(setup_device_media_routes(mcp_manager))
from routes.chat_library_routes import setup_chat_library_routes
app.include_router(setup_chat_library_routes())
logger.info("MCP routes initialized")

# AI Interaction tools (debates, pipelines, self-managing AI, UI control)
from src.ai_interaction import set_session_manager as set_ai_session_manager, set_memory_manager as set_ai_memory_manager, set_rag_manager as set_ai_rag_manager
set_ai_session_manager(session_manager)
set_ai_memory_manager(memory_manager, memory_vector)
set_ai_rag_manager(rag_manager, personal_docs_mgr)
logger.info("AI interaction tools initialized (session, memory, RAG, UI control)")

# Webhooks
from routes.webhook_routes import setup_webhook_routes
app.include_router(setup_webhook_routes(webhook_manager, auth_manager, session_manager, api_key_manager))

# API Tokens
from routes.api_token_routes import setup_api_token_routes
app.include_router(setup_api_token_routes())

# OpenAI-compatible gateway (/v1/models, /v1/chat/completions, /v1/audio/speech) over the models added in Settings
from routes.openai_gateway_routes import setup_openai_gateway_routes
app.include_router(setup_openai_gateway_routes())

logger.info("Webhook & API token routes initialized")

# Notes (Google Keep-style notes/todos)
from routes.note_routes import setup_note_routes
app.include_router(setup_note_routes(task_scheduler))

# Plans: the user's own Markdown plans as .md files, no model involved (routes/plans_routes.py)
from routes.plans_routes import setup_plans_routes
app.include_router(setup_plans_routes())
# Native plans: plans a chat model writes as Plans documents, answered in the chat (routes/native_plans_routes.py)
from routes.native_plans_routes import setup_native_plans_routes
app.include_router(setup_native_plans_routes())
# Ask before Google writes: held calls answered in the chat (routes/action_approvals_routes.py)
from routes.action_approvals_routes import setup_action_approvals_routes
app.include_router(setup_action_approvals_routes())
# Voice calls with the user's opencode chats: the picker, the binding, the spoken updates (routes/opencode_chat_routes.py)
from routes.opencode_chat_routes import setup_opencode_chat_routes
app.include_router(setup_opencode_chat_routes())


# Email
from routes.email_routes import setup_email_routes
email_router = setup_email_routes()
app.include_router(email_router)

# Codex integration — HTTP surface for the Codex plugin/MCP bridge. Reuses
# api_token scopes (todos:read|write, email:read|draft|send) so external
# Codex sessions can only touch the data the user explicitly allowed. Mounted
# AFTER email so the codex_routes can borrow the email router for shared
# search/threading helpers.
from routes.codex_routes import setup_codex_routes, setup_claude_routes
app.include_router(setup_codex_routes(
    email_router=email_router,
    memory_router=memory_router,
    calendar_router=calendar_router,
    document_router=document_router,
))
app.include_router(setup_claude_routes())

from routes.vault_routes import setup_vault_routes
app.include_router(setup_vault_routes())

# Contacts (CardDAV)
from routes.contacts_routes import setup_contacts_routes
app.include_router(setup_contacts_routes())

from companion import setup_companion_routes
app.include_router(setup_companion_routes())

# ========= ROUTES (kept in app.py) =========

def _serve_html_with_nonce(request: Request, file_path: str, mod_styles: bool = False) -> HTMLResponse:
    """Read an HTML file and inject the CSP nonce into inline <script> tags.
    `mod_styles`: link the stylesheets of mods granted ui.style (src/mods/style.py;
    CSS only, skipped by ?safe=1)."""
    with open(file_path, "r", encoding="utf-8") as f:
        html = f.read()
    nonce = getattr(request.state, "csp_nonce", "")
    html = html.replace("{{CSP_NONCE}}", nonce)
    if file_path.endswith("index.html"):
        from core.asset_versions import stamp_html
        html = stamp_html(html, os.path.dirname(file_path), nonce)
    if mod_styles:
        from src.mods import style as mod_style
        html = mod_style.with_links(html, request)
    return HTMLResponse(html)

@app.get("/")
async def serve_index(request: Request):
    static_path = abs_join(BASE_DIR, "static/index.html")
    if os.path.exists(static_path):
        return _serve_html_with_nonce(request, static_path, mod_styles=True)
    root_path = abs_join(BASE_DIR, "index.html")
    if os.path.exists(root_path):
        return _serve_html_with_nonce(request, root_path)
    raise HTTPException(404, "index.html not found")

# A chat's thread beside it in the split view (static/js/chatThreadTabs.js):
# the app in an iframe, framed by this origin only (core/middleware.py).
@app.get("/thread-pane")
async def serve_thread_pane(request: Request):
    return await serve_index(request)

# A second, independently chosen chat beside the main one in the split view
# (static/js/workspace/shell.js): the app in an iframe, framed by this origin
# only (core/middleware.py), the same way a thread's pane is.
@app.get("/chat-pane")
async def serve_chat_pane(request: Request):
    return await serve_index(request)

# The fast chat page (static/fast.html, static/js/fast/): a light,
# Gemini-style chat with the mods beside it, on the same origin, session
# cookie and APIs as the full app. The auth middleware already sends a signed-
# out visitor to /login. Its local scripts are versioned like index.html's
# (cache-first via ?v=<hash>), and mod stylesheets are linked the same way.
@app.get("/fast")
async def serve_fast(request: Request):
    from core.asset_versions import stamp_html
    from src.mods import style as mod_style
    with open(abs_join(BASE_DIR, "static/fast.html"), "r", encoding="utf-8") as f:
        html = f.read()
    nonce = getattr(request.state, "csp_nonce", "")
    html = stamp_html(html.replace("{{CSP_NONCE}}", nonce), abs_join(BASE_DIR, "static"), nonce)
    return HTMLResponse(mod_style.with_links(html, request))

@app.get("/notes")
async def serve_notes(request: Request):
    return await serve_index(request)

@app.get("/calendar")
async def serve_calendar(request: Request):
    return await serve_index(request)

# Per-tool deep-link routes — all serve the same SPA, the JS auto-opens
# the matching modal based on window.location.pathname. Each route also
# gets a unique favicon + page title via inline script in index.html so
# bookmarks render with tool-specific icons.
@app.get("/cookbook")
async def serve_cookbook(request: Request):
    return await serve_index(request)

@app.get("/email")
async def serve_email(request: Request):
    return await serve_index(request)

@app.get("/memory")
async def serve_memory(request: Request):
    return await serve_index(request)

@app.get("/gallery")
async def serve_gallery(request: Request):
    return await serve_index(request)

@app.get("/tasks")
async def serve_tasks(request: Request):
    return await serve_index(request)

@app.get("/library")
async def serve_library(request: Request):
    return await serve_index(request)

@app.get("/backgrounds")
async def serve_backgrounds(request: Request):
    """Sandbox page for prototyping background effects. No auth required."""
    return _serve_html_with_nonce(request, abs_join(BASE_DIR, "static/backgrounds.html"))

@app.get("/login")
async def serve_login(request: Request):
    if not AUTH_ENABLED:
        return RedirectResponse(url="/", status_code=302)
    return _serve_html_with_nonce(request, abs_join(BASE_DIR, "static/login.html"))

@app.get("/api/version")
async def get_version():
    from core.constants import APP_VERSION
    return {"version": APP_VERSION}

@app.get("/api/health")
async def health_check() -> Dict[str, str]:
    return {"status": "healthy", "timestamp": datetime.utcnow().isoformat()}

@app.get("/api/ready")
async def readiness_check() -> JSONResponse:
    """Readiness / integrity self-check — DB, data dir, local-first storage.

    Unlike /api/health (liveness), this returns 503 unless every critical
    subsystem is whole, so an orchestrator can gate traffic on real readiness.
    """
    from src.readiness import check_readiness
    result = check_readiness()
    return JSONResponse(status_code=200 if result.get("ready") else 503, content=result)

@app.get("/api/runtime")
async def runtime_info() -> Dict[str, object]:
    in_docker = os.path.exists("/.dockerenv")
    if not in_docker:
        try:
            with open("/proc/1/cgroup", "r", encoding="utf-8", errors="ignore") as fh:
                cg = fh.read()
            in_docker = any(marker in cg for marker in ("docker", "containerd", "kubepods"))
        except Exception:
            in_docker = False
    ollama_url = (
        os.getenv("OLLAMA_BASE_URL")
        or os.getenv("OLLAMA_URL")
        or ("http://host.docker.internal:11434/v1" if in_docker else "http://127.0.0.1:11434/v1")
    )
    return {
        "in_docker": in_docker,
        "ollama_base_url": ollama_url,
    }

# ========= LIFECYCLE =========

@asynccontextmanager
async def _lifespan(app):
    """Modern lifespan context manager replacing deprecated @app.on_event."""
    # ── STARTUP ──
    install_log_redaction()  # uvicorn may have attached its handlers since import
    await _startup_event()
    yield
    # ── SHUTDOWN ──
    await _shutdown_event()

app.router.lifespan_context = _lifespan


async def _startup_event():
    global upload_cleanup_task
    logger.info("Application starting up...")
    webhook_manager.set_loop(asyncio.get_running_loop())
    # Wipe any leftover incognito sessions from previous process — they're
    # ephemeral by design and must not survive a restart.
    try:
        from core.database import SessionLocal as _SL, Session as _DbSess, ChatMessage as _DbMsg
        _db = _SL()
        try:
            _ghosts = _db.query(_DbSess).filter(_DbSess.name.in_(("Nobody", "Incognito"))).all()
            for _g in _ghosts:
                _db.query(_DbMsg).filter(_DbMsg.session_id == _g.id).delete()
                _db.delete(_g)
            if _ghosts:
                _db.commit()
                logger.info(f"Purged {len(_ghosts)} leftover incognito session(s)")
        finally:
            _db.close()
    except Exception as e:
        logger.debug(f"Incognito purge skipped: {e}")
    # Strong refs to fire-and-forget startup tasks. Without this, Python may
    # GC tasks created with `asyncio.create_task(...)` before they finish.
    _startup_tasks: list[asyncio.Task] = getattr(app.state, "_startup_tasks", [])
    app.state._startup_tasks = _startup_tasks
    if upload_cleanup_func:
        upload_cleanup_task = asyncio.create_task(upload_cleanup_func())
    # Always-on monitor that auto-continues the agent when a background bash
    # job (#!bg) finishes — re-invokes the turn with the job output.
    try:
        from src.bg_monitor import start_bg_monitor
        _startup_tasks.append(start_bg_monitor())
    except Exception as _e:
        logger.warning("Failed to start background-job monitor: %s", _e)
    # A /claude direct reply the previous process left running is marked
    # interrupted, keeping its text, so no page waits on it (src/claude_direct.py).
    try:
        from src import claude_direct as _claude_direct
        await asyncio.to_thread(_claude_direct.mark_interrupted_on_startup)
    except Exception as _e:
        logger.warning("Could not check for Claude Code direct replies left running: %s", _e)
    # Chats a restart cut off mid-reply carry on by themselves (src/restart_resume.py).
    try:
        from src import restart_resume
        _startup_tasks.append(asyncio.create_task(restart_resume.resume_later()))
    except Exception as _e:
        logger.warning("Failed to schedule carrying on cut-off chats: %s", _e)
    # Inbound mail from the Cloudflare mail Worker (src/mail_listener.py).
    if os.environ.get("ODYSSEUS_INPROCESS_POLLERS", "1").strip().lower() not in ("0", "false", "no", "off", ""):
        try:
            from src import mail_listener
            _startup_tasks.append(asyncio.create_task(mail_listener.run_forever()))
        except Exception as _e:
            logger.warning("Failed to start the mail listener: %s", _e)
        # Periodic CalDAV/Google pull for every owner (src/caldav_background_sync.py).
        # Interval via CALDAV_SYNC_INTERVAL_S (default 300s); dedups against a
        # manual "Sync now" click or another pass via caldav_sync._sync_in_progress.
        try:
            from src.caldav_background_sync import run_forever as _caldav_sync_loop
            _startup_tasks.append(asyncio.create_task(_caldav_sync_loop()))
        except Exception as _e:
            logger.warning("Failed to start the periodic CalDAV sync: %s", _e)
    # Claude Code runs that outlived the previous server process: follow them
    # to the end and post their results (src/claude_code_jobs.py).
    try:
        from src.agent_tools.claude_code_tool import reattach_runs
        _n = reattach_runs()
        if _n:
            logger.info("Reattached %d Claude Code run(s) from before the restart", _n)
        from src.agent_tools.claude_code_tool import reattach_forever
        _startup_tasks.append(asyncio.create_task(reattach_forever()))
    except Exception as _e:
        logger.warning("Could not reattach Claude Code runs: %s", _e)
    # MCP servers can be slow or blocked by local tooling. Connect them after
    # the web server is accepting traffic instead of delaying the whole UI.
    async def _startup_mcp_connections():
        try:
            from src.builtin_mcp import register_builtin_servers
            await register_builtin_servers(mcp_manager)
        except BaseException as e:
            logger.warning(f"Built-in MCP registration failed (non-critical): {type(e).__name__}: {e}")
        try:
            # connect_all_enabled() already connects every server concurrently
            # with its own per-server timeout, so one slow/dead server can no
            # longer eat the whole budget (and block the others) under a
            # single outer deadline here.
            await mcp_manager.connect_all_enabled()
        except BaseException as e:
            logger.warning(f"MCP startup failed (non-critical): {type(e).__name__}: {e}")

    _startup_tasks.append(asyncio.create_task(_startup_mcp_connections()))
    # Startup connects each machine's MCP server once; this keeps them
    # connected while the machine is on, and starts them if they stopped.
    try:
        from src.mcp_health import run_forever as _mcp_health_loop
        _startup_tasks.append(asyncio.create_task(_mcp_health_loop()))
    except Exception as _e:
        logger.warning("Failed to start MCP health loop: %s", _e)

    # Pre-warm the RAG tool index off the request path. Loading the local
    # embedding model + opening ChromaDB + indexing the built-in tools is a
    # one-time ~1-3s cost that otherwise lands on the user's FIRST message
    # (showing up as a big `tool_selection` time). Doing it here makes the
    # first turn as fast as subsequent ones (warm embed ≈ a few ms).
    async def _warmup_tool_index():
        try:
            from src.tool_index import get_tool_index
            idx = await asyncio.to_thread(get_tool_index)
            if idx:
                await asyncio.to_thread(idx.get_tools_for_query, "warmup", 8)
                logger.info("[startup] Tool index pre-warmed")
        except Exception as e:
            logger.warning(f"Tool index warmup failed (non-critical): {type(e).__name__}: {e}")

    _startup_tasks.append(asyncio.create_task(_warmup_tool_index()))
    # Warmup: ping all known LLM endpoints to prime connections
    async def _warmup_endpoints():
        try:
            import httpx
            # model_discovery has no get_endpoints(); that call raised
            # AttributeError every run and silently disabled warmup/keepalive.
            # Resolve the /models probe URLs via the real discovery API, off the
            # event loop since discovery does a blocking port scan.
            urls = (
                await asyncio.to_thread(model_discovery.warmup_ping_urls)
                if model_discovery else []
            )
            for url in urls:
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        await client.get(url)
                    logger.info(f"Warmup ping OK: {url}")
                except Exception as e:
                    logger.debug(f"Warmup ping failed for endpoint: {e}")
        except Exception as e:
            logger.debug(f"Warmup ping skipped: {e}")

    _startup_tasks.append(asyncio.create_task(_warmup_endpoints()))

    # Keep-alive: ping endpoints every 60 seconds to prevent cold starts
    async def _keepalive_loop():
        while True:
            try:
                await asyncio.sleep(60)
                await _warmup_endpoints()
            except Exception as e:
                logger.warning(f"Keepalive loop error: {e}")
                await asyncio.sleep(300)  # Back off on error

    _startup_tasks.append(asyncio.create_task(_keepalive_loop()))

    async def _ensure_default_tasks():
        # Create/reconcile default automation tasks + personal assistant for every user.
        owners = set()
        try:
            import json as _json
            auth_path = AUTH_FILE
            with open(auth_path, encoding="utf-8") as f:
                users = _json.load(f).get("users", {})
            owners.update(users.keys())
        except Exception as e:
            logger.debug(f"Default task auth-owner scan: {e}")

        # Also reconcile owners already present in scheduled_tasks. This cleans
        # up stale/demo/deleted-user built-ins that are no longer in auth.json;
        # otherwise their old scheduled rows can keep firing forever.
        try:
            from core.database import SessionLocal, ScheduledTask
            from src.task_scheduler import HOUSEKEEPING_DEFAULTS
            builtin_names = []
            for defs in HOUSEKEEPING_DEFAULTS.values():
                builtin_names.append(defs["name"])
                builtin_names.extend(defs.get("legacy_names") or [])
            db_seed = SessionLocal()
            try:
                rows = db_seed.query(ScheduledTask.owner).filter(
                    (ScheduledTask.action.in_(list(HOUSEKEEPING_DEFAULTS.keys())))
                    | (ScheduledTask.name.in_(builtin_names))
                ).distinct().all()
                owners.update(row[0] for row in rows if row[0])
            finally:
                db_seed.close()
        except Exception as e:
            logger.debug(f"Default task existing-owner scan: {e}")

        try:
            for uname in sorted(owners):
                try:
                    await task_scheduler.ensure_defaults(uname)
                except Exception as e:
                    logger.debug(f"ensure_defaults({uname}): {e}")
        except Exception as e:
            logger.debug(f"Default tasks: {e}")

    # Reconcile built-in tasks before the runner starts. Otherwise legacy
    # scheduled built-ins can fire once before being converted to event tasks.
    await _ensure_default_tasks()

    # Disk-backed skills are not covered by the DB legacy-owner sweep. Repair
    # ownerless or deleted/test-owner SKILL.md files so strict owner filtering
    # does not make an existing library look empty after auth/account changes.
    try:
        import json as _json
        auth_path = AUTH_FILE
        with open(auth_path, encoding="utf-8") as f:
            users = _json.load(f).get("users", {})
        primary_owner = None
        for uname, udata in users.items():
            if udata.get("is_admin") is True:
                primary_owner = uname
                break
        if not primary_owner and users:
            primary_owner = next(iter(users))
        if primary_owner:
            changed = skills_manager.backfill_owner(primary_owner, set(users.keys()))
            if changed:
                logger.info("Assigned %s legacy skill file(s) to %s", changed, primary_owner)
    except Exception as e:
        logger.debug(f"Skill owner backfill skipped: {e}")

    # Start scheduled task runner — skip when running under a cron-driven
    # deployment where an external worker drives task firing. Mirrors
    # `ODYSSEUS_INPROCESS_POLLERS` from the email pollers.
    _tasks_inprocess = os.environ.get("ODYSSEUS_INPROCESS_TASKS", "1").strip().lower()
    if _tasks_inprocess not in ("0", "false", "no", "off", ""):
        await task_scheduler.start()
    else:
        logger.info(
            "In-process task scheduler disabled (ODYSSEUS_INPROCESS_TASKS=0); "
            "drive task firing externally (e.g. cron)."
        )
    # Periodic null-owner sweep — re-runs the legacy-owner assignment hourly
    # so any data created while auth was disabled / localhost-bypassed gets
    # claimed by the admin instead of staying world-visible (M19).
    async def _null_owner_sweep_loop():
        while True:
            try:
                await asyncio.sleep(3600)
                from core.database import _migrate_assign_legacy_owner
                await asyncio.to_thread(_migrate_assign_legacy_owner)
            except Exception as e:
                logger.debug(f"Null-owner sweep skipped: {e}")
                await asyncio.sleep(3600)

    _startup_tasks.append(asyncio.create_task(_null_owner_sweep_loop()))

    # Nightly skill audit — at ~02:00 local, test + judge a batch of the
    # least-recently-checked skills, auto-fixing/escalating weak ones (never
    # deletes). Rotates through the library so each night covers different
    # skills. Gated by the `skill_audit_nightly` setting (default on); hour via
    # `skill_audit_hour` (default 2), batch size via `skill_audit_batch` (8).
    async def _skill_audit_nightly_loop():
        from datetime import timedelta
        while True:
            try:
                from src.settings import get_setting
                hour = int(get_setting("skill_audit_hour", 2) or 2)
            except Exception:
                hour = 2
            now = datetime.now()
            nxt = now.replace(hour=hour % 24, minute=0, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            await asyncio.sleep(max(60, (nxt - now).total_seconds()))
            try:
                from src.settings import get_setting
                if not get_setting("skill_audit_nightly", True):
                    continue
                batch = int(get_setting("skill_audit_batch", 8) or 8)
                from routes.skills_routes import run_scheduled_skill_audit
                await run_scheduled_skill_audit(skills_manager, owner=None, max_skills=batch)
            except Exception as e:
                logger.warning(f"Nightly skill audit failed: {e}")

    _startup_tasks.append(asyncio.create_task(_skill_audit_nightly_loop()))

    # Cookbook serve lifecycle — kills scheduler-launched serves whose
    # window-end has passed. Paired with the cookbook_serve builtin
    # action; both are no-ops unless a scheduled task actually launches
    # something with end_after_min set. Removing this line + the
    # cookbook_serve entry in BUILTIN_ACTIONS + src/cookbook_serve_lifecycle.py
    # removes the feature.
    from src.cookbook_serve_lifecycle import cookbook_serve_lifecycle_loop
    _startup_tasks.append(asyncio.create_task(cookbook_serve_lifecycle_loop()))
    # What's new: refresh the merged-PR list from git and GitHub now and then.
    try:
        from src import whats_new
        _startup_tasks.append(asyncio.create_task(whats_new.refresh_forever()))
    except Exception as _e:
        logger.warning("Could not start the What's new refresh: %s", _e)
    # Mods (src/mods): start the ones set to start at boot, and the monitor.
    try:
        from src.mods import runtime as _mods_runtime
        _startup_tasks.append(asyncio.create_task(_mods_runtime.startup()))
        # Agent runs a mod had going when the last process ended: mark them interrupted and tell their mods.
        from src.mods import runs as _mods_runs
        _mods_runs.recover()
        # Which mods have an update: a check soon after start, then every 6 hours.
        from src.mods import updates as _mods_updates
        _startup_tasks.append(asyncio.create_task(_mods_updates.run_forever()))
    except Exception as _e:
        logger.warning("Could not start mods: %s", _e)

    logger.info("Application startup complete")

async def _shutdown_event():
    logger.info("Application shutting down...")
    # Replies still being written (a restart that did not come from Deploy,
    # which does this itself): note them to carry on after the restart, then
    # stop them so each is saved as far as it got.
    try:
        from src import agent_runs, restart_resume
        if agent_runs.active_sessions():
            restart_resume.remember_active()
            await agent_runs.stop_all(timeout=8)
    except Exception as e:
        logger.warning(f"Could not save running replies: {e}")
    if upload_cleanup_task:
        upload_cleanup_task.cancel()
        try:
            await upload_cleanup_task
        except asyncio.CancelledError:
            pass
    # Stop task scheduler (no-op if it never started under the gate)
    try:
        await task_scheduler.stop()
    except Exception:
        pass
    # Close webhook manager
    try:
        await webhook_manager.close()
    except Exception as e:
        logger.warning(f"Webhook manager shutdown error: {e}")
    # Stop running mods (src/mods).
    try:
        from src.mods import runtime as _mods_runtime
        await asyncio.wait_for(_mods_runtime.shutdown(), 20)
    except Exception as e:
        logger.warning(f"Mods shutdown error: {e}")
    # Disconnect all MCP servers
    try:
        await mcp_manager.disconnect_all()
    except Exception as e:
        logger.warning(f"MCP shutdown error: {e}")
    logger.info("Application shutdown complete")
