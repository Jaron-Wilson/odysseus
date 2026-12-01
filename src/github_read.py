"""Read-only GitHub reads for the instance owner: files, folders, PRs and
issues in the repositories the server's GitHub login can see, private ones
included.

Two callers:

- the Ask Odysseus side panel (routes/ext_routes.py): when the page is a
  github.com blob, tree, raw, pull request or issue URL, the content is read
  here and given to the model as untrusted page context, the way a Google
  Doc is read by doc_id;
- the agent's github_read tool (src/agent_tools/github_tool.py).

Both are for an admin (the owner) only; callers check that. Every request is
a GET to https://api.github.com: nothing here writes.

The token: the mod catalog's GitHub token (Settings > Mods > Discovery
settings, or GITHUB_TOKEN / GH_TOKEN in the environment) when one is set,
else the server's GitHub CLI login (`gh auth token`). It is sent only in the
Authorization header to api.github.com over https, never followed to another
host, never logged, and never part of a result, so it reaches neither the
browser nor the model.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse

logger = logging.getLogger(__name__)

API = "https://api.github.com"
API_HOST = "api.github.com"
USER_AGENT = "Odysseus-github-read"
TIMEOUT_S = 20
MAX_CHARS = 60000                    # text given to the model, at most
MAX_FILE_BYTES = 25 * 1024 * 1024    # a file is read whole up to this
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TREE_ENTRIES = 1000
MAX_PR_FILES = 300
MAX_COMMENTS = 50
TOKEN_TTL_S = 300
IMAGE_MIMES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}

_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})$")
_GH_HOSTS = {"github.com", "www.github.com"}
_RAW_HOSTS = {"raw.githubusercontent.com"}


class GitHubError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


# ── the token ────────────────────────────────────────────────────────────

_tok_lock = threading.Lock()
_gh_cache: Dict[str, Any] = {"token": "", "at": 0.0}


def _gh_cli_token() -> str:
    """`gh auth token` for github.com, cached for TOKEN_TTL_S."""
    with _tok_lock:
        if _gh_cache["token"] and time.time() - _gh_cache["at"] < TOKEN_TTL_S:
            return _gh_cache["token"]
        gh = shutil.which("gh")
        tok = ""
        if gh:
            try:
                r = subprocess.run([gh, "auth", "token", "--hostname", "github.com"],
                                   capture_output=True, text=True, timeout=10)
                if r.returncode == 0:
                    tok = (r.stdout or "").strip()
            except Exception as e:
                logger.info("[github_read] gh auth token failed: %s", type(e).__name__)
        _gh_cache.update(token=tok, at=time.time())
        return tok


def token() -> Tuple[str, str]:
    """(token, where it came from). Never return this to a caller that
    shows it: only _headers uses the token itself."""
    try:
        from src.mods import catalog
        t, src = catalog.token()
        if t:
            return t, src
    except Exception:
        pass
    t = _gh_cli_token()
    return (t, "gh") if t else ("", "")


def token_source() -> str:
    """Where the token comes from ("settings", "environment", "gh" or ""), for status lines."""
    return token()[1]


def _scrub(text: str) -> str:
    tok = token()[0]
    return text.replace(tok, "***") if tok and tok in text else text


# ── HTTP ─────────────────────────────────────────────────────────────────

def _transport(url: str, headers: Dict[str, str], max_bytes: int) -> Tuple[int, Dict[str, str], bytes]:
    """One GET, redirects not followed. Tests replace this."""
    import httpx
    with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False) as c:
        with c.stream("GET", url, headers=headers) as r:
            chunks, total = [], 0
            for chunk in r.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise GitHubError(f"the file is larger than {max_bytes // (1024 * 1024)} MB", 413)
                chunks.append(chunk)
            return r.status_code, {k.lower(): v for k, v in r.headers.items()}, b"".join(chunks)


def _headers(url: str, accept: str) -> Dict[str, str]:
    h = {"User-Agent": USER_AGENT, "Accept": accept}
    p = urlparse(url)
    if p.scheme == "https" and p.netloc.lower() == API_HOST:
        h["X-GitHub-Api-Version"] = "2022-11-28"
        tok = token()[0]
        if tok:
            h["Authorization"] = f"Bearer {tok}"
    return h


def _get(path: str, accept: str = "application/vnd.github+json",
         max_bytes: int = MAX_JSON_BYTES) -> Tuple[int, Dict[str, str], bytes]:
    """GET api.github.com`path`. A redirect is followed only within
    api.github.com (a renamed repository), so the token never leaves it."""
    url = API + path
    for _ in range(4):
        p = urlparse(url)
        if p.scheme != "https" or p.netloc.lower() != API_HOST:
            raise GitHubError("GitHub redirected somewhere else; not followed", 502)
        try:
            status, headers, body = _transport(url, _headers(url, accept), max_bytes)
        except GitHubError:
            raise
        except Exception as e:
            raise GitHubError(f"could not reach GitHub ({type(e).__name__})", 502)
        if status in (301, 302, 307, 308) and headers.get("location"):
            url = urljoin(url, headers["location"])
            continue
        return status, headers, body
    raise GitHubError("too many redirects", 502)


def _fail(status: int, what: str) -> GitHubError:
    if status in (401,):
        return GitHubError("GitHub refused the server's token (401). Run `gh auth login` on the server "
                           "or set a token in Settings > Mods > Discovery settings.", 401)
    if status in (403, 429):
        return GitHubError(f"GitHub refused {what} ({status}: rate limit or no permission)", 403)
    if status == 404:
        return GitHubError(f"{what} was not found, or the server's GitHub login cannot see it", 404)
    return GitHubError(f"GitHub answered {status} for {what}", 502)


def _json(path: str, what: str) -> Any:
    status, _h, body = _get(path)
    if status != 200:
        raise _fail(status, what)
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError:
        raise GitHubError("GitHub sent something that is not JSON", 502)


def _q(s: str) -> str:
    return quote(s, safe="")


def _qpath(path: str) -> str:
    return "/".join(quote(p, safe="") for p in path.split("/") if p)


# ── URLs ─────────────────────────────────────────────────────────────────

def _valid(owner: str, repo: str) -> bool:
    return bool(_NAME_RE.match(owner or "")) and bool(_NAME_RE.match(repo or "")) and repo not in (".", "..")


def parse_url(url: str) -> Optional[Dict[str, Any]]:
    """What a GitHub URL points at, or None when it is not one this reads:
    {"owner", "repo", "kind": blob|tree|raw|pull|issue|repo, "rest": [segments
    after blob/tree/raw: ref and path, split later], "number"}."""
    try:
        p = urlparse(str(url or "").strip())
    except ValueError:
        return None
    if p.scheme not in ("https", "http"):
        return None
    host = (p.hostname or "").lower()
    segs = [unquote(s) for s in p.path.split("/") if s]
    if host in _RAW_HOSTS:
        if len(segs) < 4 or not _valid(segs[0], segs[1]):
            return None
        return {"owner": segs[0], "repo": segs[1], "kind": "raw", "rest": segs[2:], "number": None}
    if host not in _GH_HOSTS or len(segs) < 2 or not _valid(segs[0], segs[1]):
        return None
    owner, repo = segs[0], segs[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if len(segs) == 2:
        return {"owner": owner, "repo": repo, "kind": "repo", "rest": [], "number": None}
    kind = segs[2]
    if kind in ("blob", "tree", "raw") and len(segs) >= 4:
        return {"owner": owner, "repo": repo, "kind": "tree" if kind == "tree" else ("raw" if kind == "raw" else "blob"),
                "rest": segs[3:], "number": None}
    if kind in ("pull", "pulls", "issues") and len(segs) >= 4 and segs[3].isdigit():
        return {"owner": owner, "repo": repo, "kind": "issue" if kind == "issues" else "pull",
                "rest": [], "number": int(segs[3])}
    return None


def is_github_url(url: str) -> bool:
    return parse_url(url) is not None


# ── content ──────────────────────────────────────────────────────────────

def _trim(text: str, offset: int = 0, limit: int = MAX_CHARS) -> Tuple[str, bool, int]:
    total = len(text)
    offset = max(0, min(offset, total))
    out = text[offset:offset + limit]
    return out, offset + len(out) < total or offset > 0, total


def _ext(path: str) -> str:
    base = path.rsplit("/", 1)[-1].lower()
    return base.rsplit(".", 1)[-1] if "." in base else ""


def pdf_text(data: bytes) -> str:
    """A PDF's text: pdftotext when installed, else pypdf. Stops reading
    pages once well past MAX_CHARS."""
    exe = shutil.which("pdftotext")
    if exe:
        try:
            with tempfile.TemporaryDirectory() as d:
                src = os.path.join(d, "in.pdf")
                with open(src, "wb") as f:
                    f.write(data)
                r = subprocess.run([exe, "-layout", "-enc", "UTF-8", src, "-"],
                                   capture_output=True, timeout=60)
                if r.returncode == 0:
                    return r.stdout.decode("utf-8", "replace")
        except Exception as e:
            logger.info("[github_read] pdftotext failed: %s", type(e).__name__)
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    parts: List[str] = []
    size = 0
    n = len(reader.pages)
    for i, page in enumerate(reader.pages):
        try:
            t = (page.extract_text() or "").strip()
        except Exception:
            t = ""
        parts.append(f"[Page {i + 1} of {n}]\n{t}")
        size += len(t)
        if size > MAX_CHARS * 2:
            parts.append(f"[Stopped reading after page {i + 1} of {n}.]")
            break
    return "\n\n".join(parts)


def _looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def _file_bytes(owner: str, repo: str, path: str, ref: str, meta: Dict[str, Any]) -> bytes:
    if meta.get("encoding") == "base64" and meta.get("content"):
        try:
            return base64.b64decode(meta["content"])
        except Exception:
            pass
    status, _h, body = _get(f"/repos/{_q(owner)}/{_q(repo)}/contents/{_qpath(path)}?ref={_q(ref)}",
                            accept="application/vnd.github.raw+json", max_bytes=MAX_FILE_BYTES)
    if status != 200:
        raise _fail(status, path)
    return body


def _tree_lines(entries: List[Dict[str, Any]]) -> List[str]:
    rows = sorted(entries, key=lambda e: (e.get("type") != "dir", str(e.get("name") or e.get("path")).lower()))
    out = []
    for e in rows[:MAX_TREE_ENTRIES]:
        name = str(e.get("path") or e.get("name") or "")
        if e.get("type") in ("dir", "tree"):
            out.append(f"{name}/")
        else:
            out.append(f"{name}  ({e.get('size', '?')} bytes)")
    if len(rows) > MAX_TREE_ENTRIES:
        out.append(f"[{len(rows) - MAX_TREE_ENTRIES} more entries not shown.]")
    return out


def _result(kind: str, owner: str, repo: str, title: str, text: str, *, ref: str = "", path: str = "",
            url: str = "", offset: int = 0, limit: int = MAX_CHARS, image: Optional[Dict] = None) -> Dict[str, Any]:
    body, trimmed, total = _trim(text, offset, limit)
    return {"ok": True, "kind": kind, "repo": f"{owner}/{repo}", "ref": ref, "path": path, "title": title,
            "text": body, "trimmed": trimmed, "total": total, "offset": max(0, min(offset, total)),
            "url": url, "image": image}


def _resolve_ref_path(owner: str, repo: str, rest: List[str]) -> Tuple[str, str, Any]:
    """Split [ref..., path...] (a branch may hold slashes): the first split
    GitHub has content for wins. Returns (ref, path, contents JSON)."""
    last: Optional[GitHubError] = None
    for i in range(1, min(len(rest), 5) + 1):
        ref, path = "/".join(rest[:i]), "/".join(rest[i:])
        status, _h, body = _get(f"/repos/{_q(owner)}/{_q(repo)}/contents/{_qpath(path)}?ref={_q(ref)}")
        if status == 200:
            try:
                return ref, path, json.loads(body.decode("utf-8"))
            except ValueError:
                raise GitHubError("GitHub sent something that is not JSON", 502)
        if status != 404:
            raise _fail(status, f"{owner}/{repo}")
        last = _fail(404, f"{owner}/{repo}/{'/'.join(rest)}")
    raise last or _fail(404, f"{owner}/{repo}")


def _content_result(owner: str, repo: str, ref: str, path: str, data: Any,
                    offset: int = 0, limit: int = MAX_CHARS) -> Dict[str, Any]:
    where = f"{owner}/{repo}/{path}" if path else f"{owner}/{repo}"
    html = f"https://github.com/{owner}/{repo}/{'tree' if isinstance(data, list) else 'blob'}/{ref}/{path}".rstrip("/")
    if isinstance(data, list):
        lines = _tree_lines(data)
        text = "\n".join(lines) or "(empty folder)"
        return _result("tree", owner, repo, f"{where}/ @ {ref}", text, ref=ref, path=path, url=html,
                       offset=offset, limit=limit)
    if not isinstance(data, dict):
        raise GitHubError("GitHub sent an unexpected answer", 502)
    typ = data.get("type")
    if typ == "symlink":
        return _result("text", owner, repo, f"{where} @ {ref}", f"(a symlink to {data.get('target')})",
                       ref=ref, path=path, url=html)
    if typ == "submodule":
        return _result("text", owner, repo, f"{where} @ {ref}",
                       f"(a submodule: {data.get('submodule_git_url')} at {data.get('sha')})", ref=ref, path=path, url=html)
    size = int(data.get("size") or 0)
    if size > MAX_FILE_BYTES:
        return _result("text", owner, repo, f"{where} @ {ref}",
                       f"(file of {size} bytes, larger than {MAX_FILE_BYTES // (1024 * 1024)} MB: not read)",
                       ref=ref, path=path, url=html)
    ext = _ext(path)
    raw = _file_bytes(owner, repo, path, ref, data)
    if ext == "pdf" or raw[:5] == b"%PDF-":
        try:
            text = pdf_text(raw)
        except Exception as e:
            text = f"(a PDF of {len(raw)} bytes; its text could not be extracted: {type(e).__name__})"
        if not text.strip():
            text = f"(a PDF of {len(raw)} bytes with no extractable text; it may be scanned images)"
        return _result("pdf", owner, repo, f"{where} @ {ref}", text, ref=ref, path=path, url=html,
                       offset=offset, limit=limit)
    if ext in IMAGE_MIMES:
        image = ({"bytes": raw, "mime": IMAGE_MIMES[ext], "name": path.rsplit("/", 1)[-1]}
                 if len(raw) <= MAX_IMAGE_BYTES else None)
        return _result("image", owner, repo, f"{where} @ {ref}", f"(an image, {len(raw)} bytes)",
                       ref=ref, path=path, url=html, image=image)
    if _looks_binary(raw):
        return _result("binary", owner, repo, f"{where} @ {ref}", f"(a binary file, {len(raw)} bytes: not shown)",
                       ref=ref, path=path, url=html)
    return _result("text", owner, repo, f"{where} @ {ref}", raw.decode("utf-8", "replace"), ref=ref, path=path,
                   url=html, offset=offset, limit=limit)


def read_path(owner: str, repo: str, path: str = "", ref: str = "",
              offset: int = 0, limit: int = MAX_CHARS) -> Dict[str, Any]:
    """A file's content or a folder's listing at `ref` (default branch when empty)."""
    if not _valid(owner, repo):
        raise GitHubError("repo must be owner/name", 400)
    path = "/".join(p for p in str(path or "").split("/") if p and p not in (".", ".."))
    if not ref:
        ref = str(_json(f"/repos/{_q(owner)}/{_q(repo)}", f"{owner}/{repo}").get("default_branch") or "")
    data = _json(f"/repos/{_q(owner)}/{_q(repo)}/contents/{_qpath(path)}?ref={_q(ref)}",
                 f"{owner}/{repo}/{path}" if path else f"{owner}/{repo}")
    return _content_result(owner, repo, ref, path, data, offset, limit)


def list_files(owner: str, repo: str, path: str = "", ref: str = "") -> Dict[str, Any]:
    """Every file under `path` (recursive), at most MAX_TREE_ENTRIES."""
    if not _valid(owner, repo):
        raise GitHubError("repo must be owner/name", 400)
    if not ref:
        ref = str(_json(f"/repos/{_q(owner)}/{_q(repo)}", f"{owner}/{repo}").get("default_branch") or "")
    data = _json(f"/repos/{_q(owner)}/{_q(repo)}/git/trees/{_q(ref)}?recursive=1", f"{owner}/{repo} @ {ref}")
    prefix = "/".join(p for p in str(path or "").split("/") if p)
    rows = [e for e in data.get("tree") or [] if e.get("type") == "blob"
            and (not prefix or str(e.get("path", "")).startswith(prefix + "/"))]
    lines = [f"{e['path']}  ({e.get('size', '?')} bytes)" for e in rows[:MAX_TREE_ENTRIES]]
    if len(rows) > MAX_TREE_ENTRIES:
        lines.append(f"[{len(rows) - MAX_TREE_ENTRIES} more files not shown.]")
    if data.get("truncated"):
        lines.append("[GitHub truncated the tree: the repository is very large.]")
    where = f"{owner}/{repo}/{prefix}" if prefix else f"{owner}/{repo}"
    return _result("tree", owner, repo, f"files in {where} @ {ref}", "\n".join(lines) or "(no files)",
                   ref=ref, path=prefix, url=f"https://github.com/{owner}/{repo}/tree/{ref}/{prefix}".rstrip("/"))


def read_repo(owner: str, repo: str) -> Dict[str, Any]:
    """A repository's front page: description, top-level files, README."""
    info = _json(f"/repos/{_q(owner)}/{_q(repo)}", f"{owner}/{repo}")
    ref = str(info.get("default_branch") or "")
    lines = [f"{info.get('full_name') or owner + '/' + repo} ({'private' if info.get('private') else 'public'}), "
             f"default branch {ref}"]
    if info.get("description"):
        lines.append(f"Description: {info['description']}")
    try:
        top = _json(f"/repos/{_q(owner)}/{_q(repo)}/contents?ref={_q(ref)}", f"{owner}/{repo}")
        if isinstance(top, list):
            lines.append("\nTop-level files:\n" + "\n".join(_tree_lines(top)))
    except GitHubError:
        pass
    status, _h, body = _get(f"/repos/{_q(owner)}/{_q(repo)}/readme?ref={_q(ref)}",
                            accept="application/vnd.github.raw+json", max_bytes=MAX_FILE_BYTES)
    if status == 200 and not _looks_binary(body):
        lines.append("\nREADME:\n" + body.decode("utf-8", "replace"))
    return _result("repo", owner, repo, f"{owner}/{repo}", "\n".join(lines), ref=ref,
                   url=f"https://github.com/{owner}/{repo}")


def read_pull(owner: str, repo: str, number: int, offset: int = 0, limit: int = MAX_CHARS) -> Dict[str, Any]:
    """A PR: title, state, body, and a diff summary (files with +/- and the
    patches while they fit)."""
    base = f"/repos/{_q(owner)}/{_q(repo)}"
    pr = _json(f"{base}/pulls/{int(number)}", f"{owner}/{repo} PR #{number}")
    files: List[Dict[str, Any]] = []
    page = 1
    while len(files) < MAX_PR_FILES and page <= 3:
        batch = _json(f"{base}/pulls/{int(number)}/files?per_page=100&page={page}", f"PR #{number} files")
        if not isinstance(batch, list) or not batch:
            break
        files.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    head = [f"PR #{number}: {pr.get('title') or ''}",
            f"State: {'merged' if pr.get('merged_at') else pr.get('state')}"
            f"{' (draft)' if pr.get('draft') else ''}, by {(pr.get('user') or {}).get('login', '?')}, "
            f"{(pr.get('head') or {}).get('ref', '?')} -> {(pr.get('base') or {}).get('ref', '?')}",
            f"{pr.get('changed_files', len(files))} files, +{pr.get('additions', 0)} -{pr.get('deletions', 0)}",
            "", "Description:", (pr.get("body") or "(none)").strip(), "", "Files changed:"]
    head += [f"- {f.get('status', '?')} {f.get('filename')} (+{f.get('additions', 0)} -{f.get('deletions', 0)})"
             for f in files]
    if pr.get("changed_files") and pr["changed_files"] > len(files):
        head.append(f"[{pr['changed_files'] - len(files)} more files not listed.]")
    text = "\n".join(head)
    patches = []
    budget = MAX_CHARS - len(text) - 200
    for f in files:
        p = f.get("patch")
        if not p:
            continue
        chunk = f"\n--- {f.get('filename')}\n{p}"
        if len(chunk) > budget:
            patches.append(f"\n[Diffs of the remaining files left out to stay within {MAX_CHARS} characters.]")
            break
        patches.append(chunk)
        budget -= len(chunk)
    if patches:
        text += "\n\nDiff:" + "".join(patches)
    return _result("pull", owner, repo, f"{owner}/{repo} PR #{number}: {pr.get('title') or ''}", text,
                   url=str(pr.get("html_url") or ""), offset=offset, limit=limit)


def read_issue(owner: str, repo: str, number: int, offset: int = 0, limit: int = MAX_CHARS) -> Dict[str, Any]:
    """An issue (or a PR's conversation): title, state, body, comments."""
    base = f"/repos/{_q(owner)}/{_q(repo)}"
    iss = _json(f"{base}/issues/{int(number)}", f"{owner}/{repo} issue #{number}")
    if iss.get("pull_request"):
        return read_pull(owner, repo, number, offset, limit)
    lines = [f"Issue #{number}: {iss.get('title') or ''}",
             f"State: {iss.get('state')}, by {(iss.get('user') or {}).get('login', '?')}",
             "", (iss.get("body") or "(no description)").strip()]
    if iss.get("comments"):
        comments = _json(f"{base}/issues/{int(number)}/comments?per_page={MAX_COMMENTS}", f"issue #{number} comments")
        for c in comments if isinstance(comments, list) else []:
            lines += ["", f"Comment by {(c.get('user') or {}).get('login', '?')}:", (c.get("body") or "").strip()]
    return _result("issue", owner, repo, f"{owner}/{repo} issue #{number}: {iss.get('title') or ''}",
                   "\n".join(lines), url=str(iss.get("html_url") or ""), offset=offset, limit=limit)


def read_url(url: str, offset: int = 0, limit: int = MAX_CHARS) -> Optional[Dict[str, Any]]:
    """What a GitHub URL shows, read through the API, or None when it is not
    a GitHub URL this reads. Raises GitHubError when GitHub says no."""
    t = parse_url(url)
    if not t:
        return None
    o, r = t["owner"], t["repo"]
    if t["kind"] == "repo":
        return read_repo(o, r)
    if t["kind"] == "pull":
        return read_pull(o, r, t["number"], offset, limit)
    if t["kind"] == "issue":
        return read_issue(o, r, t["number"], offset, limit)
    ref, path, data = _resolve_ref_path(o, r, t["rest"])
    return _content_result(o, r, ref, path, data, offset, limit)


def safe_read_url(url: str) -> Optional[Dict[str, Any]]:
    """read_url for the side panel: never raises. None for a non-GitHub URL,
    {"ok": False, "error"} when GitHub said no."""
    try:
        return read_url(url)
    except GitHubError as e:
        return {"ok": False, "error": _scrub(e.message)[:300], "status": e.status}
    except Exception as e:
        logger.warning("[github_read] read failed: %s", type(e).__name__)
        return {"ok": False, "error": f"reading it failed ({type(e).__name__})", "status": 500}


def describe(res: Dict[str, Any]) -> str:
    """A result as text for the model (the caller wraps it as untrusted)."""
    label = {"text": "File", "pdf": "PDF (extracted text)", "image": "Image", "binary": "File",
             "tree": "Folder listing", "pull": "Pull request", "issue": "Issue", "repo": "Repository"}
    head = f"GitHub {label.get(res.get('kind'), 'content')}: {res.get('title')}"
    if res.get("url"):
        head += f"\n{res['url']}"
    note = ""
    if res.get("trimmed"):
        start = res.get("offset") or 0
        end = start + len(res.get("text") or "")
        more = f" Pass offset {end} to read on." if end < (res.get("total") or 0) else " This is the end."
        note = f"\n[Trimmed: characters {start}-{end} of {res.get('total')} are included.{more}]"
    return f"{head}\n\n{res.get('text') or '(empty)'}{note}"
