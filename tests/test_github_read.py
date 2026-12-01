"""GitHub reads for the owner (src/github_read.py): the side panel's page
context and the github_read agent tool, against a fake api.github.com."""
import asyncio
import base64
import io
import json
from urllib.parse import urlparse, parse_qs, unquote

import pytest

from src import github_read as GR

TOKEN = "gho_" + "s" * 36


def _pdf(text: str) -> bytes:
    """A one-page PDF with `text`, made with pypdf."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    w = PdfWriter()
    page = w.add_blank_page(width=612, height=792)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): w._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = w._add_object(stream)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


PDF = _pdf("CSCN345 Car Hub Group Guide")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20


class FakeGitHub:
    """api.github.com for one private repo, ann/secret (default branch
    master, also a branch feature/x), plus a PR and an issue."""

    def __init__(self):
        self.calls = []
        self.files = {
            ("master", "README.md"): b"# Secret\nhello",
            ("master", "docs/guide.pdf"): PDF,
            ("master", "docs/pic.png"): PNG,
            ("master", "src/main.py"): b"print('hi')\n",
            ("feature/x", "src/main.py"): b"print('feature')\n",
            ("master", "big.txt"): b"x" * 70000,
        }

    def _dir(self, ref, path):
        prefix = path + "/" if path else ""
        names = {}
        for (r, p), data in self.files.items():
            if r != ref or not p.startswith(prefix):
                continue
            rest = p[len(prefix):]
            head = rest.split("/", 1)[0]
            names[head] = ("dir", 0) if "/" in rest else ("file", len(data))
        return [{"name": n, "path": prefix + n, "type": t, "size": s} for n, (t, s) in names.items()]

    def __call__(self, url, headers, max_bytes):
        self.calls.append((url, dict(headers)))
        u = urlparse(url)
        assert u.scheme == "https" and u.netloc == "api.github.com"
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = unquote(u.path)
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return 404, {}, b'{"message":"Not Found"}'
        raw = headers.get("Accept") == "application/vnd.github.raw+json"

        def js(v):
            return 200, {"content-type": "application/json"}, json.dumps(v).encode()
        if path == "/repos/ann/secret":
            return js({"full_name": "ann/secret", "private": True, "default_branch": "master",
                       "description": "A private one"})
        if path == "/repos/ann/secret/readme":
            return 200, {}, self.files[("master", "README.md")]
        if path.startswith("/repos/ann/secret/contents"):
            p = path[len("/repos/ann/secret/contents"):].strip("/")
            ref = q.get("ref", "master")
            if (ref, p) in self.files:
                data = self.files[(ref, p)]
                if raw:
                    return 200, {}, data
                if len(data) > 60000:     # GitHub leaves big files out of the JSON
                    return js({"type": "file", "size": len(data), "content": "", "encoding": "none"})
                return js({"type": "file", "size": len(data), "encoding": "base64",
                           "content": base64.b64encode(data).decode()})
            listing = self._dir(ref, p)
            if listing and ref in ("master", "feature/x"):
                return js(listing)
            return 404, {}, b'{"message":"Not Found"}'
        if path == "/repos/ann/secret/git/trees/master":
            return js({"tree": [{"path": p, "type": "blob", "size": len(d)}
                                for (r, p), d in self.files.items() if r == "master"], "truncated": False})
        if path == "/repos/ann/secret/pulls/7":
            return js({"title": "Add main", "state": "open", "body": "Adds main.py", "user": {"login": "ann"},
                       "head": {"ref": "feature/x"}, "base": {"ref": "master"}, "additions": 1,
                       "deletions": 1, "changed_files": 1, "html_url": "https://github.com/ann/secret/pull/7"})
        if path == "/repos/ann/secret/pulls/7/files":
            return js([{"filename": "src/main.py", "status": "modified", "additions": 1, "deletions": 1,
                        "patch": "@@ -1 +1 @@\n-print('hi')\n+print('feature')"}])
        if path == "/repos/ann/secret/issues/3":
            return js({"title": "Bug", "state": "open", "body": "It breaks", "user": {"login": "bob"},
                       "comments": 1, "html_url": "https://github.com/ann/secret/issues/3"})
        if path == "/repos/ann/secret/issues/3/comments":
            return js([{"user": {"login": "ann"}, "body": "Looking"}])
        if path == "/repos/ann/moved":
            return 301, {"location": "https://evil.example/repos/ann/secret"}, b""
        return 404, {}, b'{"message":"Not Found"}'


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(GR, "_transport", fake)
    monkeypatch.setattr(GR, "token", lambda: (TOKEN, "gh"))
    return fake


# ── URLs ─────────────────────────────────────────────────────────────────

def test_parse_url_kinds():
    P = GR.parse_url
    assert P("https://github.com/ann/secret/blob/master/docs/guide.pdf")["kind"] == "blob"
    assert P("https://github.com/ann/secret/tree/master/docs")["kind"] == "tree"
    assert P("https://github.com/ann/secret/raw/master/a.txt")["kind"] == "raw"
    assert P("https://raw.githubusercontent.com/ann/secret/master/a.txt")["kind"] == "raw"
    assert P("https://github.com/ann/secret/pull/7/files")["number"] == 7
    assert P("https://github.com/ann/secret/issues/3")["kind"] == "issue"
    assert P("https://github.com/ann/secret")["kind"] == "repo"
    for no in ("https://example.com/ann/secret", "https://github.com/ann", "https://github.com/ann/secret/settings",
               "file:///etc/passwd", "https://github.com/../x/blob/m/a", "https://gist.github.com/ann/1"):
        assert P(no) is None, no


# ── reads ────────────────────────────────────────────────────────────────

def test_a_private_pdf_comes_back_as_text(gh):
    res = GR.read_url("https://github.com/ann/secret/blob/master/docs/guide.pdf")
    assert res["ok"] and res["kind"] == "pdf" and "CSCN345 Car Hub Group Guide" in res["text"]
    assert res["repo"] == "ann/secret" and res["path"] == "docs/guide.pdf" and res["ref"] == "master"
    # The token went only to api.github.com, in the header.
    assert all(h.get("Authorization") == f"Bearer {TOKEN}" for _u, h in gh.calls)
    assert TOKEN not in json.dumps({k: v for k, v in res.items() if k != "image"})


def test_text_files_branch_refs_with_slashes_and_big_files(gh):
    assert GR.read_url("https://github.com/ann/secret/blob/master/src/main.py")["text"] == "print('hi')\n"
    res = GR.read_url("https://github.com/ann/secret/blob/feature/x/src/main.py")
    assert res["ref"] == "feature/x" and res["text"] == "print('feature')\n"
    raw = GR.read_url("https://raw.githubusercontent.com/ann/secret/master/src/main.py")
    assert raw["text"] == "print('hi')\n"
    big = GR.read_url("https://github.com/ann/secret/blob/master/big.txt")
    assert big["trimmed"] and big["total"] == 70000 and len(big["text"]) == GR.MAX_CHARS
    assert "Pass offset 60000 to read on" in GR.describe(big)


def test_trees_images_prs_issues_and_repos(gh):
    tree = GR.read_url("https://github.com/ann/secret/tree/master/docs")
    assert tree["kind"] == "tree" and "docs/guide.pdf" in tree["text"] and "docs/pic.png" in tree["text"]
    img = GR.read_url("https://github.com/ann/secret/blob/master/docs/pic.png")
    assert img["kind"] == "image" and img["image"]["bytes"] == PNG and img["image"]["mime"] == "image/png"
    pr = GR.read_url("https://github.com/ann/secret/pull/7")
    assert pr["kind"] == "pull" and "PR #7: Add main" in pr["text"] and "Adds main.py" in pr["text"]
    assert "- modified src/main.py (+1 -1)" in pr["text"] and "+print('feature')" in pr["text"]
    iss = GR.read_url("https://github.com/ann/secret/issues/3")
    assert "It breaks" in iss["text"] and "Comment by ann" in iss["text"]
    repo = GR.read_url("https://github.com/ann/secret")
    assert "private" in repo["text"] and "README:\n# Secret" in repo["text"] and "docs/" in repo["text"]
    files = GR.list_files("ann", "secret", "src")
    assert files["text"].splitlines() == ["src/main.py  (12 bytes)"]


def test_not_visible_and_redirects_off_github(gh, monkeypatch):
    res = GR.safe_read_url("https://github.com/someone/else/blob/main/a.txt")
    assert res["ok"] is False and "cannot see it" in res["error"]
    res = GR.safe_read_url("https://github.com/ann/moved")
    assert res["ok"] is False and "redirected" in res["error"]
    assert not any("evil" in u for u, _h in gh.calls)
    assert GR.safe_read_url("https://example.com/x") is None


def test_the_token_comes_from_the_catalog_then_gh(monkeypatch):
    from src.mods import catalog
    monkeypatch.setattr(catalog, "token", lambda: ("ghp_" + "c" * 36, "settings"))
    assert GR.token() == ("ghp_" + "c" * 36, "settings")
    monkeypatch.setattr(catalog, "token", lambda: ("", ""))
    monkeypatch.setattr(GR, "_gh_cli_token", lambda: TOKEN)
    assert GR.token() == (TOKEN, "gh")
    # Only api.github.com over https gets it.
    assert GR._headers("https://api.github.com/x", "a")["Authorization"] == f"Bearer {TOKEN}"
    assert "Authorization" not in GR._headers("https://raw.githubusercontent.com/x", "a")
    assert "Authorization" not in GR._headers("http://api.github.com/x", "a")


# ── the agent tool ───────────────────────────────────────────────────────

def test_the_tool_reads_and_wraps_as_untrusted(gh, monkeypatch):
    from src.agent_tools.github_tool import GitHubReadTool
    from src import private_chats
    monkeypatch.setattr(private_chats, "is_private", lambda sid, name=None: sid == "priv")
    t = GitHubReadTool()
    out = asyncio.run(t.execute(json.dumps({"url": "https://github.com/ann/secret/blob/master/docs/guide.pdf"}),
                                {"owner": "ann", "session_id": "s1"}))
    assert out["exit_code"] == 0 and "CSCN345" in out["output"]
    assert out["output"].startswith("<<<UNTRUSTED_SOURCE_DATA>>>") and out["output"].endswith("<<<END_UNTRUSTED_SOURCE_DATA>>>")
    out = asyncio.run(t.execute(json.dumps({"repo": "ann/secret", "action": "list"}), {"session_id": "s1"}))
    assert "docs/guide.pdf" in out["output"]
    out = asyncio.run(t.execute(json.dumps({"repo": "ann/secret", "pr": 7}), {"session_id": "s1"}))
    assert "Add main" in out["output"]
    out = asyncio.run(t.execute("ann/secret src/main.py feature/x", {"session_id": "s1"}))
    assert "print('feature')" in out["output"]
    out = asyncio.run(t.execute(json.dumps({"repo": "ann/nope", "path": "a"}), {"session_id": "s1"}))
    assert out["exit_code"] == 1 and "cannot see it" in out["error"]
    before = len(gh.calls)
    out = asyncio.run(t.execute(json.dumps({"repo": "ann/secret"}), {"session_id": "priv"}))
    assert out["exit_code"] == 1 and "private chat" in out["error"]
    assert len(gh.calls) == before                            # the private chat made no call


def test_the_tool_is_admin_only_read_only_and_off_in_incognito():
    from src import tool_execution, tool_security
    assert "github_read" in tool_execution._ADMIN_TOOLS
    assert "github_read" in tool_security.NON_ADMIN_BLOCKED_TOOLS
    assert "github_read" not in tool_security.plan_mode_disabled_tools()
    from src.agent_tools import TOOL_HANDLERS, TOOL_TAGS
    assert "github_read" in TOOL_HANDLERS and "github_read" in TOOL_TAGS
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    assert any(s["function"]["name"] == "github_read" for s in FUNCTION_TOOL_SCHEMAS)
    import inspect
    from routes import chat_routes
    assert '"github_read",        # the owner\'s private GitHub repos' in inspect.getsource(chat_routes)


def test_a_non_admin_is_refused_by_the_executor(monkeypatch):
    from src import tool_execution
    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: False)
    called = []
    from src.agent_tools import TOOL_HANDLERS
    monkeypatch.setitem(TOOL_HANDLERS, "github_read", lambda *a: called.append(a))
    from src.agent_tools import ToolBlock
    desc, result = asyncio.run(tool_execution._execute_tool_block(
        ToolBlock("github_read", '{"repo": "ann/secret"}'), session_id="s1", owner="discord-user"))
    assert "BLOCKED" in desc and "admin" in result["error"] and not called
