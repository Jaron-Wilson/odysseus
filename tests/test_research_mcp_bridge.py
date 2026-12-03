"""The stdio MCP bridge for deep research (integrations/mcp/odysseus_research_mcp.py)."""

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "integrations" / "mcp" / "odysseus_research_mcp.py"
_spec = importlib.util.spec_from_file_location("odysseus_research_mcp", _PATH)
mcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp)


def test_initialize_and_tools_list():
    init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-03-26"}})
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert "tools" in init["result"]["capabilities"]
    assert mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = [t["name"] for t in mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
    assert {"deep_research_start", "deep_research_status", "deep_research_report"} <= set(names)


def test_start_sends_query_rounds_model(monkeypatch):
    sent = []

    def fake_call(method, path, *, query=None, body=None, timeout=60):
        sent.append((method, path, body))
        return 200, {"id": "rp-1", "status": "running"}

    monkeypatch.setattr(mcp, "_call", fake_call)
    out = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
        "name": "deep_research_start", "arguments": {"query": "q", "rounds": 4, "model": "m"}}})
    assert out["result"]["isError"] is False
    assert sent == [("POST", "/api/v1/research", {"query": "q", "rounds": 4, "model": "m"})]


def test_report_waits_until_done_and_renders_markdown(monkeypatch):
    answers = [(202, {"status": "running", "report": None}),
               (200, {"status": "done", "report": "# R", "sources": [{"url": "https://a.example", "title": "A"}]})]
    seen = []

    def fake_call(method, path, *, query=None, body=None, timeout=60):
        seen.append((path, query["wait"]))
        return answers.pop(0)

    monkeypatch.setattr(mcp, "_call", fake_call)
    text = mcp.run_tool("deep_research_report", {"id": "rp-1", "wait_seconds": 600})
    assert text.startswith("# R")
    assert "1. [A](https://a.example)" in text
    assert seen[0][0] == "/api/v1/research/rp-1/report"
    assert 0 < seen[0][1] <= mcp.SERVER_WAIT_STEP_S


def test_report_without_wait_returns_status_once(monkeypatch):
    calls = []

    def fake_call(method, path, *, query=None, body=None, timeout=60):
        calls.append(query)
        return 202, {"status": "running", "report": None}

    monkeypatch.setattr(mcp, "_call", fake_call)
    out = json.loads(mcp.run_tool("deep_research_report", {"id": "rp-1"}))
    assert out["status"] == "running" and len(calls) == 1 and calls[0]["wait"] == 0


def test_api_errors_are_tool_errors_not_crashes(monkeypatch):
    monkeypatch.delenv("ODYSSEUS_API_TOKEN", raising=False)
    monkeypatch.delenv("ODYSSEUS_TOKEN", raising=False)
    monkeypatch.setenv("ODYSSEUS_URL", "http://127.0.0.1:9")
    out = mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                      "params": {"name": "deep_research_status", "arguments": {"id": "rp-1"}}})
    assert out["result"]["isError"] is True
    assert "ODYSSEUS_API_TOKEN" in out["result"]["content"][0]["text"]


def test_stdio_loop(monkeypatch):
    lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}), "not json", ""]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(lines) + "\n"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    mcp.main()
    replies = [json.loads(x) for x in out.getvalue().splitlines()]
    assert replies[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert replies[1]["error"]["code"] == -32700
