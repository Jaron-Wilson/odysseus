# src/middleware.py
# Shared middleware, decorators, and request helpers

import os
import re
import secrets

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response


# Per-process token that lets the in-app tool layer hit admin-gated
# routes via HTTP loopback (the agent's tool calls don't carry the
# admin user's session cookie). Set once at import; tools read the
# same value from this module. Never persisted or exposed externally.
INTERNAL_TOOL_TOKEN = os.environ.get("ODYSSEUS_INTERNAL_TOKEN") or secrets.token_hex(32)
INTERNAL_TOOL_HEADER = "X-Odysseus-Internal-Token"


def is_cors_preflight(method: str, headers) -> bool:
    """True for a genuine CORS preflight: an OPTIONS request carrying the
    Access-Control-Request-Method header. Such requests are credential-less by
    design and must reach CORSMiddleware to be answered -- gating them on auth
    401s the preflight and breaks every cross-origin browser/WebView client.
    Pure so it can be unit-tested without standing up the app."""
    return method == "OPTIONS" and "access-control-request-method" in headers


def is_openai_api_path(path: str) -> bool:
    """True for the OpenAI-compatible gateway (/v1/models, /v1/chat/completions
    ...). Its callers are programs (opencode, the OpenAI SDKs, curl), not
    browsers, so a request they cannot authenticate gets a 401 with an
    OpenAI-style JSON error, never a redirect to the login page."""
    return path == "/v1" or path.startswith("/v1/")


def openai_auth_error(message: str, code: str = "invalid_api_key") -> JSONResponse:
    """The 401 an OpenAI client expects: {"error": {message, type, code}}.
    2026-11-01: an unauthenticated /v1/models answered 302 -> /login, opencode
    followed it, got no completion and retried 4,878 empty steps in 27 minutes.
    A plain 401 makes such a client stop and show the problem."""
    return JSONResponse(
        status_code=401,
        content={"error": {"message": message, "type": "authentication_error", "code": code}},
        headers={"WWW-Authenticate": "Bearer"},
    )


def is_mod_frame_cors(scope) -> bool:
    """True for a request from a sandboxed mod page to its own frame-token
    URL: path /mods/<id>/~<token>/... and `Origin: null` (a sandboxed frame
    has an opaque origin). Those requests carry no cookie; the token in the
    URL is the credential, and src/mods/proxy.py answers their CORS itself
    (Origin null only, and only under a valid token). Every other request,
    including any other path with Origin null, stays with CORSMiddleware."""
    if scope.get("type") != "http":
        return False
    parts = (scope.get("path") or "").split("/", 3)
    # ["", "mods", "<id>", "~<token>/..."]
    if len(parts) < 4 or parts[0] or parts[1] != "mods" or not parts[2] or not parts[3].startswith("~"):
        return False
    origins = [v for k, v in scope.get("headers") or [] if k == b"origin"]
    return origins == [b"null"]


# The "Ask Odysseus" browser extension (routes/ext_routes.py): its side panel
# calls /api/ext/* from a chrome-extension:// origin with a Bearer token (no
# cookie), so those paths, and only those, answer that origin's CORS.
EXT_PATH_PREFIX = "/api/ext/"
EXT_ORIGIN_REGEX = r"chrome-extension://[a-z0-9]{16,64}"
EXT_CORS_OPTIONS = dict(
    allow_origin_regex=EXT_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Accept", "Authorization", "Content-Type", "X-TZ-Offset", "X-TZ-Name"],
    max_age=600,
)


def is_ext_cors(scope) -> bool:
    """True for a request from a browser extension page to /api/ext/*."""
    if scope.get("type") != "http" or not (scope.get("path") or "").startswith(EXT_PATH_PREFIX):
        return False
    origins = [v for k, v in scope.get("headers") or [] if k == b"origin"]
    return len(origins) == 1 and origins[0].startswith(b"chrome-extension://")


def ext_token_fenced(scopes, path: str) -> bool:
    """True when an API token scoped only "ext" (the browser extension) asks
    for anything outside /api/ext/*: it is refused, as the overlay and
    location tokens are kept to their own routes."""
    return set(scopes or []) == {"ext"} and not (path or "").startswith(EXT_PATH_PREFIX)


RESEARCH_API_PREFIX = "/api/v1/research"


def research_token_fenced(scopes, path: str) -> bool:
    """True when an API token scoped only "research" (deep research for LLM
    agents, routes/research_api_routes.py) asks for anything outside
    /api/v1/research: other routes attribute a token to its owner, so a
    research token must not reach them."""
    path = path or ""
    inside = path == RESEARCH_API_PREFIX or path.startswith(RESEARCH_API_PREFIX + "/")
    return set(scopes or []) == {"research"} and not inside


WEBSEARCH_API_PREFIX = "/api/v1/websearch"


def websearch_token_fenced(scopes, path: str) -> bool:
    """True when an API token scoped only "websearch" (plain web search for programs,
    routes/websearch_api_routes.py) asks for anything outside /api/v1/websearch."""
    path = path or ""
    inside = path == WEBSEARCH_API_PREFIX or path.startswith(WEBSEARCH_API_PREFIX + "/")
    return set(scopes or []) == {"websearch"} and not inside


def mod_token_fenced(scopes, path: str) -> bool:
    """True when an API token has only mod-served scopes (src/mods/access.py
    MOD_TOKEN_SCOPES, such as "sms:read") and asks for anything outside
    /mods/*: other routes attribute a token to its owner, so it must not
    reach them. The mod proxy then lets it into the mods that serve it."""
    from src.mods.access import MOD_TOKEN_SCOPES
    s = set(scopes or [])
    return bool(s) and s <= set(MOD_TOKEN_SCOPES) and not (path or "").startswith("/mods/")


def auth_error_response(request, status: int, message: str) -> JSONResponse:
    """The auth middleware's JSON error, {"error": message}. On /api/ext/* it
    also carries FastAPI's usual "detail" (the extension shows it) and, for an
    extension origin, the CORS header: the auth middleware answers before the
    CORS middleware sees the request, so the panel could not read it otherwise."""
    path = request.url.path or ""
    body, headers = {"error": message}, {}
    if path.startswith(EXT_PATH_PREFIX):
        body["detail"] = message
        origin = request.headers.get("origin") or ""
        if re.fullmatch(EXT_ORIGIN_REGEX, origin):
            headers = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
    return JSONResponse(status_code=status, content=body, headers=headers)


class ModAwareCORSMiddleware:
    """CORSMiddleware, except that mod frame requests (is_mod_frame_cors) go
    straight to the app. Starlette's CORSMiddleware answers every preflight
    itself and rejects `Origin: null` with a 400, so a sandboxed mod page could
    never send a JSON POST or a custom header to its own routes. The browser
    extension's requests to /api/ext/* (is_ext_cors) get their own CORS
    answer: any chrome-extension:// origin, no credentials."""

    def __init__(self, app, **cors_options):
        from starlette.middleware.cors import CORSMiddleware
        self.app = app
        self.cors = CORSMiddleware(app, **cors_options)
        self.ext_cors = CORSMiddleware(app, **EXT_CORS_OPTIONS)

    async def __call__(self, scope, receive, send):
        if is_mod_frame_cors(scope):
            await self.app(scope, receive, send)
            return
        if is_ext_cors(scope):
            await self.ext_cors(scope, receive, send)
            return
        await self.cors(scope, receive, send)


def require_admin(request: Request):
    """Raise 403 if the current user isn't an admin.
    Allows access when auth is explicitly disabled, or when the request carries
    the in-process internal-tool token used by loopback agent tools.
    """
    # In-process bypass for tool-layer loopback calls. Two paths:
    # (a) header-direct (caller set X-Odysseus-Internal-Token), or
    # (b) the auth middleware already validated the token and stamped
    #     request.state.current_user = "internal-tool".
    try:
        hdr = request.headers.get(INTERNAL_TOOL_HEADER)
        if hdr and secrets.compare_digest(hdr, INTERNAL_TOOL_TOKEN):
            return
        if getattr(request.state, "current_user", None) == "internal-tool":
            return
    except Exception:
        pass

    auth_mgr = getattr(request.app.state, "auth_manager", None)
    if os.getenv("AUTH_ENABLED", "true").lower() == "false":
        return
    if not auth_mgr or not auth_mgr.is_configured:
        raise HTTPException(403, "Admin only")
    user = getattr(request.state, "current_user", None)
    if not user or not auth_mgr.is_admin(user):
        raise HTTPException(403, "Admin only")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add standard security headers to all responses."""

    async def dispatch(self, request: Request, call_next) -> Response:
        # Generate a per-request nonce for inline scripts
        nonce = secrets.token_hex(16)
        request.state.csp_nonce = nonce

        response = await call_next(request)
        path = request.url.path

        # Tool render endpoints are served inside iframes — allow framing by self
        is_tool_render = path.startswith("/api/tools/") and path.endswith("/render")
        # PDF previews are embedded by the in-app document library. Keep the
        # exception route-scoped so normal app pages remain unframeable.
        # Any PDF this server returns may be shown in its own full-screen
        # viewer (static/js/pdfViewer.js), framed by this origin only.
        is_document_pdf_preview = (
            (path.startswith("/api/document/") and path.endswith("/render-pdf"))
            or response.headers.get("content-type", "").startswith("application/pdf"))
        # The PDF viewer asks for ?inline=1: show the file in place rather than
        # download it (routes set attachment so a plain link still downloads).
        if (request.query_params.get("inline") == "1"
                and response.headers.get("content-type", "").startswith("application/pdf")
                and "content-disposition" in response.headers):
            response.headers["content-disposition"] = response.headers["content-disposition"].replace(
                "attachment", "inline", 1)
        # Visual report pages are self-contained HTML — need inline scripts + external images
        is_report = path.startswith("/api/research/report/")
        # The code editor (routes/ide_routes.py) is code-server's own pages,
        # proxied: it brings its own CSP (a meta tag in its workbench), and the
        # Code panel frames it, so it can't get the app's strict one.
        is_ide = path == "/ide" or path.startswith("/ide/")
        # A chat's thread side by side with it (static/js/chatThreadTabs.js),
        # or a second, independently chosen chat in the workspace split view
        # (static/js/workspace/shell.js), is the app page in an iframe of the
        # app page: framed by this origin only, and only at the path that
        # serves it.
        is_pane_page = path in ("/thread-pane", "/chat-pane")
        # Mod pages (src/mods/proxy.py) carry their own CSP: a sandbox that
        # gives them an opaque origin, framed by this origin only.
        is_mod = path.startswith("/mods/")

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=(self)"

        is_https = (
            request.url.scheme == "https"
            or request.headers.get("X-Forwarded-Proto") == "https"
        )
        if is_https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        if is_report:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "font-src 'self'; "
                "img-src 'self' data: blob: https:; "
                "connect-src 'self'; "
                "frame-ancestors 'none'"
            )
        elif is_ide:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            if "content-security-policy" not in response.headers:
                response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        elif is_mod:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            if "content-security-policy" not in response.headers:
                response.headers["Content-Security-Policy"] = "sandbox allow-scripts allow-forms; frame-ancestors 'self'"
        elif is_tool_render:
            # Tool iframe content: skip all framing headers — the iframe's
            # sandbox="allow-scripts" attribute provides isolation.
            # Don't overwrite the route's own restrictive CSP either.
            pass
        elif is_document_pdf_preview:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; "
                "frame-ancestors 'self'"
            )
        else:
            response.headers["X-Frame-Options"] = "SAMEORIGIN" if is_pane_page else "DENY"
            # NOTE: `style-src 'unsafe-inline'` is intentionally retained.
            # `static/index.html` and `static/login.html` ship inline <style>
            # blocks, and several JS modules build runtime `style=""` attrs.
            # Migrating to nonce-only requires templating the HTML files +
            # auditing every JS-set style attribute. Since inline styles
            # don't execute script, the residual risk is visual-only.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "font-src 'self' https://cdn.jsdelivr.net; "
                # YouTube thumbnails, and media played in the chat: files in
                # Odysseus' media folder or on https (markdown.js enhanceMedia).
                "img-src 'self' data: blob: https://i.ytimg.com; "
                "media-src 'self' blob: https:; "
                "connect-src 'self'; "
                # YouTube's privacy-enhanced player, loaded on click. (The ADS-B
                # receiver's map is framed inside its mod's page, whose own CSP is
                # the mod sandbox; Games is a mod too.)
                "frame-src 'self' https://www.youtube-nocookie.com; "
                + ("frame-ancestors 'self'" if is_pane_page else "frame-ancestors 'none'")
            )
        return response


# Paths a request from the public internet may reach when it arrives through
# Tailscale Funnel: only a mod's public paths (/mods/<id>/public/..., like the
# Phone & Messages mod's Twilio webhooks), which src/mods/proxy.py serves only
# for a mod granted public.http.
FUNNEL_ALLOWED = re.compile(r"^/mods/[a-z][a-z0-9-]{1,31}/public/")


class FunnelGuardMiddleware:
    """Keep everything but mods' public paths off the public internet.

    Tailscale Funnel marks each request it forwards with
    "Tailscale-Funnel-Request: ?1" (tailscale ipn/ipnlocal/serve.go). The
    Phone & Messages mod's setup funnels only /mods/phone/public/twilio on
    its own port, so this should never fire; it is here so that a wider Funnel (all of port
    443, say) still exposes nothing else. Plain ASGI, so it covers WebSocket
    upgrades too, which BaseHTTPMiddleware does not see."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            funneled = any(k == b"tailscale-funnel-request" for k, _ in scope.get("headers") or ())
            path = scope.get("path") or ""
            if funneled and not FUNNEL_ALLOWED.match(path):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = b'{"detail":"Not Found"}'
                await send({"type": "http.response.start", "status": 404,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
