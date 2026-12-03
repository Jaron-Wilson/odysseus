#!/usr/bin/env python3
"""Odysseus deep research as an MCP server (stdio), for any MCP client:
Claude Code, Claude Desktop, OpenCode, Codex, Cursor and so on.

It is a thin bridge to Odysseus's HTTP API (/api/v1/research, see
docs/deep-research-api.md); Python 3.8+ standard library only, so it runs from a
copy of this one file on any machine that can reach Odysseus.

    ODYSSEUS_URL=http://your-odysseus-host:7000
    ODYSSEUS_API_TOKEN=ody_...      # an API token with the "research" scope
    python3 odysseus_research_mcp.py

Tools: deep_research_start, deep_research_status, deep_research_report (with
an optional wait), deep_research_list, deep_research_cancel. Each run belongs
to the token's owner and shows in their Research Library.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SERVER_NAME = "odysseus-research"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-06-18"
API = "/api/v1/research"
MAX_WAIT_S = 1800          # the longest a deep_research_report call will wait
SERVER_WAIT_STEP_S = 120   # each HTTP call waits at most this long server side

RUN_ID = {"type": "string", "description": "The research id deep_research_start returned (rp-...)."}

TOOLS = [
    {
        "name": "deep_research_start",
        "description": ("Start an Odysseus deep research job: it searches the web over several rounds, reads "
                        "the sources and writes a cited markdown report. Takes several minutes. Returns an id; "
                        "then call deep_research_report with wait_seconds to get the report."),
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "The research question, as specific as possible."},
            "rounds": {"description": 'Research rounds, 1 to 20, or "auto" (default) to stop when the answer is covered.',
                       "anyOf": [{"type": "integer", "minimum": 1, "maximum": 20},
                                 {"type": "string", "enum": ["auto"]}]},
            "model": {"type": "string", "description": "Optional model name; default is the owner's research model."},
        }, "required": ["query"]},
    },
    {
        "name": "deep_research_status",
        "description": "Status of a deep research job (running, done, error or cancelled) with its progress.",
        "inputSchema": {"type": "object", "properties": {"id": RUN_ID}, "required": ["id"]},
    },
    {
        "name": "deep_research_report",
        "description": ("The finished report (markdown) with its sources. wait_seconds (0 to 1800) waits for a "
                        "running job first; if it is still running after that, returns its status instead."),
        "inputSchema": {"type": "object", "properties": {
            "id": RUN_ID,
            "wait_seconds": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_S},
            "format": {"type": "string", "enum": ["markdown", "json"],
                       "description": "markdown (default): report then a source list; json: the raw JSON."},
        }, "required": ["id"]},
    },
    {
        "name": "deep_research_list",
        "description": "Your deep research jobs, newest first.",
        "inputSchema": {"type": "object", "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            "status": {"type": "string", "enum": ["running", "done", "error", "cancelled"]},
        }},
    },
    {
        "name": "deep_research_cancel",
        "description": "Stop a running deep research job.",
        "inputSchema": {"type": "object", "properties": {"id": RUN_ID}, "required": ["id"]},
    },
]


class ApiError(Exception):
    pass


def _base() -> str:
    url = (os.environ.get("ODYSSEUS_URL") or "").rstrip("/")
    if not url:
        raise ApiError("ODYSSEUS_URL is not set")
    return url


def _call(method: str, path: str, *, query=None, body=None, timeout=60):
    """One HTTP call to Odysseus. Returns (status, parsed JSON or text)."""
    token = os.environ.get("ODYSSEUS_API_TOKEN") or os.environ.get("ODYSSEUS_TOKEN") or ""
    if not token:
        raise ApiError("ODYSSEUS_API_TOKEN is not set (an Odysseus API token with the research scope)")
    url = _base() + path
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw)
            detail = detail.get("detail") or detail.get("error") or detail
        except Exception:
            detail = raw[:500]
        raise ApiError(f"Odysseus answered {e.code}: {detail}")
    except urllib.error.URLError as e:
        raise ApiError(f"Cannot reach Odysseus at {_base()}: {e.reason}")
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def _run_path(args) -> str:
    rid = str(args.get("id") or "").strip()
    if not rid:
        raise ApiError("id is required")
    return API + "/" + urllib.parse.quote(rid, safe="")


def _as_markdown(rep: dict) -> str:
    text = rep.get("report") or ""
    sources = rep.get("sources") or []
    if sources:
        lines = [f"{i}. [{s.get('title') or s.get('url')}]({s.get('url')})" for i, s in enumerate(sources, 1)]
        text += "\n\n## Sources\n\n" + "\n".join(lines)
    return text


def run_tool(name: str, args: dict) -> str:
    args = args or {}
    if name == "deep_research_start":
        body = {"query": args.get("query") or ""}
        if args.get("rounds") not in (None, ""):
            body["rounds"] = args["rounds"]
        if args.get("model"):
            body["model"] = args["model"]
        _, out = _call("POST", API, body=body)
        return json.dumps(out, indent=2)
    if name == "deep_research_status":
        _, out = _call("GET", _run_path(args))
        return json.dumps(out, indent=2)
    if name == "deep_research_list":
        _, out = _call("GET", API, query={"limit": args.get("limit"), "status": args.get("status")})
        return json.dumps(out, indent=2)
    if name == "deep_research_cancel":
        _, out = _call("POST", _run_path(args) + "/cancel")
        return json.dumps(out, indent=2)
    if name == "deep_research_report":
        path = _run_path(args) + "/report"
        try:
            wait = max(0, min(MAX_WAIT_S, int(args.get("wait_seconds") or 0)))
        except (TypeError, ValueError):
            wait = 0
        deadline = time.monotonic() + wait
        while True:
            step = int(max(0, min(SERVER_WAIT_STEP_S, deadline - time.monotonic())))
            status, out = _call("GET", path, query={"format": "json", "wait": step}, timeout=step + 60)
            if status != 202 or time.monotonic() >= deadline - 1:
                break
        if not isinstance(out, dict) or out.get("report") is None:
            return json.dumps(out, indent=2)
        if (args.get("format") or "markdown") == "json":
            return json.dumps(out, indent=2)
        return _as_markdown(out)
    raise ApiError(f"Unknown tool: {name}")


def handle(msg: dict):
    """One JSON-RPC message in, the response dict out (None for notifications)."""
    method = msg.get("method")
    mid = msg.get("id")
    if mid is None:
        return None  # notifications/initialized and friends
    if method == "initialize":
        client_version = (msg.get("params") or {}).get("protocolVersion")
        result = {
            "protocolVersion": client_version or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = msg.get("params") or {}
        try:
            text = run_tool(params.get("name"), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": False}
        except ApiError as e:
            result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            try:
                out = handle(msg) if isinstance(msg, dict) else None
            except Exception as e:  # never die on one bad call
                out = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": str(e)}}
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
