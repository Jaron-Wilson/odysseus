"""Documents on the fast chat page (/fast: static/js/fast/files.js).

What matters:

  * the page reuses the full app's path: files go up through /api/upload
    (tied to the chat) and their ids go with the message as `attachments`,
    so the server pulls the text out and puts it in the message with the
    shared inline cap and a note where it was cut (no indexing);
  * the composer only takes documents the server reads, at most 10 files of
    10 MB each (the full app's limits);
  * a private chat (src/private_chats.py) takes no uploads, and an upload
    that arrived in a private chat is never read from another chat; another
    user's upload is never read at all.
"""
import json
import os
import shutil
import subprocess
import types
from pathlib import Path

import pytest
from fastapi import APIRouter, HTTPException

import routes.upload_routes as up
from src import private_chats
from src.chat_handler import ChatHandler
from src.document_processor import MAX_INLINE_ATTACHMENT_CHARS
from src.upload_handler import UploadHandler

ROOT = Path(__file__).resolve().parent.parent
FAST_JS = ROOT / "static" / "js" / "fast"


# ── The page ─────────────────────────────────────────────────────────────

def test_composer_has_attach_button_file_input_and_strip():
    html = (ROOT / "static" / "fast.html").read_text(encoding="utf-8")
    assert 'id="attach-btn"' in html and 'id="file-in"' in html and 'id="files"' in html
    assert 'type="file" id="file-in" multiple' in html


def test_app_uploads_then_sends_ids_as_attachments():
    app = (FAST_JS / "app.js").read_text(encoding="utf-8")
    api = (FAST_JS / "api.js").read_text(encoding="utf-8")
    assert "from './files.js'" in app
    # The full app's upload endpoint, tied to the chat.
    assert "fetch('/api/upload'" in api and "fd.append('session_id', sessionId)" in api
    assert "uploadFiles(pending, sid)" in app
    # The ids go with the message the way the full app sends them.
    assert "attachments: atts.length ? JSON.stringify(atts.map((f) => f.id))" in app
    # Drag and drop onto the chat.
    assert "'drop'" in app and "'dragover'" in app and "dataTransfer.files" in app
    # A retry resends the documents the message had.
    assert "send(text, { retry: true, atts })" in app


def _doc_exts():
    src = (FAST_JS / "files.js").read_text(encoding="utf-8")
    body = src.split("export const DOC_EXTS = [", 1)[1].split("];", 1)[0]
    return [e.strip().strip("'") for e in body.split(",") if e.strip()]


def test_page_only_takes_documents_the_server_reads():
    exts = _doc_exts()
    for must in (".pdf", ".docx", ".txt", ".md", ".csv", ".xlsx", ".pptx"):
        assert must in exts
    h = UploadHandler.__new__(UploadHandler)
    for ext in exts:
        name = f"a{ext}"
        assert h.is_document_file(name), ext
        assert not h.is_image_file(name, ""), ext
        # Not refused by the upload's type check (.js and .sh are, by mime).
        assert h.is_safe_file_type("text/plain", name), ext


def test_page_limits_match_the_full_app():
    files_js = (FAST_JS / "files.js").read_text(encoding="utf-8")
    full = (ROOT / "static" / "js" / "fileHandler.js").read_text(encoding="utf-8")
    assert "MAX_FILES = 10" in files_js and "MAX_FILES = 10" in full
    from src.upload_limits import DEFAULT_CHAT_UPLOAD_MAX_BYTES
    assert "MAX_BYTES = 10 * 1024 * 1024" in files_js
    assert DEFAULT_CHAT_UPLOAD_MAX_BYTES == 10 * 1024 * 1024


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_pick_filters_type_size_count_and_duplicates():
    script = """
const F = await import(process.argv[1]);
const f = (name, size = 100) => ({ name, size });
const out = {};
let r = F.pick([], [f('a.pdf'), f('b.DOCX'), f('c.txt'), f('d.md'), f('e.csv'), f('x.exe'), f('p.png'), f('big.pdf', F.MAX_BYTES + 1)]);
out.names = r.files.map((x) => x.name);
out.skipped = r.skipped;
r = F.pick(r.files, [f('a.pdf')]);
out.dupe = r.files.length;
const many = Array.from({ length: 12 }, (_, i) => f(`n${i}.txt`, i + 1));
r = F.pick([], many);
out.many = r.files.length;
out.manySkipped = r.skipped;
out.size = [F.sizeLabel(512), F.sizeLabel(2048), F.sizeLabel(3 * 1024 * 1024)];
console.log(JSON.stringify(out));
"""
    r = subprocess.run(["node", "--input-type=module", "-e", script, (FAST_JS / "files.js").as_uri()],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["names"] == ["a.pdf", "b.DOCX", "c.txt", "d.md", "e.csv"]
    assert any("x.exe" in s for s in out["skipped"]) and any("p.png" in s for s in out["skipped"])
    assert any("big.pdf" in s and "10.0 MB" in s for s in out["skipped"])
    assert out["dupe"] == 5
    assert out["many"] == 10 and out["manySkipped"] == ["at most 10 files"]
    assert out["size"] == ["512 B", "2 KB", "3.0 MB"]


# ── /api/upload into a private chat ──────────────────────────────────────

def _upload_endpoint(monkeypatch, saved):
    monkeypatch.setattr(up, "router", APIRouter(prefix="/api/upload", tags=["upload"]))
    h = types.SimpleNamespace(upload_rate_log={}, max_concurrent_uploads=5)

    def save_upload(u, client_ip, owner=None, session_id=""):
        saved.append(session_id)
        return {"id": "0" * 32 + ".txt", "name": u.filename, "mime": "text/plain", "size": 1,
                "hash": "h", "uploaded_at": "now"}

    h.save_upload = save_upload
    up.setup_upload_routes(h)
    for r in up.router.routes:
        if getattr(r, "path", None) == "/api/upload" and "POST" in r.methods:
            return r.endpoint
    raise AssertionError("upload endpoint not found")


def _req():
    return types.SimpleNamespace(client=types.SimpleNamespace(host="1.2.3.4"),
                                 state=types.SimpleNamespace(current_user="alice"))


async def test_upload_into_a_private_chat_is_refused(monkeypatch):
    saved = []
    endpoint = _upload_endpoint(monkeypatch, saved)
    monkeypatch.setattr(private_chats, "is_private", lambda sid, name=None, _depth=0: sid == "biz")
    with pytest.raises(HTTPException) as ei:
        await endpoint(_req(), [types.SimpleNamespace(filename="nda.pdf")], session_id="biz")
    assert ei.value.status_code == 403 and "private" in ei.value.detail
    assert saved == []
    out = await endpoint(_req(), [types.SimpleNamespace(filename="notes.md")], session_id="open")
    assert out["files"][0]["name"] == "notes.md" and saved == ["open"]


# ── The text reaching the model ──────────────────────────────────────────

class _Uploads:
    """resolve_upload with the real owner rule; files on disk under tmp."""

    def __init__(self, root, records):
        self.root, self.records = str(root), records

    def resolve_upload(self, upload_id, owner=None):
        info = self.records.get(upload_id)
        if not info or info.get("owner") != owner:
            return None
        return dict(info)

    def _inside_upload_dir(self, path):
        return os.path.realpath(path).startswith(os.path.realpath(self.root))

    def is_image_file(self, name, mime=""):
        return False

    def is_audio_file(self, name, mime=""):
        return False

    def is_document_file(self, name, mime=""):
        return UploadHandler.is_document_file(UploadHandler.__new__(UploadHandler), name, mime)


@pytest.fixture
def handler(tmp_path, monkeypatch):
    def put(fid, name, text, owner="alice", session_id="fast-chat"):
        p = tmp_path / fid
        p.write_text(text, encoding="utf-8")
        mime = "text/csv" if name.endswith(".csv") else "text/plain"
        records[fid] = {"id": fid, "name": name, "path": str(p), "mime": mime, "size": len(text),
                        "owner": owner, "session_id": session_id}

    records = {}
    monkeypatch.setattr("src.chat_handler.model_supports_vision", lambda *a, **k: False)
    monkeypatch.setattr(private_chats, "is_private", lambda sid, name=None, _depth=0: sid == "biz")
    h = ChatHandler(session_manager=None, memory_manager=None, chat_processor=None,
                    research_handler=None, preset_manager=None, upload_handler=_Uploads(tmp_path, records))
    h.put = put
    return h


def _sess():
    return types.SimpleNamespace(model="m", endpoint_url="", owner="alice", id="fast-chat")


async def test_document_text_goes_in_the_message(handler):
    handler.put("a" * 32 + ".md", "plan.md", "# Plan\nShip the fast uploads on Tuesday.")
    handler.put("b" * 32 + ".csv", "q.csv", "name,qty\nbolts,40\n")
    _, content, _, _, meta = await handler.preprocess_message(
        "Summarize", ["a" * 32 + ".md", "b" * 32 + ".csv"], _sess())
    assert isinstance(content, str)
    assert content.startswith("Summarize")
    assert "Ship the fast uploads on Tuesday." in content and "bolts,40" in content
    assert [m["name"] for m in meta] == ["plan.md", "q.csv"]


async def test_big_document_is_capped_with_a_notice(handler):
    handler.put("c" * 32 + ".txt", "big.txt", ("line of text\n" * 6000))
    _, content, _, _, _ = await handler.preprocess_message("Read it", ["c" * 32 + ".txt"], _sess())
    assert len(content) < MAX_INLINE_ATTACHMENT_CHARS + 2000
    assert "truncated" in content.lower()


async def test_upload_from_a_private_chat_is_not_read_here(handler):
    handler.put("d" * 32 + ".txt", "nda.txt", "Acme NDA secret terms", session_id="biz")
    handler.put("e" * 32 + ".txt", "mine.txt", "my own notes", session_id="other-open-chat")
    _, content, _, _, meta = await handler.preprocess_message(
        "What does it say?", ["d" * 32 + ".txt", "e" * 32 + ".txt"], _sess())
    assert "Acme NDA" not in content
    assert "my own notes" in content
    assert [m["name"] for m in meta] == ["mine.txt"]


async def test_another_users_upload_is_not_read(handler):
    handler.put("f" * 32 + ".txt", "bob.txt", "bob's diary", owner="bob")
    _, content, _, _, meta = await handler.preprocess_message("hi", ["f" * 32 + ".txt"], _sess())
    assert "diary" not in content and meta == []
