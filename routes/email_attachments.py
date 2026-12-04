"""Email attachments for API callers, straight from IMAP and strictly read only.

    GET /api/codex/emails/{uid}/attachments            the list (from BODYSTRUCTURE, no bodies fetched)
    GET /api/codex/emails/{uid}/attachments/{part}     one attachment's bytes (BODY.PEEK[part])

The folder is opened read only (EXAMINE) and every fetch is BODY.PEEK, so reading an attachment never marks the
message read. `part` is the IMAP body part number ("2", "1.2", "3.1"): stable for a message, and the same id
the message detail response (/api/codex/emails/{uid}) now carries on each attachment.

Which parts count as attachments is the same rule the mail page uses (routes.email_helpers
._list_attachments_from_msg): every leaf part except text/plain and text/html bodies that are not marked
attachment. Inline images (Content-ID, for cid: links in the HTML) are listed too, with inline true.
"""

import base64
import binascii
import email.message
import quopri
import re
import urllib.parse

ATTACHMENT_MAX_BYTES = 50 * 1024 * 1024
PART_RE = re.compile(r"^[1-9][0-9]{0,4}(\.[1-9][0-9]{0,4}){0,9}$")
UID_RE = re.compile(r"^[1-9][0-9]{0,11}$")
_CTYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$")


class AttachmentError(Exception):
    """An error with the HTTP status it maps to."""

    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status
        self.detail = detail


# ---------------------------------------------------------------------------------------------- IMAP parsing
def _join_fetch(data):
    """imaplib FETCH data -> one bytes string with literals kept as {n}CRLF<bytes>.

    imaplib hands a literal back as a (line-ending-in-{n}, literal) tuple followed by the rest of the line."""
    out = b""
    for item in data or []:
        if item is None:
            continue
        if isinstance(item, tuple):
            out += bytes(item[0]) + b"\r\n" + bytes(item[1] or b"")
        else:
            out += bytes(item)
    return out


def _tokenize(buf):
    """IMAP s-expressions: lists, quoted strings, literals, NIL and atoms. Strings come back as bytes, NIL as
    None, lists as Python lists."""
    stack, cur, i, n = [], [], 0, len(buf)
    while i < n:
        c = buf[i:i + 1]
        if c in (b" ", b"\r", b"\n", b"\t"):
            i += 1
        elif c == b"(":
            stack.append(cur)
            cur = []
            i += 1
        elif c == b")":
            if not stack:
                raise ValueError("unbalanced )")
            done, cur = cur, stack.pop()
            cur.append(done)
            i += 1
        elif c == b'"':
            j, val = i + 1, bytearray()
            while j < n and buf[j:j + 1] != b'"':
                if buf[j:j + 1] == b"\\" and j + 1 < n:
                    j += 1
                val += buf[j:j + 1]
                j += 1
            if j >= n:
                raise ValueError("unterminated string")
            cur.append(bytes(val))
            i = j + 1
        elif c == b"{":
            m = re.match(rb"\{(\d+)\+?\}\r\n", buf[i:i + 24])
            if not m:
                raise ValueError("bad literal")
            start = i + m.end()
            size = int(m.group(1))
            if start + size > n:
                raise ValueError("short literal")
            cur.append(buf[start:start + size])
            i = start + size
        else:
            m = re.match(rb"[^\s()\"{]+(\[[^\]]*\](<\d+>)?)?", buf[i:])
            if not m or not m.group(0):
                raise ValueError("bad atom")
            tok = m.group(0)
            cur.append(None if tok.upper() == b"NIL" else tok)
            i += len(tok)
    if stack:
        raise ValueError("unbalanced (")
    return cur


def _fetch_items(data):
    """FETCH response -> {ITEM-NAME: value}, merged over the FETCH lists in it (a server may send an extra
    FLAGS-only FETCH alongside the one asked for). {} when there is none."""
    items = {}
    for tok in _tokenize(_join_fetch(data)):
        if isinstance(tok, list):
            for a in range(0, len(tok) - 1, 2):
                name = tok[a]
                if isinstance(name, bytes):
                    items.setdefault(name.decode("ascii", "replace").upper(), tok[a + 1])
    return items


def _s(v):
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return str(v)


def _params(lst):
    """A BODYSTRUCTURE parameter list ("NAME" "value" ...) as [(name, value)], names lowercased."""
    if not isinstance(lst, list):
        return []
    return [(_s(lst[k]).lower(), _s(lst[k + 1])) for k in range(0, len(lst) - 1, 2)]


def _decode_words(value):
    from routes.email_helpers import _decode_header
    try:
        return _decode_header(value) if "=?" in value else value
    except Exception:
        return value


def _filename(ct_params, disp_params):
    """The filename the parts' parameters give, with RFC 2231 (filename*, continuations) and RFC 2047 decoded,
    by letting the email package read them back as headers."""
    def quoted(v):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ") + '"'

    m = email.message.Message()
    if disp_params:
        m["Content-Disposition"] = "attachment; " + "; ".join(f"{k}={quoted(v)}" for k, v in disp_params
                                                               if re.fullmatch(r"[a-z0-9*_.-]+", k))
    if ct_params:
        m["Content-Type"] = "application/octet-stream; " + "; ".join(
            f"{k}={quoted(v)}" for k, v in ct_params if re.fullmatch(r"[a-z0-9*_.-]+", k))
    try:
        name = m.get_filename()
    except Exception:
        name = None
    return _decode_words(name) if name else ""


def _ext_for(ctype):
    sub = ctype.split("/")[-1] if "/" in ctype else "bin"
    return re.sub(r"[^a-z0-9]+", "", sub.lower())[:12] or "bin"


def _decoded_size(encoding, encoded_size):
    """A close estimate of the decoded size from BODYSTRUCTURE's encoded octet count."""
    enc = (encoding or "").lower()
    if enc == "base64":
        # 76 characters plus CRLF per line, 4 characters per 3 bytes
        return max(0, int(encoded_size * 76 / 78 * 3 / 4))
    return max(0, int(encoded_size))


def _walk_bodystructure(node, prefix, out):
    """Depth first over a BODYSTRUCTURE, giving each leaf its IMAP part number. Descends into message/rfc822
    like email.Message.walk does, so the order and the numbers match the parsed message."""
    if not isinstance(node, list) or not node:
        return
    if isinstance(node[0], list):                                    # multipart: children then subtype
        k = 0
        while k < len(node) and isinstance(node[k], list):
            _walk_bodystructure(node[k], (prefix + "." if prefix else "") + str(k + 1), out)
            k += 1
        return
    part = prefix or "1"
    mtype, subtype = _s(node[0]).lower(), _s(node[1]).lower() if len(node) > 1 else ""
    ctype = f"{mtype}/{subtype}"
    ct_params = _params(node[2]) if len(node) > 2 else []
    cid = _s(node[3]) if len(node) > 3 else ""
    encoding = _s(node[5]).lower() if len(node) > 5 else ""
    try:
        size = int(_s(node[6]) or 0) if len(node) > 6 else 0
    except ValueError:
        size = 0
    if ctype == "message/rfc822" and len(node) > 8 and isinstance(node[8], list):
        inner = node[8]
        if inner and isinstance(inner[0], list):
            _walk_bodystructure(inner, part, out)
        else:
            _walk_bodystructure(inner, part + ".1", out)
        return
    ext = 8 if mtype == "text" else 7                               # index of body MD5
    disp = node[ext + 1] if len(node) > ext + 1 else None
    disp_type, disp_params = "", []
    if isinstance(disp, list) and disp:
        disp_type = _s(disp[0]).lower()
        disp_params = _params(disp[1]) if len(disp) > 1 else []
    out.append({"part": part, "content_type": ctype, "ct_params": ct_params, "content_id": cid,
                "encoding": encoding, "encoded_size": size, "disposition": disp_type,
                "disp_params": disp_params})


def attachments_from_bodystructure(bs):
    """BODYSTRUCTURE (parsed list) -> the attachment list the API returns."""
    leaves = []
    _walk_bodystructure(bs, "", leaves)
    multipart = isinstance(bs, list) and bool(bs) and isinstance(bs[0], list)
    out = []
    for leaf in leaves:
        ctype = leaf["content_type"]
        if ctype in ("text/plain", "text/html") and leaf["disposition"] != "attachment":
            continue
        if not multipart and leaf["disposition"] != "attachment" and ctype.startswith("text/"):
            continue
        idx = len(out)
        name = _filename(leaf["ct_params"], leaf["disp_params"]) or f"attachment_{idx}.{_ext_for(ctype)}"
        cid = leaf["content_id"].strip().strip("<>").strip()
        out.append({
            "index": idx,
            "part": leaf["part"],
            "filename": name,
            "content_type": ctype,
            "size": _decoded_size(leaf["encoding"], leaf["encoded_size"]),
            "encoded_size": leaf["encoded_size"],
            "encoding": leaf["encoding"] or "7bit",
            "content_id": cid,
            "inline": leaf["disposition"] == "inline" or (leaf["disposition"] != "attachment" and bool(cid)),
        })
    return out


# ---------------------------------------------------------------------------------------------- parsed messages
def _walk_message(msg, prefix, out):
    """Same numbering as _walk_bodystructure, over an email.message.Message."""
    if msg.is_multipart():
        payload = msg.get_payload()
        if msg.get_content_type() == "message/rfc822":
            inner = payload[0] if payload else None
            if inner is not None:
                _walk_message(inner, prefix if inner.is_multipart() else prefix + ".1", out)
            return
        for k, child in enumerate(payload or []):
            _walk_message(child, (prefix + "." if prefix else "") + str(k + 1), out)
        return
    out.append((prefix or "1", msg))


def add_part_ids(msg, attachments):
    """Give each entry of _list_attachments_from_msg(msg) its IMAP part number, Content-ID and inline flag
    (additive fields, so the message detail response stays compatible). Entries are matched in order."""
    if not msg.is_multipart():
        return attachments
    leaves = []
    _walk_message(msg, "", leaves)
    picked = []
    for part, p in leaves:
        cd = str(p.get("Content-Disposition", ""))
        ct = p.get_content_type()
        if ct in ("text/plain", "text/html") and "attachment" not in cd:
            continue
        picked.append((part, p))
    if len(picked) != len(attachments):
        return attachments
    for a, (part, p) in zip(attachments, picked):
        cid = str(p.get("Content-ID", "") or "").strip().strip("<>").strip()
        a.setdefault("part", part)
        a.setdefault("content_id", cid)
        a.setdefault("inline", bool(a.get("is_inline")) or ("attachment" not in str(p.get("Content-Disposition", "")).lower() and bool(cid)))
    return attachments


# ---------------------------------------------------------------------------------------------- decoding, headers
def decode_body(raw, encoding):
    enc = (encoding or "").lower()
    if enc == "base64":
        try:
            return base64.b64decode(re.sub(rb"[^A-Za-z0-9+/=]", b"", raw) + b"==", validate=False)
        except (binascii.Error, ValueError):
            raise AttachmentError(502, "The attachment could not be decoded")
    if enc == "quoted-printable":
        return quopri.decodestring(raw)
    return raw


def safe_filename(name):
    """A filename safe to put in a header and to save: no paths, no control characters, at most 150 chars."""
    name = str(name or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f\"<>:|?*;]", "_", name).strip().strip(".").strip()
    if len(name) > 150:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:140] + "." + ext[:9]) if dot and len(ext) <= 9 else name[:150]
    return name or "attachment"


def download_headers(filename):
    name = safe_filename(filename)
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", name.encode("ascii", "replace").decode("ascii")) or "attachment"
    disp = f'attachment; filename="{ascii_name}"'
    if ascii_name != name:
        disp += "; filename*=UTF-8''" + urllib.parse.quote(name, safe="")
    return {
        "Content-Disposition": disp,
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, no-store",
    }


def safe_content_type(ctype):
    ctype = str(ctype or "").lower().strip()
    return ctype if _CTYPE_RE.match(ctype) else "application/octet-stream"


# ---------------------------------------------------------------------------------------------- IMAP work
def _check_ids(uid, part=None):
    if not UID_RE.match(str(uid or "")):
        raise AttachmentError(404, "Email not found")
    if part is not None and not PART_RE.match(str(part or "")):
        raise AttachmentError(404, "Attachment not found")


def _bodystructure(conn, uid):
    status, data = conn.uid("FETCH", str(uid).encode(), "(UID BODYSTRUCTURE)")
    if status != "OK" or not data or data == [None]:
        raise AttachmentError(404, "Email not found")
    try:
        items = _fetch_items(data)
    except ValueError:
        raise AttachmentError(502, "Could not read the message structure")
    bs = items.get("BODYSTRUCTURE")
    if not isinstance(bs, list):
        raise AttachmentError(404, "Email not found")
    return bs


def _open(conn, folder):
    from routes.email_helpers import _q
    status, _ = conn.select(_q(folder or "INBOX"), readonly=True)
    if status != "OK":
        raise AttachmentError(404, "Folder not found")


def list_attachments(imap_cm, uid, folder="INBOX"):
    """{"uid", "folder", "attachments": [...]} for one message. imap_cm is a context manager giving an
    imaplib connection (routes.email_helpers._imap(account_id, owner=owner))."""
    _check_ids(uid)
    with imap_cm as conn:
        _open(conn, folder)
        bs = _bodystructure(conn, uid)
    return {"uid": str(uid), "folder": folder, "attachments": attachments_from_bodystructure(bs)}


def fetch_attachment(imap_cm, uid, part, folder="INBOX", max_bytes=ATTACHMENT_MAX_BYTES):
    """(meta, bytes) for one attachment part, transfer encoding decoded. Never marks anything read."""
    _check_ids(uid, part)
    with imap_cm as conn:
        _open(conn, folder)
        bs = _bodystructure(conn, uid)
        meta = next((a for a in attachments_from_bodystructure(bs) if a["part"] == part), None)
        if meta is None:
            raise AttachmentError(404, "Attachment not found")
        if meta["size"] > max_bytes:
            raise AttachmentError(413, f"Attachment is larger than {max_bytes // (1024 * 1024)} MB: open it in the mail app")
        status, data = conn.uid("FETCH", str(uid).encode(), f"(BODY.PEEK[{part}])")
    if status != "OK" or not data or data == [None]:
        raise AttachmentError(404, "Attachment not found")
    raw = None
    for item in data:
        if isinstance(item, tuple) and len(item) > 1 and re.search(rb"BODY\[" + re.escape(part.encode()) + rb"\]",
                                                                 bytes(item[0] or b""), re.I):
            raw = bytes(item[1] or b"")
            break
    if raw is None:                       # a small part may come back as a quoted string, not a literal
        try:
            val = _fetch_items(data).get(f"BODY[{part}]")
        except ValueError:
            val = None
        raw = val if isinstance(val, bytes) else None
    if raw is None:
        raise AttachmentError(404, "Attachment not found")
    body = decode_body(raw, meta["encoding"])
    if len(body) > max_bytes:
        raise AttachmentError(413, f"Attachment is larger than {max_bytes // (1024 * 1024)} MB: open it in the mail app")
    meta = dict(meta, size=len(body))
    return meta, body


def tools_schema():
    """OpenAI tools (function calling) definitions for the read only email calls of /api/codex."""
    uid = {"type": "string", "description": "The message UID from email_list."}
    folder = {"type": "string", "description": "IMAP folder, default INBOX."}
    account = {"type": "string", "description": "Optional mail account id; default is the owner's default account."}
    return [
        {"type": "function", "function": {
            "name": "email_list",
            "description": "Newest messages in a folder: uid, subject, sender, date, has_attachments.",
            "parameters": {"type": "object", "properties": {
                "folder": folder, "account_id": account,
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "offset": {"type": "integer", "minimum": 0},
                "filter": {"type": "string", "enum": ["all", "unread"]},
            }}}},
        {"type": "function", "function": {
            "name": "email_read",
            "description": ("One message: headers, text and HTML body, and its attachments (each with part, "
                            "filename, content_type, size, content_id, inline). Does not mark it read."),
            "parameters": {"type": "object", "properties": {"uid": uid, "folder": folder, "account_id": account},
                           "required": ["uid"]}}},
        {"type": "function", "function": {
            "name": "email_attachments",
            "description": ("The attachments of one message, inline images included: index, part, filename, "
                            "content_type, size, content_id, inline. Fetches no file contents."),
            "parameters": {"type": "object", "properties": {"uid": uid, "folder": folder, "account_id": account},
                           "required": ["uid"]}}},
        {"type": "function", "function": {
            "name": "email_attachment_download",
            "description": (f"The bytes of one attachment (binary HTTP response with its Content-Type). At most "
                            f"{ATTACHMENT_MAX_BYTES // (1024 * 1024)} MB. Does not mark the message read."),
            "parameters": {"type": "object", "properties": {
                "uid": uid, "folder": folder, "account_id": account,
                "part": {"type": "string", "description": 'The attachment part from email_attachments, like "2" or "1.2".'},
            }, "required": ["uid", "part"]}}},
    ]


ROUTES = {
    "email_list": "GET /api/codex/emails?folder=&limit=&offset=&filter=&account_id=",
    "email_read": "GET /api/codex/emails/{uid}?folder=&account_id=",
    "email_attachments": "GET /api/codex/emails/{uid}/attachments?folder=&account_id=",
    "email_attachment_download": "GET /api/codex/emails/{uid}/attachments/{part}?folder=&account_id=",
}
