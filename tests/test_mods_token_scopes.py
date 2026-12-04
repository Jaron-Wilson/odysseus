"""API tokens reaching a mod (src/mods/access.py token_scopes, src/mods/proxy.py):
a token with a scope the mod's manifest lists in `token_scopes` reaches the
mod as its owner, with signed X-Odysseus-Scopes; any other token does not."""
import hashlib
import hmac

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware

from core.middleware import mod_token_fenced
from routes.api_token_routes import ALLOWED_SCOPES, _normalize_scopes
from src.mods import access, routes, signing
from src.mods import manifest as mf
from tests.mods_helpers import UvicornThread, add_mod, mark_running, mods_dir  # noqa: F401
from tests.test_mods_proxy import CookieAuth, FakeAuth, Upstream

# Fake bearer tokens: (owner, scopes).
TOKENS = {
    "ody_sms_alice": ("alice", ["sms:read"]),
    "ody_sms_bob": ("bob", ["sms:read"]),
    "ody_chat_alice": ("alice", ["chat"]),
}


class TokenAuth(BaseHTTPMiddleware):
    """What AuthMiddleware sets for a valid API token."""

    async def dispatch(self, request: Request, call_next):
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer ") and auth[7:] in TOKENS:
            owner, scopes = TOKENS[auth[7:]]
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = owner
            request.state.api_token_scopes = scopes
        return await call_next(request)


def make_app():
    app = FastAPI()
    app.state.auth_manager = FakeAuth()
    app.include_router(routes.setup_mods_routes(FakeAuth()))
    app.add_middleware(CookieAuth)
    app.add_middleware(TokenAuth)
    return app


@pytest.fixture
def stack(mods_dir):
    up = Upstream()
    access.set_auth_manager(FakeAuth())
    entry, token = add_mod({"token_scopes": ["sms:read"]})
    add_mod(mod_id="plain-mod")
    mark_running("test-mod", up.port)
    mark_running("plain-mod", up.port)
    with UvicornThread(make_app()) as srv:
        yield srv, up, token
    up.srv.shutdown()
    access.set_auth_manager(None)


def _bearer(t):
    return {"Authorization": f"Bearer {t}"}


def test_sms_read_is_a_token_scope():
    assert "sms:read" in ALLOWED_SCOPES
    assert set(access.MOD_TOKEN_SCOPES) <= ALLOWED_SCOPES
    assert _normalize_scopes("sms:read") == ["sms:read"]


def test_manifest_token_scopes_are_checked():
    base = {"id": "x-mod", "name": "X", "version": "1.0.0",
            "runtime": {"type": "process", "command": ["python", "-m", "x"]}}
    assert mf.validate({**base, "token_scopes": ["sms:read"]})["token_scopes"] == ["sms:read"]
    assert mf.validate(base)["token_scopes"] == []
    for bad in (["chat"], "sms:read", [1]):
        with pytest.raises(mf.ManifestError):
            mf.validate({**base, "token_scopes": bad})


def test_a_token_with_the_scope_reaches_the_mod_as_its_owner(stack):
    srv, up, key = stack
    r = httpx.get(srv.url + "/mods/test-mod/echo?limit=5", headers={**_bearer("ody_sms_alice"),
                                                                    "Accept": "text/html", "Sec-Fetch-Dest": "document"})
    assert r.status_code == 200          # no frame-URL redirect for a program
    seen = {k.lower(): v for k, v in r.json()["headers"].items()}
    assert r.json()["path"] == "/echo?limit=5"
    assert seen["x-odysseus-user"] == "alice"
    assert "authorization" not in seen
    assert seen["x-odysseus-scopes"] == "sms:read"
    msg = f"v1-scopes\ntest-mod\nalice\n{seen['x-odysseus-ts']}\nsms:read".encode()
    assert seen["x-odysseus-scopes-sig"] == hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()


def test_session_requests_never_carry_scopes_and_clients_cannot_forge_them(stack):
    srv, up, _ = stack
    tok = signing.frame_token("test-mod", "alice")
    r = httpx.get(srv.url + f"/mods/test-mod/~{tok}/echo",
                  headers={"X-Odysseus-Scopes": "sms:read", "X-Odysseus-Scopes-Sig": "forged"})
    seen = {k.lower(): v for k, v in r.json()["headers"].items()}
    assert "x-odysseus-scopes" not in seen and "x-odysseus-scopes-sig" not in seen


def test_other_tokens_and_other_mods_are_refused(stack):
    srv, up, _ = stack
    # A token without the scope: no user, as before.
    assert httpx.get(srv.url + "/mods/test-mod/echo", headers=_bearer("ody_chat_alice")).status_code == 401
    # A mod that does not serve the scope.
    assert httpx.get(srv.url + "/mods/plain-mod/echo", headers=_bearer("ody_sms_alice")).status_code == 401
    # The mod is for admins; bob's token is his.
    assert httpx.get(srv.url + "/mods/test-mod/echo", headers=_bearer("ody_sms_bob")).status_code == 403


def test_a_read_scope_only_reads(stack):
    srv, up, _ = stack
    r = httpx.post(srv.url + "/mods/test-mod/anything", content=b"x", headers=_bearer("ody_sms_alice"))
    assert r.status_code == 405
    assert not any(p == "/anything" for p, _ in up.seen)


def test_a_mod_scoped_token_is_fenced_to_mods():
    assert mod_token_fenced(["sms:read"], "/api/chats")
    assert mod_token_fenced(["sms:read"], "/v1/chat/completions")
    assert not mod_token_fenced(["sms:read"], "/mods/phone/api/sms/recent")
    assert not mod_token_fenced(["sms:read", "chat"], "/api/chats")
    assert not mod_token_fenced(["chat"], "/api/chats")
    assert not mod_token_fenced([], "/api/chats")
