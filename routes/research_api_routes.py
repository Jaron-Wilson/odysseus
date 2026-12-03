"""Deep research for programs and LLM agents: /api/v1/research/*.

    POST /api/v1/research                  start: {query, rounds?: 1..20 | "auto", model?, endpoint_id?, max_time?}
    GET  /api/v1/research                  the caller's runs, newest first (?limit=, ?status=)
    GET  /api/v1/research/tools.json       OpenAI tools (function calling) schema for the calls below
    GET  /api/v1/research/{id}             status and progress
    GET  /api/v1/research/{id}/report      the report: ?format=json (default, with sources) or markdown;
                                           ?wait=N waits up to N seconds (max 300) for a running job
    POST /api/v1/research/{id}/cancel      stop a running job

Call it with an API token that has the "research" scope (Settings > System > API
Tokens), or from a signed-in browser. A token acts AS ITS OWNER: the run is
started with the owner's models (src/endpoint_resolver.py, owner-scoped), it
is saved under the owner, it shows in the owner's Research Library, and the
owner's "can_use_research" privilege is checked before a run starts, exactly as
the web panel does it (routes/research_routes.launch_research). A caller only
ever sees its owner's runs: another user's run reads as 404, the same answer
as a run that does not exist.

A token scoped only "research" reaches /api/v1/research and nothing else
(app.py, via core.middleware.research_token_fenced), like the "ext" token.

The MCP bridge for agents (integrations/mcp/odysseus_research_mcp.py) and the
docs with curl examples (docs/deep-research-api.md) use these routes.
"""

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Optional, Union

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from src.auth_helpers import require_privilege, require_user

RESEARCH_SCOPE = "research"
PATH_PREFIX = "/api/v1/research"
MAX_QUERY = 4000
MAX_WAIT_S = 300
POLL_S = 2.0
RUN_ID_RE = re.compile(r"^[a-zA-Z0-9-]{1,128}$")
FINISHED = ("done", "error", "cancelled")


def research_caller(request: Request, *, starting: bool = False) -> str:
    """The user a /api/v1/research call acts for.

    A bearer token needs the "research" scope and acts as its owner, who must
    still exist (a token outliving its user gets nothing). Starting a run also
    needs the owner's can_use_research privilege. A browser session goes
    through the usual require_user / require_privilege gates.
    """
    if getattr(request.state, "api_token", False):
        if RESEARCH_SCOPE not in (getattr(request.state, "api_token_scopes", None) or []):
            raise HTTPException(403, f"API token missing required scope: {RESEARCH_SCOPE}")
        owner = (getattr(request.state, "api_token_owner", None) or "").strip()
        if not owner:
            raise HTTPException(403, "API token has no owner")
        mgr = getattr(request.app.state, "auth_manager", None)
        if mgr is not None and getattr(mgr, "is_configured", False):
            if owner not in (getattr(mgr, "users", None) or {}):
                raise HTTPException(403, "API token owner no longer exists")
            if starting:
                try:
                    privs = mgr.get_privileges(owner) or {}
                except Exception:
                    privs = {}
                if isinstance(privs, dict) and not privs.get("can_use_research", True):
                    raise HTTPException(403, "Your account is not allowed to use research.")
        return owner
    if starting:
        return require_privilege(request, "can_use_research")
    return require_user(request)


class StartRequest(BaseModel):
    query: str = Field(..., max_length=MAX_QUERY)
    # 1..20 research rounds, or "auto": the researcher decides when it has
    # enough (still capped at 20).
    rounds: Union[int, str] = "auto"
    model: Optional[str] = Field(None, max_length=200)
    endpoint_id: Optional[str] = Field(None, max_length=100)
    max_time: int = Field(default=300, ge=60, le=1800)


def _rounds(value) -> int:
    """0 for auto, else 1..20."""
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("", "auto"):
            return 0
        if not v.isdigit():
            raise HTTPException(422, 'rounds must be 1 to 20 or "auto"')
        value = int(v)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 20:
        raise HTTPException(422, 'rounds must be 1 to 20 or "auto"')
    return value


def tools_schema() -> list:
    """The OpenAI tools (function calling) definitions. Each one maps to a
    route above; see ROUTES for the method and path."""
    run_id = {"type": "string", "description": "The research id deep_research_start returned (rp-...)."}
    return [
        {"type": "function", "function": {
            "name": "deep_research_start",
            "description": ("Start an Odysseus deep research job: it searches the web over several rounds, "
                            "reads the sources and writes a cited markdown report. Takes minutes. Returns an id; "
                            "then call deep_research_report with wait_seconds to get the report."),
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string", "description": "The research question, as specific as possible."},
                "rounds": {"description": 'Research rounds, 1 to 20, or "auto" (default) to stop when the answer is covered.',
                           "anyOf": [{"type": "integer", "minimum": 1, "maximum": 20},
                                     {"type": "string", "enum": ["auto"]}]},
                "model": {"type": "string", "description": "Optional model name; default is the owner's research model."},
            }, "required": ["query"]},
        }},
        {"type": "function", "function": {
            "name": "deep_research_status",
            "description": "Status of a deep research job: running, done, error or cancelled, with progress.",
            "parameters": {"type": "object", "properties": {"id": run_id}, "required": ["id"]},
        }},
        {"type": "function", "function": {
            "name": "deep_research_report",
            "description": ("The finished report (markdown) and its sources. With wait_seconds, waits up to that "
                            "long for a running job first; if it is still running, returns its status instead."),
            "parameters": {"type": "object", "properties": {
                "id": run_id,
                "format": {"type": "string", "enum": ["json", "markdown"],
                           "description": "json (default): report plus sources; markdown: the report text only."},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_S,
                                 "description": "Seconds to wait for a running job (0 to 300)."},
            }, "required": ["id"]},
        }},
        {"type": "function", "function": {
            "name": "deep_research_list",
            "description": "The caller's deep research jobs, newest first.",
            "parameters": {"type": "object", "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "status": {"type": "string", "enum": ["running", "done", "error", "cancelled"]},
            }},
        }},
        {"type": "function", "function": {
            "name": "deep_research_cancel",
            "description": "Stop a running deep research job.",
            "parameters": {"type": "object", "properties": {"id": run_id}, "required": ["id"]},
        }},
    ]


# How a tool call becomes an HTTP call, for generic executors.
ROUTES = {
    "deep_research_start": {"method": "POST", "path": PATH_PREFIX, "body": ["query", "rounds", "model"]},
    "deep_research_status": {"method": "GET", "path": PATH_PREFIX + "/{id}"},
    "deep_research_report": {"method": "GET", "path": PATH_PREFIX + "/{id}/report",
                             "query": {"format": "format", "wait_seconds": "wait"}},
    "deep_research_list": {"method": "GET", "path": PATH_PREFIX, "query": {"limit": "limit", "status": "status"}},
    "deep_research_cancel": {"method": "POST", "path": PATH_PREFIX + "/{id}/cancel"},
}


def setup_research_api_routes(research_handler, data_dir: Optional[str] = None) -> APIRouter:
    router = APIRouter(prefix=PATH_PREFIX, tags=["research-api"])

    def _dir() -> Path:
        if data_dir:
            return Path(data_dir)
        from src.constants import DEEP_RESEARCH_DIR
        return Path(DEEP_RESEARCH_DIR)

    def _disk(run_id: str) -> Optional[dict]:
        p = _dir() / f"{run_id}.json"
        if not p.is_file():
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        return d if isinstance(d, dict) else None

    def _load(run_id: str, owner: str) -> dict:
        """The run `run_id` if `owner` owns it, as a plain dict; 404 otherwise
        (also for another user's run, so its existence is not revealed).
        A finished run is read from disk, which has the sources."""
        if not RUN_ID_RE.fullmatch(run_id or ""):
            raise HTTPException(404, "Research not found")
        entry = research_handler._active_tasks.get(run_id)
        disk = _disk(run_id)
        if entry is not None:
            if (entry.get("owner") or "") != owner:
                raise HTTPException(404, "Research not found")
            status = entry.get("status") or "running"
            if status == "done" and disk and (disk.get("owner") or "") == owner:
                return dict(disk, _progress=entry.get("progress") or {})
            out = {
                "query": entry.get("query", ""),
                "status": status,
                "started_at": entry.get("started_at", 0),
                "category": entry.get("category"),
                "_progress": entry.get("progress") or {},
            }
            if status == "error":
                out["error"] = str(entry.get("result") or "")[:2000]
            elif status == "done":
                out["result"] = entry.get("result") or ""
                out["sources"] = research_handler.get_sources(run_id) or []
            return out
        if disk is None or (disk.get("owner") or "") != owner:
            raise HTTPException(404, "Research not found")
        return disk

    def _status_view(run_id: str, d: dict) -> dict:
        started = d.get("started_at") or 0
        completed = d.get("completed_at") or 0
        status = d.get("status") or "done"
        out = {
            "id": run_id,
            "status": status,
            "query": d.get("query", ""),
            "started_at": started,
            "completed_at": completed or None,
            "elapsed_s": round(((completed or time.time()) - started), 1) if started else None,
            "progress": d.get("_progress") or {},
            "source_count": len(d.get("sources") or []),
        }
        if d.get("error"):
            out["error"] = d["error"]
        return out

    @router.get("/tools.json")
    async def tools(request: Request):
        research_caller(request)
        return {"tools": tools_schema(), "routes": ROUTES, "auth": "Authorization: Bearer <ody_ token with the research scope>"}

    @router.post("")
    async def start(body: StartRequest, request: Request):
        owner = research_caller(request, starting=True)
        query = (body.query or "").strip()
        if not query:
            raise HTTPException(422, "query is required")
        rounds = _rounds(body.rounds)
        from routes.research_routes import launch_research
        started = await launch_research(
            research_handler, owner,
            query=query,
            max_rounds=rounds,
            endpoint_id=(body.endpoint_id or "").strip() or None,
            model=(body.model or "").strip() or None,
            max_time=body.max_time,
        )
        run_id = started["session_id"]
        return {
            "id": run_id,
            "status": "running",
            "query": query,
            "rounds": rounds or "auto",
            "model": started.get("model") or "",
            "status_url": f"{PATH_PREFIX}/{run_id}",
            "report_url": f"{PATH_PREFIX}/{run_id}/report",
        }

    @router.get("")
    async def list_runs(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        status: Optional[str] = Query(None),
    ):
        owner = research_caller(request)
        items = {}
        d = _dir()
        if d.is_dir():
            for p in d.glob("*.json"):
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(data, dict) or (data.get("owner") or "") != owner:
                    continue
                items[p.stem] = _status_view(p.stem, data)
        for run_id, entry in list(research_handler._active_tasks.items()):
            if (entry.get("owner") or "") != owner or run_id in items:
                continue
            try:
                items[run_id] = _status_view(run_id, _load(run_id, owner))
            except HTTPException:
                continue
        rows = list(items.values())
        for r in rows:
            r.pop("progress", None)
        if status:
            rows = [r for r in rows if r["status"] == status]
        rows.sort(key=lambda r: r.get("started_at") or 0, reverse=True)
        return {"research": rows[:limit], "total": len(rows)}

    @router.get("/{run_id}")
    async def status(run_id: str, request: Request):
        owner = research_caller(request)
        return _status_view(run_id, _load(run_id, owner))

    @router.get("/{run_id}/report")
    async def report(
        run_id: str,
        request: Request,
        format: str = Query("json", pattern="^(json|markdown|md)$"),
        wait: int = Query(0, ge=0, le=MAX_WAIT_S),
    ):
        owner = research_caller(request)
        d = _load(run_id, owner)
        deadline = time.monotonic() + wait
        while (d.get("status") or "done") not in FINISHED and time.monotonic() < deadline:
            await asyncio.sleep(min(POLL_S, max(0.0, deadline - time.monotonic())))
            d = _load(run_id, owner)
        state = d.get("status") or "done"
        if state != "done":
            # Still running, failed or cancelled: say so; 202 while it runs.
            return JSONResponse(status_code=202 if state == "running" else 200,
                                content={**_status_view(run_id, d), "report": None})
        text = d.get("result") or ""
        if format in ("markdown", "md"):
            return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")
        view = _status_view(run_id, d)
        view.pop("progress", None)
        return {
            **view,
            "report": text,
            "sources": [{"url": s.get("url", ""), "title": s.get("title", "")}
                        for s in (d.get("sources") or []) if isinstance(s, dict)],
            "stats": d.get("stats") or {},
            "category": d.get("category") or "",
        }

    @router.post("/{run_id}/cancel")
    async def cancel(run_id: str, request: Request):
        owner = research_caller(request)
        d = _load(run_id, owner)
        cancelled = False
        if (d.get("status") or "") == "running":
            cancelled = bool(research_handler.cancel_research(run_id))
        return {"id": run_id, "cancelled": cancelled}

    return router
