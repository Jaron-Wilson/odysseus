# Deep research API (for LLMs, agents and scripts)

Odysseus deep research is callable by any program or LLM agent, not only from the web panel. A run started here is
the same run the panel starts: it uses your research model, it is saved under your user and it shows in your
Research Library.

- `POST /api/v1/research` starts a run.
- `GET  /api/v1/research/{id}` is its status and progress.
- `GET  /api/v1/research/{id}/report` is the report: JSON with sources (default) or markdown; `?wait=N` waits up to
  N seconds (at most 300) for a running job.
- `GET  /api/v1/research` lists your runs, newest first (`?limit=`, `?status=running|done|error|cancelled`).
- `POST /api/v1/research/{id}/cancel` stops a running job.
- `GET  /api/v1/research/tools.json` is the OpenAI tools (function calling) schema for all of the above.

Code: `routes/research_api_routes.py`. MCP server: `integrations/mcp/odysseus_research_mcp.py`.

```mermaid
flowchart TB
    A[LLM agent or script] -->|MCP tools or OpenAI tool calls| B[odysseus_research_mcp.py or your tool executor]
    B -->|Bearer ody_ token, research scope| C[/api/v1/research/]
    C -->|acts as the token owner| D[launch_research: owner's model and privileges]
    D --> E[ResearchHandler background job]
    E --> F[(data/deep_research/rp-id.json, owner stamped)]
    C -->|status, report, list, cancel: owner's runs only| F
```

## 1. Make a token

Settings > System > API Tokens: name it (for example `research-agent`) and put `research` in the scopes box. Copy the
`ody_...` token; it is shown once. Or from a signed-in admin browser session:

```bash
curl -X POST http://localhost:7000/api/tokens -b cookies.txt \
  -F name=research-agent -F profile=deep_research
```

The token acts **as you** (the admin who made it):

- Starting a run checks your `can_use_research` privilege, as the panel does.
- Runs use your models (your Research model, then Utility, then Default, then Chat), never another user's.
- It sees only your runs. Another user's run answers 404, the same as a run that does not exist.
- A token with only the `research` scope reaches `/api/v1/research` and nothing else. Add other scopes only when the
  same integration needs them.
- If you delete the user, the token stops working.

## 2. curl

```bash
export ODYSSEUS_URL=http://localhost:7000
export ODYSSEUS_API_TOKEN=ody_...

# start: rounds 1 to 20, or "auto" (default; still capped at 20); model is optional
curl -s -X POST "$ODYSSEUS_URL/api/v1/research" \
  -H "Authorization: Bearer $ODYSSEUS_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"query": "How do solid state batteries compare to LFP for home storage in 2026?", "rounds": "auto"}'
# {"id": "rp-3f9c0a1b2c3d", "status": "running", "rounds": "auto", "model": "...", "status_url": ..., "report_url": ...}

# status and progress
curl -s -H "Authorization: Bearer $ODYSSEUS_API_TOKEN" "$ODYSSEUS_URL/api/v1/research/rp-3f9c0a1b2c3d"

# the report, waiting up to 5 minutes; 202 with "report": null while it is still running
curl -s -H "Authorization: Bearer $ODYSSEUS_API_TOKEN" \
  "$ODYSSEUS_URL/api/v1/research/rp-3f9c0a1b2c3d/report?wait=300"
# {"id": ..., "status": "done", "report": "# ...markdown...", "sources": [{"url": ..., "title": ...}], "stats": {...}}

# just the markdown
curl -s -H "Authorization: Bearer $ODYSSEUS_API_TOKEN" \
  "$ODYSSEUS_URL/api/v1/research/rp-3f9c0a1b2c3d/report?format=markdown" > report.md

# list and cancel
curl -s -H "Authorization: Bearer $ODYSSEUS_API_TOKEN" "$ODYSSEUS_URL/api/v1/research?status=running"
curl -s -X POST -H "Authorization: Bearer $ODYSSEUS_API_TOKEN" "$ODYSSEUS_URL/api/v1/research/rp-3f9c0a1b2c3d/cancel"
```

Start also takes `endpoint_id` (one of your model endpoints) and `max_time` (the research time budget in seconds, 60 to 1800, default 300).

Status values: `running`, `done`, `error` (with `error`), `cancelled`. A run takes minutes; poll the status every 10 to
30 seconds, or make one report call with `wait`.

## 3. OpenAI tools (function calling)

`GET /api/v1/research/tools.json` returns:

- `tools`: an array you can pass straight as `tools` to any OpenAI-compatible chat API
  (`deep_research_start`, `deep_research_status`, `deep_research_report`, `deep_research_list`,
  `deep_research_cancel`);
- `routes`: how each tool call maps to the HTTP call above (method, path with `{id}`, and which arguments go in the
  body or the query string; `wait_seconds` is sent as `wait`).

```python
import os, requests
base, tok = os.environ["ODYSSEUS_URL"], os.environ["ODYSSEUS_API_TOKEN"]
spec = requests.get(f"{base}/api/v1/research/tools.json", headers={"Authorization": f"Bearer {tok}"}).json()
tools = spec["tools"]          # give these to your model
# when the model calls one:
def run(name, args):
    r = spec["routes"][name]
    path = r["path"].replace("{id}", args.get("id", ""))
    params = {q: args[a] for a, q in r.get("query", {}).items() if a in args}
    body = {k: args[k] for k in r.get("body", []) if k in args} or None
    return requests.request(r["method"], base + path, params=params, json=body,
                            headers={"Authorization": f"Bearer {tok}"}, timeout=360).json()
```

## 4. MCP (Claude Code, Claude Desktop, OpenCode, Codex, Cursor...)

`integrations/mcp/odysseus_research_mcp.py` is a stdio MCP server, Python standard library only, so it runs from a
copy of that one file on any machine that can reach Odysseus. Its tools: `deep_research_start`,
`deep_research_status`, `deep_research_report` (with `wait_seconds` up to 1800, polled in 2 minute steps; markdown
with a source list, or `format: json`), `deep_research_list`, `deep_research_cancel`.

Claude Code:

```bash
claude mcp add odysseus-research \
  -e ODYSSEUS_URL=http://localhost:7000 -e ODYSSEUS_API_TOKEN=ody_... \
  -- python3 /path/to/odysseus/integrations/mcp/odysseus_research_mcp.py
```

Any client that takes an `mcpServers` JSON (Claude Desktop, Cursor):

```json
{
  "mcpServers": {
    "odysseus-research": {
      "command": "python3",
      "args": ["/path/to/odysseus/integrations/mcp/odysseus_research_mcp.py"],
      "env": { "ODYSSEUS_URL": "http://localhost:7000", "ODYSSEUS_API_TOKEN": "ody_..." }
    }
  }
}
```

OpenCode (`~/.config/opencode/opencode.json`):

```json
{
  "mcp": {
    "odysseus-research": {
      "type": "local",
      "command": ["python3", "/path/to/odysseus/integrations/mcp/odysseus_research_mcp.py"],
      "environment": { "ODYSSEUS_URL": "http://localhost:7000", "ODYSSEUS_API_TOKEN": "{env:ODYSSEUS_RESEARCH_TOKEN}" }
    }
  }
}
```

A typical agent turn: `deep_research_start` with the question, then `deep_research_report` with `wait_seconds: 900`.
Long waits can hit a client's own MCP tool timeout (Claude Code: `MCP_TOOL_TIMEOUT`); a shorter wait and a second
call works too.

## Not in the /v1 gateway (yet)

The OpenAI-compatible gateway (`/v1/chat/completions`, docs/openai-gateway.md) passes tool calls through to the caller;
it does not run tools itself. Running deep research as a server-side tool there would mean a tool loop inside the
gateway (intercept the model's `deep_research_*` calls, run them, feed the results back, across streaming and every
provider translation), so it is left as a follow-up. Until then a gateway client adds the tools from `tools.json` to
its own request and runs them with the same token (give it both the `chat` and `research` scopes).
