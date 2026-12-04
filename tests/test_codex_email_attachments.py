"""Email attachments over the scoped API: /api/codex/emails/{uid}/attachments[/{part}].

A fake IMAP server answers BODYSTRUCTURE and BODY.PEEK[part] from real MIME messages, the way a server would
(literals included), so the part numbers, decoding and the read only behaviour are checked end to end."""
import asyncio
import base64
import email
import email.policy
import re
from contextlib import contextmanager
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routes import codex_routes, email_helpers
from routes import email_attachments as EA

PDF = b"%PDF-1.4\n" + bytes(range(256)) * 40 + b"\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(200)) * 3
TXT = "Café notes = résumé, line with = sign and a long line " * 4


# ---------------------------------------------------------------------------------------------- fixtures
def _base(subject):
    m = EmailMessage()
    m["From"] = "Sender <sender@example.com>"
    m["To"] = "owner@example.com"
    m["Subject"] = subject
    m["Message-ID"] = f"<{subject.replace(' ', '-')}@example.com>"
    return m


def msg_pdf():
    m = _base("articles")
    m.set_content("See attached.")
    m.add_attachment(PDF, maintype="application", subtype="pdf", filename="Articles of Organization.pdf")
    return m


def msg_inline_image():
    m = _base("inline image")
    m.set_content("plain version")
    m.add_alternative('<p>Logo: <img src="cid:logo123@example.com"></p>', subtype="html")
    html = m.get_payload()[1]
    html.add_related(PNG, maintype="image", subtype="png", cid="<logo123@example.com>")
    return m


def msg_nested():
    """mixed( alternative(text, html), pdf, message/rfc822( mixed(text, txt-attachment qp) ) )"""
    inner = _base("forwarded")
    inner.set_content("inner body")
    inner.add_attachment(TXT.encode("utf-8"), maintype="text", subtype="plain", filename="notes.txt")
    inner_att = inner.get_payload()[1]
    del inner_att["Content-Transfer-Encoding"]
    inner_att.set_payload(TXT.encode("utf-8"))
    email.encoders.encode_quopri(inner_att)
    m = _base("nested")
    m.set_content("outer text")
    m.add_alternative("<p>outer html</p>", subtype="html")
    m.add_attachment(PDF, maintype="application", subtype="pdf", filename="report.pdf")
    m.add_attachment(inner)
    return m


def msg_non_ascii_name():
    m = _base("unicode")
    m.set_content("x")
    m.add_attachment(PDF, maintype="application", subtype="pdf", filename="Résumé 履歴.pdf")
    return m


def msg_rfc2047_name():
    raw = (b"From: sender@example.com\r\nTo: owner@example.com\r\nSubject: q\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: multipart/mixed; boundary=XX\r\n\r\n"
           b"--XX\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
           b"--XX\r\nContent-Type: application/pdf; name=\"=?UTF-8?B?" + base64.b64encode("Übersicht.pdf".encode()) +
           b"?=\"\r\nContent-Disposition: attachment\r\nContent-Transfer-Encoding: base64\r\n\r\n" +
           base64.encodebytes(PDF) + b"\r\n--XX--\r\n")
    return email.message_from_bytes(raw, policy=email.policy.compat32)


def msg_rfc2231_name():
    """filename*= with continuations, as Outlook and Gmail send long non-ASCII names."""
    raw = (b"From: sender@example.com\r\nTo: owner@example.com\r\nSubject: r\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: multipart/mixed; boundary=XX\r\n\r\n"
           b"--XX\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
           b"--XX\r\nContent-Type: application/pdf\r\n"
           b"Content-Disposition: attachment; filename*0*=utf-8''Re%CC%81sume%CC%81%20; filename*1*=%E2%80%93%20final.pdf\r\n"
           b"Content-Transfer-Encoding: base64\r\n\r\n" + base64.encodebytes(PDF) + b"\r\n--XX--\r\n")
    return email.message_from_bytes(raw, policy=email.policy.compat32)


# ---------------------------------------------------------------------------------------------- fake IMAP
def _q(v):
    """An IMAP string: quoted when plain ASCII, a literal otherwise."""
    if v is None:
        return "NIL"
    s = str(v)
    if all(32 <= ord(c) < 127 for c in s) and '"' not in s and "\\" not in s:
        return f'"{s}"'
    b = s.encode("utf-8")
    return "\x00LIT" + base64.b64encode(b).decode() + "\x00"


def _plist(params):
    if not params:
        return "NIL"
    return "(" + " ".join(f"{_q(k.upper())} {_q(v)}" for k, v in params) + ")"


def _raw_params(part, header):
    """The parameters as they are on the wire (RFC 2231 pieces kept, like a server reports them)."""
    val = part.get(header)
    if val is None:
        return [], ""
    pieces = [p.strip() for p in re.split(r";(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", str(val))]
    out = []
    for p in pieces[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            out.append((k.strip(), v.strip().strip('"')))
    return out, pieces[0].lower()


def _raw_body(part):
    raw = part.as_bytes(policy=email.policy.compat32) if hasattr(part, "as_bytes") else bytes(part)
    raw = raw.replace(b"\r\n", b"\n")
    return raw.split(b"\n\n", 1)[1] if b"\n\n" in raw else b""


def bodystructure(part):
    if part.is_multipart() and part.get_content_type() != "message/rfc822":
        kids = "".join(bodystructure(p) for p in part.get_payload())
        return f'({kids} "{part.get_content_subtype().upper()}" ("BOUNDARY" "b") NIL NIL NIL)'
    ct_params, _ = _raw_params(part, "Content-Type")
    disp_params, disp = _raw_params(part, "Content-Disposition")
    cid = part.get("Content-ID")
    enc = (part.get("Content-Transfer-Encoding") or "7bit").upper()
    body = _raw_body(part)
    fields = [_q(part.get_content_maintype().upper()), _q(part.get_content_subtype().upper()), _plist(ct_params),
              _q(cid), "NIL", _q(enc), str(len(body))]
    if part.get_content_maintype() == "text":
        fields.append(str(body.count(b"\n")))
    if part.get_content_type() == "message/rfc822":
        fields += ["NIL", bodystructure(part.get_payload()[0]), str(body.count(b"\n"))]
    fields.append("NIL")
    fields.append(f"({_q(disp.upper())} {_plist(disp_params)})" if disp else "NIL")
    fields += ["NIL", "NIL"]
    return "(" + " ".join(fields) + ")"


def part_body(msg, part):
    node = msg
    for n in part.split("."):
        if node.get_content_type() == "message/rfc822":
            node = node.get_payload()[0]
            if not node.is_multipart():
                assert n == "1"
                continue
        if not node.is_multipart():
            assert n == "1"
            continue
        node = node.get_payload()[int(n) - 1]
    return _raw_body(node)


def _imaplib_shape(line):
    """Split a response with literals the way imaplib returns it: (line up to {n}, literal) tuples."""
    out, rest = [], line
    while "\x00LIT" in rest:
        before, after = rest.split("\x00LIT", 1)
        b64, rest = after.split("\x00", 1)
        lit = base64.b64decode(b64)
        out.append(((before + "{%d}" % len(lit)).encode(), lit))
    out.append(rest.encode())
    return out


class FakeIMAP:
    def __init__(self, messages):
        self.messages = {str(uid): m for uid, m in messages.items()}
        self.commands = []
        self.selected = None

    def select(self, mailbox, readonly=False):
        self.commands.append(("SELECT", mailbox, readonly))
        self.selected = (mailbox, readonly)
        return "OK", [b"1"]

    def uid(self, cmd, *args):
        self.commands.append((cmd, *args))
        assert cmd == "FETCH", "only FETCH is allowed"
        uid = args[0].decode() if isinstance(args[0], bytes) else str(args[0])
        query = args[1]
        assert "BODY[" not in query, "must use BODY.PEEK"
        msg = self.messages.get(uid)
        if msg is None:
            return "OK", [None]
        if "BODYSTRUCTURE" in query:
            return "OK", _imaplib_shape(f"1 (UID {uid} BODYSTRUCTURE {bodystructure(msg)})")
        m = re.search(r"BODY\.PEEK\[([0-9.]+)\]", query)
        body = part_body(msg, m.group(1))
        return "OK", [(f"1 (UID {uid} BODY[{m.group(1)}] {{{len(body)}}}".encode(), body), b")"]


@pytest.fixture
def imap(monkeypatch):
    fake = FakeIMAP({1: msg_pdf(), 2: msg_inline_image(), 3: msg_nested(), 4: msg_non_ascii_name(),
                     5: msg_rfc2047_name(), 6: msg_rfc2231_name()})

    @contextmanager
    def _fake_imap(account_id=None, owner=""):
        fake.owner = owner
        yield fake

    monkeypatch.setattr(email_helpers, "_imap", _fake_imap)
    return fake


@pytest.fixture
def routes():
    router = codex_routes.setup_codex_routes()
    return {r.path: r.endpoint for r in router.routes}


def _req(scopes):
    return SimpleNamespace(state=SimpleNamespace(
        api_token=True, api_token_scopes=scopes, api_token_owner="owner", current_user="api"))


def _list(routes, uid, scopes=("email:read",), **kw):
    return asyncio.run(routes["/api/codex/emails/{uid}/attachments"](_req(list(scopes)), str(uid), **kw))


def _get(routes, uid, part, scopes=("email:read",), **kw):
    return asyncio.run(routes["/api/codex/emails/{uid}/attachments/{part}"](_req(list(scopes)), str(uid), part, **kw))


# ---------------------------------------------------------------------------------------------- tests
def test_pdf_listed_and_downloaded(imap, routes):
    out = _list(routes, 1)
    assert out["uid"] == "1" and out["folder"] == "INBOX"
    [a] = out["attachments"]
    assert a["part"] == "2" and a["filename"] == "Articles of Organization.pdf"
    assert a["content_type"] == "application/pdf" and a["inline"] is False and a["content_id"] == ""
    assert abs(a["size"] - len(PDF)) < len(PDF) * 0.05
    resp = _get(routes, 1, "2")
    assert resp.body == PDF
    assert resp.media_type == "application/pdf"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-disposition"] == 'attachment; filename="Articles of Organization.pdf"'


def test_never_marks_read(imap, routes):
    _list(routes, 1)
    _get(routes, 1, "2")
    selects = [c for c in imap.commands if c[0] == "SELECT"]
    assert selects and all(c[2] is True for c in selects)                 # EXAMINE
    fetches = [c[2] for c in imap.commands if c[0] == "FETCH"]
    assert all("BODY[" not in q for q in fetches) and any("BODY.PEEK[2]" in q for q in fetches)
    assert imap.owner == "owner"


def test_inline_cid_image(imap, routes):
    [a] = _list(routes, 2)["attachments"]
    assert a["content_type"] == "image/png" and a["content_id"] == "logo123@example.com"
    assert a["inline"] is True and a["part"] == "2.2"
    assert _get(routes, 2, a["part"]).body == PNG


def test_nested_multipart_and_quoted_printable(imap, routes):
    atts = _list(routes, 3)["attachments"]
    by_name = {a["filename"]: a for a in atts}
    assert by_name["report.pdf"]["part"] == "2" and by_name["report.pdf"]["encoding"] == "base64"
    notes = by_name["notes.txt"]
    assert notes["part"] == "3.2" and notes["encoding"] == "quoted-printable"
    assert _get(routes, 3, "2").body == PDF
    assert _get(routes, 3, "3.2").body.decode("utf-8") == TXT


def test_non_ascii_filename_literal(imap, routes):
    [a] = _list(routes, 4)["attachments"]
    assert a["filename"] == "Résumé 履歴.pdf"
    resp = _get(routes, 4, a["part"])
    assert resp.body == PDF
    cd = resp.headers["content-disposition"]
    assert cd.startswith('attachment; filename="R_sum_ __.pdf"')
    assert "filename*=UTF-8''R%C3%A9sum%C3%A9%20%E5%B1%A5%E6%AD%B4.pdf" in cd


def test_rfc2047_name(imap, routes):
    [a] = _list(routes, 5)["attachments"]
    assert a["filename"] == "Übersicht.pdf"
    assert _get(routes, 5, "2").body == PDF


def test_rfc2231_continuation_name(imap, routes):
    [a] = _list(routes, 6)["attachments"]
    assert a["filename"] == "Re\u0301sume\u0301 \u2013 final.pdf"
    resp = _get(routes, 6, "2")
    assert resp.body == PDF and "filename*=UTF-8''" in resp.headers["content-disposition"]


def test_missing_part_and_message_404(imap, routes):
    for uid, part in ((1, "9"), (1, "1"), (3, "3"), (99, "2"), (1, "../2"), (1, "2]"), ("x", "2")):
        with pytest.raises(HTTPException) as exc:
            _get(routes, uid, part)
        assert exc.value.status_code == 404, (uid, part)
    with pytest.raises(HTTPException) as exc:
        _list(routes, 99)
    assert exc.value.status_code == 404


def test_size_cap(imap, routes, monkeypatch):
    real = EA.fetch_attachment
    monkeypatch.setattr(EA, "fetch_attachment", lambda *a, **k: real(*a, max_bytes=1024, **k))
    with pytest.raises(HTTPException) as exc:
        _get(routes, 1, "2")
    assert exc.value.status_code == 413 and "MB" in exc.value.detail


@pytest.mark.parametrize("scopes", [["chat"], ["todos:read"], ["inbound:read"], []])
def test_scope_enforced(imap, routes, scopes):
    for call in (lambda: _list(routes, 1, scopes), lambda: _get(routes, 1, "2", scopes),
                 lambda: routes["/api/codex/emails/tools.json"](_req(scopes))):
        with pytest.raises(HTTPException) as exc:
            call()
        assert exc.value.status_code == 403
    assert not [c for c in imap.commands if c[0] == "FETCH"]


def test_read_scope_family_allowed(imap, routes):
    for scopes in (["email:read"], ["email:draft"], ["email:send"]):
        assert _list(routes, 1, scopes)["attachments"]


def test_tools_schema(routes):
    out = routes["/api/codex/emails/tools.json"](_req(["email:read"]))
    names = {t["function"]["name"] for t in out["tools"]}
    assert {"email_attachments", "email_attachment_download"} <= names
    assert set(out["routes"]) == names


def test_detail_response_parts_match_bodystructure():
    """The message detail response's attachments carry the same part ids the download route takes."""
    for m in (msg_pdf(), msg_inline_image(), msg_nested(), msg_non_ascii_name(), msg_rfc2047_name(),
              msg_rfc2231_name()):
        parsed = email.message_from_bytes(m.as_bytes())
        detail = EA.add_part_ids(parsed, email_helpers._list_attachments_from_msg(parsed))
        tokens = EA._tokenize(EA._join_fetch(_imaplib_shape(bodystructure(m))))
        listed = EA.attachments_from_bodystructure(tokens[0])
        assert [a["part"] for a in detail] == [a["part"] for a in listed]
        assert [a["content_id"] for a in detail] == [a["content_id"] for a in listed]
        assert [a["inline"] for a in detail] == [a["inline"] for a in listed]
        assert all(set(a) >= {"index", "filename", "content_type", "size", "is_inline"} for a in detail)


def test_safe_filename_and_content_type():
    assert EA.safe_filename("../../etc/passwd") == "passwd"
    assert EA.safe_filename('a"b\r\nc;.pdf') == "a_b__c_.pdf"
    assert EA.safe_filename("") == "attachment"
    assert len(EA.safe_filename("x" * 400 + ".pdf")) <= 150
    assert EA.safe_content_type("text/html; charset=x") == "application/octet-stream"
    assert EA.safe_content_type("Application/PDF") == "application/pdf"


def test_capabilities_list_attachment_actions(routes):
    caps = routes["/api/codex/capabilities"](_req(["email:read"]))
    assert "attachments" in caps["tools"]["email"]["actions"]
