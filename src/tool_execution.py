"""
tool_execution.py

Tool dispatcher and result formatter for the agent loop.
Routes tool blocks to MCP servers or native implementations.

Extracted from agent_tools.py.
"""

import asyncio
import collections
import json
import logging
import os
import pathlib
import re
import sys
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple



from src.tool_security import is_public_blocked_tool, owner_is_admin_or_single_user
from src.tool_policy import ToolPolicy
from src.constants import MAX_OUTPUT_CHARS, MAX_READ_CHARS, MAX_DIFF_LINES, DATA_DIR
from src.tool_utils import _truncate, get_mcp_manager

# Persistent working directory for agent subprocesses.
# Resolves to <repo_root>/data, which is the bind-mounted volume in Docker
# (/app/data) and the local data directory for manual installs.
# Using this as cwd and HOME prevents the agent from silently creating files
# in ephemeral container layers that are lost on the next rebuild.
_AGENT_WORKDIR = DATA_DIR



# ---------------------------------------------------------------------------
# Path confinement for read_file / write_file
# ---------------------------------------------------------------------------
# read_file + write_file are admin-only tools, but the path the agent
# supplies is model-controlled. Prompt-injection in an admin's chat can
# weaponise "read /etc/shadow" or "write ~/.ssh/authorized_keys" without
# the admin noticing.
#
# Policy:
#   1. Sensitive-subpath deny list — checked FIRST. Blocks .ssh,
#      .gnupg, shell rc files, token/env files even if the root above
#      them is on the allowlist.
#   2. Allowlist — only the directories the agent legitimately needs
#      (project data/, system tmp). $HOME is NOT on the default list.
#   3. Opt-in extra roots — admin can add broader roots via the
#      "tool_path_extra_roots" setting (list of path strings).
# ---------------------------------------------------------------------------

_SENSITIVE_BASENAMES: set[str] = {
    ".ssh", ".gnupg", ".gitconfig",
    ".bashrc", ".bash_profile", ".bash_logout",
    ".zshrc", ".zprofile", ".zshenv",
    ".profile", ".tcshrc", ".cshrc",
    ".env", ".netrc",
}

_SENSITIVE_FILE_PATTERNS: tuple[str, ...] = (
    "authorized_keys", "id_rsa", "id_ed25519", "id_ecdsa",
    "known_hosts",
)

# Case-folded views used for matching. On a case-insensitive filesystem
# (Windows, default macOS) ".SSH/AUTHORIZED_KEYS" and ".env" resolve to the
# same protected files as their lowercase forms, so the deny-list has to fold
# case before comparing. casefold (not os.path.normcase) because normcase is a
# no-op on POSIX, which is exactly where the macOS read-exfil path lives.
_SENSITIVE_BASENAMES_CF: frozenset = frozenset(b.casefold() for b in _SENSITIVE_BASENAMES)
_SENSITIVE_FILE_PATTERNS_CF: frozenset = frozenset(p.casefold() for p in _SENSITIVE_FILE_PATTERNS)


def _is_sensitive_path(resolved: str) -> bool:
    """Return True if *resolved* falls under a sensitive directory or
    matches a sensitive filename — regardless of what root it sits under.

    Matching is case-insensitive: on Windows / default macOS a case-variant
    name (``.SSH``, ``AUTHORIZED_KEYS``, ``Id_Rsa``) points at the same file as
    the lowercase form, so a case-sensitive check would let it slip past the
    deny-list in every file tool that relies on it.
    """
    parts = [p.casefold() for p in resolved.split(os.sep)]
    filename = parts[-1] if parts else ""

    # Check if any path component is a sensitive directory.
    for part in parts:
        if part in _SENSITIVE_BASENAMES_CF:
            return True

    # Check filename against known sensitive files.
    return filename in _SENSITIVE_FILE_PATTERNS_CF


def _tool_path_roots() -> list[str]:
    """Return the list of directory roots that read_file / write_file
    may touch. Default: project data/ + system temp dirs. Extra roots
    are loaded from the ``tool_path_extra_roots`` setting.
    """
    roots: list[str] = []

    # Project data directory — the agent's primary workspace.
    from src.constants import DATA_DIR
    roots.append(DATA_DIR)

    # /tmp (and its macOS realpath /private/tmp).
    roots.append("/tmp")
    try:
        private_tmp = os.path.realpath("/tmp")
        if private_tmp != "/tmp":
            roots.append(private_tmp)
    except OSError:
        pass

    # $TMPDIR — per-user temp root on macOS (e.g. /var/folders/.../T/).
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir:
        roots.append(tmpdir)

    # Opt-in extra roots from settings.
    try:
        from src.settings import get_setting
        extra = get_setting("tool_path_extra_roots")
        if isinstance(extra, list):
            roots.extend(str(r) for r in extra if r)
    except Exception:
        pass

    # Deduplicate; resolve symlinks so containment is unambiguous.
    seen: set[str] = set()
    out: list[str] = []
    for r in roots:
        try:
            real = os.path.realpath(r)
        except OSError:
            continue
        if real in seen:
            continue
        seen.add(real)
        out.append(real)
    return out


def _resolve_tool_path(raw_path: str) -> str:
    """Resolve and confine a model-supplied path.

    Order of checks:
      1. Non-empty path.
      2. Sensitive-subpath deny list (blocks .ssh, .gnupg, etc.
         even when the root is on the allowlist).
      3. Allowlist containment (must land under one of the roots).

    Returns the realpath on success. Raises ValueError on rejection.
    Symlinks are resolved before comparison.
    """
    if raw_path is None or not str(raw_path).strip():
        raise ValueError("path is required")
    expanded = os.path.expanduser(str(raw_path).strip())
    resolved = os.path.realpath(expanded)

    if _is_sensitive_path(resolved):
        raise ValueError(
            f"path '{raw_path}' is inside a sensitive directory "
            f"(e.g. .ssh, .gnupg) or matches a sensitive filename"
        )

    for root in _tool_path_roots():
        if resolved == root:
            return resolved
        try:
            common = os.path.commonpath([resolved, root])
        except ValueError:
            continue
        if common == root:
            return resolved
    raise ValueError(
        f"path '{raw_path}' is outside the allowed roots"
    )


def _resolve_tool_path_in_workspace(workspace: str, raw_path: str) -> str:
    """Confine a model-supplied path to the active workspace.

    Layered on top of upstream's path policy: the workspace is the allowed
    root (relative paths resolve under it; paths that escape it are rejected),
    and the sensitive-file deny list (.ssh, .gnupg, id_rsa, …) still applies
    inside it. When no workspace is set, callers use _resolve_tool_path (the
    default data/tmp allowlist) instead.
    """
    if raw_path is None or not str(raw_path).strip():
        raise ValueError("path is required")
    base = os.path.realpath(workspace)
    expanded = os.path.expanduser(str(raw_path).strip())
    candidate = expanded if os.path.isabs(expanded) else os.path.join(base, expanded)
    resolved = os.path.realpath(candidate)
    if _is_sensitive_path(resolved):
        raise ValueError(
            f"path '{raw_path}' is inside a sensitive directory "
            f"(e.g. .ssh, .gnupg) or matches a sensitive filename"
        )
    if resolved != base:
        # normcase so containment holds on case-insensitive filesystems
        # (Windows, default macOS): it lowercases on Windows and is a no-op on
        # POSIX. commonpath raises ValueError across Windows drives (C: vs D:)
        # or mixed abs/rel — both mean "outside", so the except rejects them.
        nbase = os.path.normcase(base)
        try:
            if os.path.commonpath([os.path.normcase(resolved), nbase]) != nbase:
                raise ValueError
        except ValueError:
            raise ValueError(f"path '{raw_path}' is outside the workspace ({workspace})")
    return resolved



def get_mcp_manager():
    from src import agent_tools
    return agent_tools.get_mcp_manager()




def _resolve_search_root(raw_path: str) -> str:
    """Resolve + confine a code-nav path (grep/glob/ls).

    An empty path defaults to the agent's primary root (project data dir) and a
    supplied path is confined by the global allowlist + sensitive-file policy.
    """
    raw = (raw_path or "").strip()
    if not raw:
        roots = _tool_path_roots()
        return roots[0] if roots else os.path.realpath(".")
    return _resolve_tool_path(raw)

logger = logging.getLogger(__name__)


_ADMIN_TOOLS = {
    "app_api",
    "github_read",
    "opencode_chat",
    "manage_endpoints",
    "manage_mcp",
    "manage_webhooks",
    "manage_tokens",
    "manage_settings",
    "download_model",
    "serve_model",
    "serve_preset",
    "stop_served_model",
    "cancel_download",
}


def _owner_is_admin(owner: Optional[str]) -> bool:
    """Mirror route-level admin behavior for agent tool execution."""
    return owner_is_admin_or_single_user(owner)

# ---------------------------------------------------------------------------
# MCP-backed tool helpers
# ---------------------------------------------------------------------------

# Map legacy tool names -> (MCP server_id, MCP tool_name)
_MCP_TOOL_MAP = {
    "bash":           ("bash",       "bash"),
    "python":         ("python",     "python"),
    "read_file":      ("filesystem", "read_file"),
    "write_file":     ("filesystem", "write_file"),
    "web_search":     ("web_search", "web_search"),
    "web_fetch":      ("web_fetch",  "web_fetch"),
    "generate_image": ("image_gen",  "generate_image"),
}


def _parse_generate_image(content: str) -> Dict:
    lines = content.strip().split("\n")
    args = {"prompt": lines[0].strip() if lines else ""}
    for i, key in enumerate(["model", "size", "quality"], 1):
        if len(lines) > i and lines[i].strip():
            args[key] = lines[i].strip()
    return args


def _parse_manage_memory(content: str) -> Dict:
    lines = content.strip().split("\n")
    action = lines[0].strip().lower() if lines else ""
    args = {"action": action}
    if action == "add":
        args["text"] = lines[1].strip() if len(lines) > 1 else ""
        if len(lines) > 2 and lines[2].strip():
            args["category"] = lines[2].strip().lower()
    elif action == "edit":
        args["memory_id"] = lines[1].strip() if len(lines) > 1 else ""
        args["text"] = lines[2].strip() if len(lines) > 2 else ""
    elif action == "delete":
        args["memory_id"] = lines[1].strip() if len(lines) > 1 else ""
    elif action == "search":
        args["text"] = lines[1].strip() if len(lines) > 1 else ""
    elif action == "list":
        if len(lines) > 1 and lines[1].strip():
            args["category"] = lines[1].strip().lower()
    return args


def _parse_write_file(content: str) -> Dict:
    lines = content.split("\n", 1)
    return {"path": lines[0].strip(), "content": lines[1] if len(lines) > 1 else ""}


_MCP_ARG_PARSERS: Dict[str, Callable[[str], Dict[str, str]]] = {
    "bash":           lambda c: {"command": c},
    "python":         lambda c: {"code": c},
    "web_search":     lambda c: {"query": c.split("\n")[0].strip()},
    "web_fetch":      lambda c: {"url": c.split("\n")[0].strip()},
    "read_file":      lambda c: {"path": c.split("\n")[0].strip()},
    "write_file":     _parse_write_file,
    "generate_image": _parse_generate_image,
    "manage_memory":  _parse_manage_memory,
}


def _build_mcp_args(tool: str, content: str) -> Dict:
    """Convert fenced-block text content to structured MCP arguments."""
    parser = _MCP_ARG_PARSERS.get(tool)
    return parser(content) if parser else {}


async def _call_mcp_tool(
    tool: str,
    content: str,
    progress_cb: Optional[Callable[[Dict], Awaitable[None]]] = None,
) -> Dict:
    """Route a legacy tool call through the MCP manager, with direct fallbacks."""
    mcp = get_mcp_manager()
    if not mcp:
        return await _direct_fallback(tool, content, progress_cb=progress_cb) or {"error": f"MCP manager not available for tool '{tool}'", "exit_code": 1}

    server_id, tool_name = _MCP_TOOL_MAP[tool]
    qualified = f"mcp__{server_id}__{tool_name}"
    args = _build_mcp_args(tool, content)
    result = await mcp.call_tool(qualified, args)

    # If MCP server not connected, try direct fallback
    if isinstance(result, dict) and result.get("exit_code") == 1 and "not connected" in result.get("error", ""):
        fallback = await _direct_fallback(tool, content, progress_cb=progress_cb)
        if fallback:
            return fallback

    # generate_image runs as a text-only MCP tool, so the saved image URL never
    # reaches the agent loop's structured forwarding (which renders the image via
    # buildImageBubble on result["image_url"]). Lift it out of the tool's stdout so
    # the image renders deterministically — no dependence on the model echoing the
    # URL into its prose (which it mangles/hallucinates).
    if tool == "generate_image":
        _promote_image_fields(result)

    return result


def _promote_image_fields(result: Dict) -> None:
    """Lift the image URL (+ prompt/model/size) from a successful generate_image MCP
    text result into structured fields the agent loop already forwards to
    buildImageBubble. Only acts on a dict result with exit_code 0; matches the
    generated-image URL by pattern (absolute or relative) so it's robust to the
    result's wording."""
    if not isinstance(result, dict) or result.get("exit_code") != 0:
        return
    out = result.get("stdout") or ""
    m = re.search(r'(?:https?://[^\s)\]]+)?/api/generated-image/[A-Za-z0-9._-]+', out)
    if not m:
        return
    result["image_url"] = m.group(0).strip()
    for field, pat in (
        ("image_prompt", r'^Generated image for:\s*(.+)$'),
        ("image_model", r'^model:\s*(.+)$'),
        ("image_size", r'^size:\s*(.+)$'),
    ):
        fm = re.search(pat, out, re.M)
        if fm:
            result[field] = fm.group(1).strip()


_BG_MARKERS = {"#!bg", "#bg", "# bg", "#background", "# background", "@background", "# @background"}
_SERVICE_MARKERS = {"#!service", "#service", "# service", "#!hosting", "#hosting", "# hosting", "@service", "#!server", "#server"}


def _split_bg_marker(content: str):
    """If the bash content's first non-empty line is a background marker
    (e.g. `#!bg`), return (True, command_without_marker); else (False, content)."""
    lines = content.split("\n")
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].strip().lower() in _BG_MARKERS:
        del lines[i]
        return True, "\n".join(lines).strip()
    return False, content


def _split_service_marker(content: str):
    """If the bash content's first non-empty line is a service marker
    (e.g. `#!service`), return (True, command_without_marker); else (False, content)."""
    lines = content.split("\n")
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].strip().lower() in _SERVICE_MARKERS:
        del lines[i]
        return True, "\n".join(lines).strip()
    return False, content


async def _direct_fallback(
    tool: str,
    content: str,
    progress_cb: Optional[Callable[[Dict], Awaitable[None]]] = None,
    workspace: Optional[str] = None,
) -> Optional[Dict]:
    _subproc_env = {
        **os.environ,
        "TERM": "xterm-256color",
        "COLUMNS": "120",
        "LINES": "40",
        "HOME": _AGENT_WORKDIR,
    }

    try:
        ctx = {
            "progress_cb": progress_cb,
            "workspace": workspace,
            "subproc_env": _subproc_env,
        }

        from src.agent_tools import TOOL_HANDLERS
        if tool in TOOL_HANDLERS:
            return await TOOL_HANDLERS[tool](content, ctx)

    except Exception as e:
        return {"error": f"{tool}: {e}", "exit_code": 1}

    return None


async def _document_tool_dispatch(
    tool: str,
    content: str,
    session_id: Optional[str] = None,
    owner: Optional[str] = None,
) -> Optional[Dict]:
    """Route a document tool through TOOL_HANDLERS with the right ctx shape."""
    from src.agent_tools import TOOL_HANDLERS
    ctx = {"session_id": session_id, "owner": owner}
    if tool in TOOL_HANDLERS:
        return await TOOL_HANDLERS[tool](content, ctx)
    return None


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

# The running Odysseus install. The agent's own tools must not change it:
# a feature for Odysseus is built in its copy under ~/odysseus-data/workspaces/
# and delivered as a PR (see the agent prompt). Reading it stays allowed.
import os as _os
_ODYSSEUS_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))


def _live_install_change(tool: str, content: str) -> str:
    """Why this call would change the live install, or "" if it would not."""
    root = _ODYSSEUS_ROOT.rstrip("/")
    home = _os.path.expanduser("~")
    forms = [re.escape(root)]
    if root.startswith(home + "/"):
        forms.append(re.escape("~" + root[len(home):]))
    here = "(?:" + "|".join(forms) + ")(?![\\w.-])"         # not ~/odysseus-data
    text = content or ""
    if tool in ("write_file", "edit_file"):
        target = ""
        try:
            d = json.loads(text)
            if isinstance(d, dict):
                target = str(d.get("path") or d.get("file_path") or d.get("file") or "")
        except Exception:
            target = text.strip().splitlines()[0] if text.strip() else ""
        target = _os.path.abspath(_os.path.expanduser(target.strip().strip("`'\"")))
        if target == root or target.startswith(root + "/"):
            return f"{tool} into the live Odysseus install ({target})"
        return ""
    if tool != "bash":
        return ""
    verbs = r"(?:commit|push|pull|checkout|switch|reset|restore|merge|rebase|stash|apply|am|cherry-pick|clean|rm)"
    if re.search(r"git\s+-C\s+['\"]?" + here + r"['\"]?\s+" + verbs + r"\b", text):
        return "a git change in the live Odysseus install"
    if re.search(r"\bcd\s+['\"]?" + here + r"(?:/[^\s;&|]*)?['\"]?\s*(?:&&|;)[^\n]*?\bgit\s+" + verbs + r"\b", text):
        return "a git change in the live Odysseus install"
    # Redirects and tee into it, sed -i on it, rm/touch in it.
    if re.search(r"(?:>>?|\btee\s+(?:-a\s+)?)\s*['\"]?" + here, text):
        return "a write into the live Odysseus install"
    if re.search(r"\bsed\s+-i\S*\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s+['\"]?" + here, text):
        return "a write into the live Odysseus install"
    if re.search(r"\b(?:rm|touch)\b[^;&|\n]*\s['\"]?" + here, text):
        return "a write into the live Odysseus install"
    # cp / mv / install / rsync: only the destination (the last argument) matters,
    # so copying something OUT of the install is still just reading it.
    for seg in re.split(r"[;&|\n]+", text):
        words = seg.strip().split()
        if len(words) >= 3 and words[0] in ("cp", "mv", "install", "rsync"):
            dest = _os.path.abspath(_os.path.expanduser(words[-1].strip("'\"")))
            if dest == root or dest.startswith(root + "/"):
                return "a write into the live Odysseus install"
    return ""


_CODE_CLI_RE = re.compile(r"(^|[;&|(`\s/'\"])(claude|opencode|agy)(\s|$|['\"])")
_CODE_CLI_ENGINE = {"claude": "claude", "opencode": "opencode", "agy": "antigravity"}


def _native_plans_delegation_tools() -> frozenset:
    from src.native_plans import DELEGATION_TOOLS
    return DELEGATION_TOOLS


def _pending_plan_block(tool: str, content: str, session_id: str) -> str:
    """Why `tool` is refused while this chat has a plan waiting, or ""."""
    from src import native_plans
    pending = native_plans.pending_for_chat(session_id)
    if not pending:
        return ""
    if tool in ("claude_code", "opencode_chat"):
        try:
            a = json.loads(content) if (content or "").strip().startswith("{") else {}
        except (ValueError, TypeError):
            a = {}
        if str((a or {}).get("action") or "").strip().lower() in ("list", "status", "agents", "attach", "bind", "unbind"):
            return ""
    return (f"Not run: your plan \"{pending.get('title')}\" (plan_id {pending['id']}) is waiting for "
            "the user to approve or deny it in the chat. Until they answer, nothing may be handed "
            "to another model, agent or chat, and no other tool may write the plan. End your turn "
            "and wait. If the user asked for changes, call propose_plan again with the revised plan.")


async def _propose_plan(content: str, session_id: Optional[str], owner: Optional[str]) -> Tuple[str, Dict]:
    """The propose_plan tool: save the model's own plan as a Plans document,
    pending the user's answer in this chat (src/native_plans.py)."""
    from src import native_plans, plans
    raw = (content or "").strip()
    try:
        args = json.loads(raw) if raw.startswith("{") else {}
    except (ValueError, TypeError):
        args = {}
    if not isinstance(args, dict):
        args = {}
    if not args and raw:
        # Bare Markdown: the first heading (or line) is the title.
        first = raw.splitlines()[0].lstrip("# ").strip()
        args = {"title": first, "plan": raw}
    title = str(args.get("title") or "").strip()
    body = str(args.get("plan") or args.get("markdown") or args.get("content") or "").strip()
    if not title or not body:
        return "propose_plan: invalid", {
            "error": ("propose_plan needs a `title` and a `plan` (the plan as Markdown: steps as a "
                      "`- [ ]` checklist, files or areas affected, risks, and what runs once it is "
                      "approved)."),
            "exit_code": 1}
    try:
        entry = native_plans.propose(
            owner, session_id or "", title, body,
            engine=str(args.get("engine") or ""), cwd=str(args.get("cwd") or ""),
            revises=str(args.get("revises") or ""))
    except plans.PlanError as e:
        return "propose_plan: failed", {"error": f"propose_plan: {e.message}", "exit_code": 1}
    view = native_plans.view(entry)
    desc = f"propose_plan: {view['title']}"
    rev = f" (revision {view['revision']})" if view["revision"] > 1 else ""
    result = {
        "native_plan": {k: view[k] for k in ("id", "title", "name", "status", "revision")},
        "output": (f"Plan \"{view['title']}\"{rev} saved to Plans as \"{view['name']}\" (plan_id "
                   f"{view['id']}) and shown in the chat with Approve, Deny and Edit. Your turn ends "
                   "here: the user's answer comes back as the next message. Do not start the work."),
        "exit_code": 0,
    }
    # Auto mode (src/auto_mode.py): the safety check may approve the plan in
    # the user's place. It is approved now, the card shows it approved, and
    # the work starts in a turn of its own once this one ends, as after the
    # user's Approve click. Otherwise (ask, block, Ask mode) the card waits.
    from src import auto_mode
    d = await auto_mode.check(
        "native_plan", "propose_plan",
        {"title": view["title"], "plan": body[:4000], "cwd": str(args.get("cwd") or ""),
         "engine": str(args.get("engine") or "")},
        owner=owner, session_id=session_id, action=f"Approve plan \"{view['title']}\"",
        meta={"read_only": False, "about": "Approves the plan; the assistant then carries it out."})
    if d is not None and d.verdict == "allow" and session_id:
        try:
            approved = native_plans.approve(view["id"], owner or "")
        except native_plans.Refused as r:
            approved = None
            logger.info("auto mode could not approve plan %s: %s", view["id"], r.message)
        if approved is not None:
            sid = session_id

            def _start(e=approved):
                from src.screen_control_resume import start_turn
                start_turn(sid, native_plans.approved_prompt(e), note_source="native_plan_approved",
                           reply_source="native_plan_approved_reply")
            auto_mode.after_turn(sid, _start)
            result["native_plan"]["status"] = "approved"
            result["output"] = (f"Plan \"{view['title']}\" (plan_id {view['id']}) was approved by auto mode "
                                f"({d.reason}). Your turn ends here: the work starts by itself in a new turn "
                                "right after this one. Do not start it now.")
    elif d is not None:
        result["auto_mode"] = [d.note()]
    logger.info("Tool executed: %s (%s)", desc, view["id"])
    return desc, result


async def execute_tool_block(
    block: Any,
    session_id: Optional[str] = None,
    disabled_tools: Optional[set] = None,
    owner: Optional[str] = None,
    progress_cb: Optional[Callable[[Dict], Awaitable[None]]] = None,
    workspace: Optional[str] = None,
    tool_policy: Optional[Any] = None,
) -> Tuple[str, Dict]:
    """Execute a single tool block. Returns (description, result_dict).

    What auto mode decided for this call on the way (src/auto_mode.py) comes
    back in the result's "auto_mode" list, for the note on the chat step.
    """
    from src import auto_mode
    token = auto_mode.start_notes()
    try:
        desc, result = await _execute_tool_block(
            block, session_id=session_id, disabled_tools=disabled_tools, owner=owner,
            progress_cb=progress_cb, workspace=workspace, tool_policy=tool_policy)
    finally:
        notes = auto_mode.end_notes(token)
    if notes and isinstance(result, dict):
        seen = list(result.get("auto_mode") or [])
        result["auto_mode"] = seen + [n for n in notes if n not in seen]
    return desc, result


async def _execute_tool_block(
    block: Any,
    session_id: Optional[str] = None,
    disabled_tools: Optional[set] = None,
    owner: Optional[str] = None,
    progress_cb: Optional[Callable[[Dict], Awaitable[None]]] = None,
    workspace: Optional[str] = None,
    tool_policy: Optional[Any] = None,
) -> Tuple[str, Dict]:
    """Execute a single tool block (execute_tool_block does the bookkeeping).

    `progress_cb` is forwarded to long-running subprocess tools
    (bash, python) so the agent loop can emit `tool_progress` SSE
    events while the command is in flight. Ignored by other tools.
    """
    from src.tool_implementations import (
        do_search_chats, do_manage_tasks,
        do_manage_skills, do_api_call, do_manage_endpoints,
        do_manage_mcp, do_manage_webhooks, do_manage_tokens,
        do_manage_settings, do_manage_notes,
        do_manage_calendar,
        do_download_model, do_serve_model, do_list_served_models, do_stop_served_model,
        do_tail_serve_output,
        do_list_downloads, do_cancel_download, do_search_hf_models, do_list_cached_models,
        do_list_serve_presets, do_serve_preset, do_adopt_served_model,
        do_list_cookbook_servers,
        do_edit_image, do_trigger_research, do_manage_research, do_resolve_contact,
        do_manage_contact,
        do_vault_search, do_vault_get, do_vault_unlock,
        do_app_api,
    )

    tool = block.tool_type
    content = block.content

    # Never change the running Odysseus install from the agent's own tools.
    why = _live_install_change(tool, content)
    if why:
        return (f"{tool}: refused", {
            "error": (f"Not done: {why}. /home/jaron/odysseus is the live, running install. To build "
                      "a feature for Odysseus, work in its copy under ~/odysseus-data/workspaces/"
                      "odysseus (clone it there if missing), branch from origin/dev, and open a PR "
                      "against dev; the user merges it."),
            "exit_code": 1})

    # A coding agent switched off for this chat (src/chat_prefs.py): no
    # running its CLI (claude / opencode / agy) through bash to get around it.
    if tool == "bash" and session_id:
        for m in _CODE_CLI_RE.finditer(content or ""):
            try:
                from src import chat_prefs
                name = m.group(2)
                engine = _CODE_CLI_ENGINE[name]
                if not chat_prefs.engine_allowed(session_id, engine):
                    from src.agent_tools.claude_code_tool import engine_label
                    label = engine_label(engine)
                    return ("bash: refused", {
                        "error": (f"Not run: {label} is switched off for this chat by the user, and that "
                                  f"includes running {name} through bash. Do the work another way, or "
                                  "tell the user they can switch it back on."),
                        "exit_code": 1})
            except Exception:
                pass

    # Misformatted tool call detection: model put JSON inside ```python``` (or
    # similar) without naming the tool. Common with MiniMax-style outputs.
    # Return a helpful error so the model retries with the correct format.
    if tool in ("python", "json", "xml") and content.strip().startswith("{") and content.strip().endswith("}"):
        try:
            parsed = json.loads(content.strip())
            if isinstance(parsed, dict):
                desc = f"{tool}: misformatted tool call"
                result = {
                    "error": (
                        f"You wrote a JSON object inside a ```{tool}``` block, but that's not a tool call.\n"
                        "To call a tool, use the tool name as the fence tag, e.g.\n"
                        "```resolve_contact\n"
                        "{\"name\": \"...\"}\n"
                        "```\n"
                        "or\n"
                        "```send_email\n"
                        "{\"to\": \"...\", \"subject\": \"...\", \"body\": \"...\"}\n"
                        "```"
                    ),
                    "exit_code": 1,
                }
                return desc, result
        except (ValueError, TypeError):
            pass

    # Reject tools that the user has disabled for this request
    if disabled_tools and tool in disabled_tools:
        desc = f"{tool}: BLOCKED"
        result = {"error": f"Tool '{tool}' is disabled by user.", "exit_code": 1}
        logger.info(f"Tool blocked by user: {tool}")
        return desc, result

    if tool_policy and tool_policy.blocks(tool):
        desc = f"{tool}: BLOCKED"
        result = {
            "error": f"Execution of tool '{tool}' is forbade by the active guide-only policy.",
            "exit_code": 1,
        }
        logger.warning("Tool policy blocked tool=%s", tool)
        return desc, result

    if tool in _ADMIN_TOOLS and not _owner_is_admin(owner):
        desc = f"{tool}: BLOCKED"
        result = {"error": f"Tool '{tool}' requires an admin user.", "exit_code": 1}
        logger.warning("Admin tool blocked for non-admin owner=%r tool=%s", owner, tool)
        return desc, result

    if is_public_blocked_tool(tool) and not _owner_is_admin(owner):
        desc = f"{tool}: BLOCKED"
        result = {
            "error": (
                f"Tool '{tool}' is restricted to admin users on this deployment. "
                "Ask an admin to perform this action or grant the needed permission."
            ),
            "exit_code": 1,
        }
        logger.warning("Public tool policy blocked owner=%r tool=%s", owner, tool)
        return desc, result

    # Ask before any write to the user's Google account or Gmail
    # (src/google_write_gate.py): the call is held for the user's Approve in
    # the chat and does not run here. Every caller of this function goes
    # through it, so it holds whatever the model or the call format.
    from src import google_write_gate
    held = await google_write_gate.intercept(tool, content, owner, session_id)
    if held is not None:
        logger.info("Tool held for approval: %s", tool)
        return held

    # A fenced ```send_email``` block (and the other email tools) names the
    # tool bare; they are MCP tools on the email server.
    if tool in google_write_gate.BARE_EMAIL_TOOLS:
        tool = f"mcp__email__{tool}"

    # A plan the model proposed is waiting for the user (src/native_plans.py):
    # no handing the work, or the planning, to another model or agent until
    # they answer. claude_code's pure reads (list/status/agents/attach) stay.
    if session_id and tool in _native_plans_delegation_tools():
        why = _pending_plan_block(tool, content, session_id)
        if why:
            return f"{tool}: BLOCKED", {"error": why, "exit_code": 1}

    # propose_plan: the model writes its plan itself, as a Plans document the
    # user approves or denies in the chat. Ends the turn, like ask_user.
    if tool == "propose_plan":
        return await _propose_plan(content, session_id, owner)

    # ask_user: the agent poses a multiple-choice question to the user to get a
    # decision/clarification. This is a pure UI-control marker — no subprocess,
    # no filesystem. It returns an `ask_user` payload that the agent loop turns
    # into an `ask_user` SSE event and then ENDS the turn, so the chat waits for
    # the user's selection (their choice arrives as the next message).
    if tool == "ask_user":
        question, options, multi = "", [], False
        raw = (content or "").strip()
        try:
            parsed = json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            parsed = {}
        if isinstance(parsed, dict):
            question = str(parsed.get("question", "")).strip()
            multi = bool(parsed.get("multi") or parsed.get("multiSelect"))
            for opt in (parsed.get("options") or []):
                if isinstance(opt, dict):
                    label = str(opt.get("label", "")).strip()
                    descr = str(opt.get("description", "")).strip()
                elif isinstance(opt, str):
                    label, descr = opt.strip(), ""
                else:
                    continue
                if label:
                    options.append({"label": label, "description": descr})
        else:
            question = raw
        if not question or len(options) < 2:
            return "ask_user: invalid", {
                "error": (
                    "ask_user needs a non-empty `question` and at least 2 `options` "
                    "(each an object with a `label`, optional `description`)."
                ),
                "exit_code": 1,
            }
        options = options[:6]  # keep the choice list sane
        desc = f"ask_user: {question[:80]}"
        labels = ", ".join(o["label"] for o in options)
        result = {
            "ask_user": {"question": question, "options": options, "multi": multi},
            "output": f"Asked the user: {question}\nOptions: {labels}\nAwaiting their selection.",
            "exit_code": 0,
        }
        logger.info("Tool executed: %s (%d options, multi=%s)", desc, len(options), multi)
        return desc, result

    # update_plan: the agent writes back to the active plan — tick an item done
    # or revise steps (e.g. when the user asks to change something). Pure UI
    # marker: returns a `plan_update` payload the agent loop turns into a
    # `plan_update` SSE event; the frontend replaces the stored plan and refreshes
    # the docked plan window. Does NOT end the turn.
    if tool == "update_plan":
        import json as _json
        raw = (content or "").strip()
        plan = ""
        try:
            parsed = _json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            parsed = {}
        if isinstance(parsed, dict) and parsed.get("plan"):
            plan = str(parsed.get("plan", "")).strip()
        else:
            # Plain-string call (raw checklist) or JSON without a usable `plan`.
            plan = raw
        if not plan:
            return "update_plan: invalid", {
                "error": "update_plan needs a non-empty `plan` (the full updated checklist as markdown).",
                "exit_code": 1,
            }
        plan = plan[:8192]
        done = plan.count("- [x]") + plan.count("- [X]")
        total = done + plan.count("- [ ]")
        desc = f"update_plan: {done}/{total} done" if total else "update_plan"
        result = {
            "plan_update": {"plan": plan},
            "output": f"Plan updated ({done}/{total} steps complete)." if total else "Plan updated.",
            "exit_code": 0,
        }
        logger.info("Tool executed: %s", desc)
        return desc, result

    # Background hosting service: a `bash` block prefixed with `#!service` runs
    # as a long-lived service, registered with the hosting tracker for port discovery
    # and PID-reuse-safe process lifecycle control.
    if tool == "bash" and session_id:
        _is_svc, _svc_cmd = _split_service_marker(content)
        if _is_svc and _svc_cmd:
            from src import hosting_tracker
            svc = hosting_tracker.launch_service(
                _svc_cmd, cwd=_AGENT_WORKDIR, owner=owner or "", session_id=session_id
            )
            short = _svc_cmd.strip().split(chr(10))[0][:80]
            desc = f"bash (service): {short}"
            result = {
                "output": (
                    f"Started background hosting service `{svc['id']}` ({svc['name']}). It is running detached. "
                    f"Status: {svc['status']}. Inspect, monitor, or stop it via the manage_services tool."
                ),
                "service_id": svc["id"],
                "service": svc,
                "exit_code": 0,
            }
            logger.info("Tool executed: %s -> service %s", desc, svc["id"])
            return desc, result

    # Background execution: a `bash` block whose first line is the `#!bg`
    # marker runs DETACHED — returns a job id immediately so the chat stream
    # isn't held open for a multi-minute install/ffmpeg/download. The always-on
    # monitor re-invokes the agent with the full output when the job finishes.
    if tool == "bash" and session_id:
        _is_bg, _bg_cmd = _split_bg_marker(content)
        if _is_bg and _bg_cmd:
            from src import bg_jobs
            rec = bg_jobs.launch(_bg_cmd, session_id=session_id, cwd=_AGENT_WORKDIR)
            short = _bg_cmd.strip().split(chr(10))[0][:80]
            desc = f"bash (background): {short}"
            result = {
                "output": (
                    f"Started background job `{rec['id']}`. It is running detached, "
                    f"do NOT wait for it or poll it. You will be automatically re-invoked "
                    f"with its full output when it finishes. Continue with other work, or "
                    f"end your turn now and resume when the result arrives. If the user "
                    f"later asks to check progress or stop it, call the manage_bg_jobs "
                    f"tool yourself (output or kill); do not tell them to run a tool "
                    f"command, and do not surface raw tool syntax in your reply."
                ),
                "exit_code": 0,
                "bg_job_id": rec["id"],
            }
            logger.info(f"Tool executed: {desc} -> bg job {rec['id']}")
            return desc, result

    # Route MCP-extracted tools through the MCP manager. Forward
    # the progress callback so long-running subprocess tools
    # (bash, python) can stream `tool_progress` events to the UI.
    if tool in _MCP_TOOL_MAP:
        first_line = content.split(chr(10))[0][:80]
        desc = f"{tool}: {first_line}"
        result = await _call_mcp_tool(tool, content, progress_cb=progress_cb)
    elif tool in ("grep", "glob", "ls"):
        # Code-navigation tools — no MCP server; run the direct implementation.
        first_line = content.split(chr(10))[0][:80]
        desc = f"{tool}: {first_line}"
        result = await _direct_fallback(tool, content, progress_cb=progress_cb) \
            or {"error": f"{tool}: execution failed", "exit_code": 1}
    elif tool == "manage_bg_jobs":
        # Inspect/kill detached `bash` jobs; scoped to the chat that launched
        # them, so it needs session_id (reuses the document dispatch's ctx
        # shape: {session_id, owner} is all this tool needs too).
        desc = f"manage_bg_jobs: {content.split(chr(10))[0][:80]}"
        result = await _document_tool_dispatch(tool, content, session_id, owner) \
            or {"error": "manage_bg_jobs: execution failed", "exit_code": 1}
    elif tool == "manage_devices":
        desc = f"manage_devices: {content.split(chr(10))[0][:60]}"
        from src.agent_tools import TOOL_HANDLERS
        try:
            result = await TOOL_HANDLERS["manage_devices"](content, {"owner": owner})
        except Exception as e:
            logger.warning("manage_devices failed: %s", e, exc_info=True)
            result = {"error": f"manage_devices: {type(e).__name__}: {e}"[:400], "exit_code": 1}
    elif tool == "whats_new":
        desc = f"whats_new: {content.split(chr(10))[0][:60]}"
        from src import whats_new
        try:
            result = await asyncio.to_thread(whats_new.run_tool, content)
        except Exception as e:
            logger.warning("whats_new failed: %s", e, exc_info=True)
            result = {"error": f"whats_new: {type(e).__name__}: {e}"[:400], "exit_code": 1}
    elif tool == "chat_memory":
        desc = "chat_memory"
        from src import chat_memory
        result = chat_memory.run_tool(content, session_id=session_id, owner=owner)
    elif tool in ("branch_thread", "spawn_subagent"):
        # Threads of this chat (src/chat_subagents.py).
        from src import chat_subagents
        try:
            if tool == "branch_thread":
                result = chat_subagents.run_branch_tool(content, session_id=session_id, owner=owner)
            else:
                result = chat_subagents.run_subagent_tool(content, session_id=session_id, owner=owner)
        except Exception as e:
            logger.warning("%s failed: %s", tool, e, exc_info=True)
            result = {"error": f"{tool}: {type(e).__name__}: {e}"[:400], "exit_code": 1}
        desc = f"{tool}: {((result or {}).get('thread') or {}).get('name', '')}"[:100]
    elif tool == "my_location":
        # Where the user is (src/user_location.py): their own devices only, never in a private chat.
        desc = f"my_location: {content.split(chr(10))[0][:80]}"
        from src.agent_tools import TOOL_HANDLERS
        try:
            result = await TOOL_HANDLERS["my_location"](content, {"owner": owner, "session_id": session_id})
        except Exception as e:
            logger.warning("my_location failed: %s", e, exc_info=True)
            result = {"error": f"my_location: {type(e).__name__}: {e}"[:400], "exit_code": 1}
    elif tool == "github_read":
        # The owner's GitHub repos, read-only (src/github_read.py); admin only (_ADMIN_TOOLS above).
        desc = f"github_read: {content.split(chr(10))[0][:80]}"
        from src.agent_tools import TOOL_HANDLERS
        try:
            result = await TOOL_HANDLERS["github_read"](content, {"owner": owner, "session_id": session_id})
        except Exception as e:
            logger.warning("github_read failed: %s", type(e).__name__)
            result = {"error": f"github_read: {type(e).__name__}"[:400], "exit_code": 1}
    elif tool == "notify_device":
        desc = f"notify_device: {content.split(chr(10))[0][:80]}"
        from src.agent_tools import TOOL_HANDLERS
        try:
            result = await TOOL_HANDLERS["notify_device"](content, {"owner": owner})
        except Exception as e:
            logger.warning("notify_device failed: %s", e, exc_info=True)
            result = {"error": f"notify_device: {type(e).__name__}: {e}"[:400], "exit_code": 1}
    elif tool == "opencode_chat":
        # A chat that already lives on the user's opencode server (src/opencode_chat.py). It needs the
        # chat session id: sends are held for approval per chat, and updates go back to it.
        desc = f"opencode_chat: {content.split(chr(10))[0][:80]}"
        from src.agent_tools import TOOL_HANDLERS
        try:
            result = await TOOL_HANDLERS["opencode_chat"](content, {"session_id": session_id, "owner": owner})
        except Exception as e:
            logger.warning("opencode_chat failed: %s", e, exc_info=True)
            result = {"error": f"opencode_chat: {type(e).__name__}: {e}"[:400], "exit_code": 1}
    elif tool == "claude_code":
        # Registering the handler is not enough: this chain has no default that
        # reaches TOOL_HANDLERS, so anything missing here lands in the final
        # else and comes back as "Unknown tool type". Called directly rather
        # than through _direct_fallback because backgrounding a run needs the
        # chat session id, which that helper's ctx does not carry.
        desc = f"{tool}: {content.split(chr(10))[0][:80]}"
        from src.agent_tools import TOOL_HANDLERS
        try:
            result = await TOOL_HANDLERS["claude_code"](
                content, {"progress_cb": progress_cb, "session_id": session_id, "owner": owner}
            )
        except Exception as e:
            logger.warning("claude_code failed: %s", e, exc_info=True)
            result = {"error": f"claude_code: {type(e).__name__}: {e}"[:500], "exit_code": 1}
    elif tool in ("create_document", "update_document", "edit_document",
                  "suggest_document", "manage_documents"):
        desc = f"{tool}: {content.split(chr(10))[0][:80]}"
        result = await _document_tool_dispatch(tool, content, session_id, owner) \
            or {"error": f"{tool}: execution failed", "exit_code": 1}
        if tool in ("edit_document", "suggest_document") and "title" in (result or {}):
            desc = f"{tool}: {result.get('title', '')}"
    elif tool == "search_chats":
        query = content.split("\n")[0].strip()
        desc = f"search_chats: {query[:80]}"
        result = await do_search_chats(query, owner=owner)
    elif tool in ("chat_with_model", "create_session", "list_sessions",
                  "send_to_session", "pipeline",
                  "manage_session", "manage_memory", "list_models",
                  "ui_control", "ask_teacher"):
        from src.ai_interaction import dispatch_ai_tool
        try:
            desc, result = await dispatch_ai_tool(tool, content, session_id, owner=owner)
        except Exception as e:
            # These tools look up sessions, models and chats by id, and a model
            # that passes something else — send_to_session with the whole prompt
            # as the id is the one seen in the wild — raised straight through
            # _drain and took the entire agent run down with a 500. A bad
            # argument is a tool error: report it and let the agent recover.
            logger.warning("%s failed: %s", tool, e, exc_info=True)
            desc = f"{tool}: failed"
            result = {"error": f"{tool}: {type(e).__name__}: {e}"[:500], "exit_code": 1}
    elif tool == "manage_tasks":
        desc = "manage_tasks"
        result = await do_manage_tasks(content, owner=owner)
    elif tool == "manage_skills":
        desc = "manage_skills"
        result = await do_manage_skills(content, owner=owner)
    elif tool == "api_call":
        first_line = content.split("\n")[0].strip()[:60]
        desc = f"api_call: {first_line}"
        result = await do_api_call(content)
    elif tool == "manage_endpoints":
        desc = "manage_endpoints"
        result = await do_manage_endpoints(content, owner=owner)
    elif tool == "manage_mcp":
        desc = "manage_mcp"
        result = await do_manage_mcp(content, owner=owner)
    elif tool == "manage_webhooks":
        desc = "manage_webhooks"
        result = await do_manage_webhooks(content, owner=owner)
    elif tool == "manage_tokens":
        desc = "manage_tokens"
        result = await do_manage_tokens(content, owner=owner)
    elif tool == "manage_settings":
        desc = "manage_settings"
        result = await do_manage_settings(content, owner=owner)
    elif tool == "manage_notes":
        desc = "manage_notes"
        result = await do_manage_notes(content, owner=owner)
    elif tool == "manage_calendar":
        desc = "manage_calendar"
        result = await do_manage_calendar(content, owner=owner)
    elif tool == "download_model":
        desc = "download_model"
        result = await do_download_model(content, owner=owner)
    elif tool == "serve_model":
        desc = "serve_model"
        result = await do_serve_model(content, owner=owner)
    elif tool == "list_served_models":
        desc = "list_served_models"
        result = await do_list_served_models(content, owner=owner)
    elif tool == "stop_served_model":
        desc = "stop_served_model"
        result = await do_stop_served_model(content, owner=owner)
    elif tool == "tail_serve_output":
        desc = "tail_serve_output"
        result = await do_tail_serve_output(content, owner=owner)
    elif tool == "list_downloads":
        desc = "list_downloads"
        result = await do_list_downloads(content, owner=owner)
    elif tool == "cancel_download":
        desc = "cancel_download"
        result = await do_cancel_download(content, owner=owner)
    elif tool == "search_hf_models":
        desc = "search_hf_models"
        result = await do_search_hf_models(content, owner=owner)
    elif tool == "list_cached_models":
        desc = "list_cached_models"
        result = await do_list_cached_models(content, owner=owner)
    elif tool == "app_api":
        desc = "app_api"
        result = await do_app_api(content, owner=owner)
    elif tool == "list_serve_presets":
        desc = "list_serve_presets"
        result = await do_list_serve_presets(content, owner=owner)
    elif tool == "serve_preset":
        desc = "serve_preset"
        result = await do_serve_preset(content, owner=owner)
    elif tool == "adopt_served_model":
        desc = "adopt_served_model"
        result = await do_adopt_served_model(content, owner=owner)
    elif tool == "list_cookbook_servers":
        desc = "list_cookbook_servers"
        result = await do_list_cookbook_servers(content, owner=owner)
    elif tool == "edit_image":
        desc = "edit_image"
        result = await do_edit_image(content, owner=owner)
    elif tool == "edit_file":
        result = await _direct_fallback(tool, content, workspace=workspace) or {"error": "edit failed", "exit_code": 1}
        desc = result.get("output") or result.get("error") or "edit_file"
    elif tool == "trigger_research":
        desc = "trigger_research"
        result = await do_trigger_research(content, owner=owner, session_id=session_id)
    elif tool == "manage_research":
        desc = "manage_research"
        result = await do_manage_research(content, owner=owner)
    elif tool == "resolve_contact":
        desc = "resolve_contact"
        result = await do_resolve_contact(content, owner=owner)
    elif tool == "manage_contact":
        desc = "manage_contact"
        result = await do_manage_contact(content, owner=owner)
    elif tool == "vault_search":
        desc = "vault_search"
        result = await do_vault_search(content, owner=owner)
    elif tool == "vault_get":
        desc = "vault_get"
        result = await do_vault_get(content, owner=owner)
    elif tool == "vault_unlock":
        desc = "vault_unlock"
        result = await do_vault_unlock(content, owner=owner)
    elif tool.startswith("mod__"):
        # A tool served by an installed mod (src/mods/tools.py). Device
        # control waits for the user's approval there, like Google writes.
        from src.mods import tools as _mod_tools
        desc, result = await _mod_tools.execute(tool, content, owner, session_id)
    elif tool.startswith("mcp__"):
        # MCP tool dispatch
        mcp = get_mcp_manager()
        if mcp:
            try:
                args = json.loads(content) if content.strip().startswith("{") else {}
            except (json.JSONDecodeError, TypeError):
                args = {}
            desc = f"mcp: {tool}"
            # Underscore-prefixed, and popped by call_tool before the request
            # reaches the server: these are context for the gate, not tool
            # arguments. Without them an approval cannot say who asked or
            # which chat to carry on in.
            if isinstance(args, dict):
                args["_owner"] = owner or ""
                args["_session_id"] = session_id or ""
            result = await mcp.call_tool(tool, args)
        else:
            desc = f"mcp: {tool}"
            result = {"error": "MCP manager not available", "exit_code": 1}
    else:
        desc = f"unknown: {tool}"
        if str(tool).startswith("mcp__"):
            # Naming an MCP tool that did not reach the schema list is a
            # different problem from naming one that does not exist, and the
            # model cannot tell them apart. Saying which stops it reporting a
            # connected server as down.
            result = {
                "error": (
                    f"{tool} was not offered this turn, so it cannot be called. "
                    "This is not the same as the server being disconnected. "
                    "Ask again mentioning the machine or app by name, or check "
                    "Settings to confirm the MCP server is connected."
                ),
                "exit_code": 1,
            }
        else:
            result = {"error": f"Unknown tool type: {tool}", "exit_code": 1}

    logger.info(f"Tool executed: {desc} -> exit_code={result.get('exit_code', 'n/a')}")
    return desc, result


# ---------------------------------------------------------------------------
# Result formatting
# ---------------------------------------------------------------------------

# Keys handled by the dedicated branches below — never echo them as raw JSON.
_FORMATTER_HANDLED_KEYS = {
    "stdout", "stderr", "exit_code", "content", "size",
    "response", "results", "session_id", "name", "model", "session_name",
    "success", "path", "action", "title", "doc_id", "version", "applied",
    "error", "output",
}


def format_tool_result(description: str, result: Dict) -> str:
    """Format a tool result into text for feeding back to the LLM."""
    parts = [f"### {description}"]

    if "stdout" in result:
        if result["stdout"]:
            parts.append(f"**stdout:**\n```\n{result['stdout']}\n```")
        if result["stderr"]:
            parts.append(f"**stderr:**\n```\n{result['stderr']}\n```")
        parts.append(f"**exit_code:** {result.get('exit_code', 'unknown')}")
    elif "output" in result:
        # bash / python canonical result shape: {"output": ..., "exit_code": ...}
        parts.append(f"```\n{result['output']}\n```")
        if result.get("exit_code") not in (0, None):
            parts.append(f"**exit_code:** {result['exit_code']}")
    elif "content" in result:
        parts.append(f"**content ({result.get('size', '?')} chars):**\n```\n{result['content']}\n```")
    elif "response" in result:
        model = result.get("model", result.get("session_name", ""))
        if model:
            parts.append(f"**{model} responded:**\n{result['response']}")
        else:
            parts.append(result["response"])
    elif "results" in result:
        parts.append(result["results"])
    elif "session_id" in result and "name" in result:
        parts.append(f"Session created: **{result['name']}** (id: `{result['session_id']}`, model: {result.get('model', 'unknown')})")
    elif "success" in result:
        if result["success"]:
            parts.append(f"File written: {result['path']} ({result['size']} bytes)")
        else:
            parts.append(f"Error: {result.get('error', 'unknown')}")
    elif "action" in result:
        action = result["action"]
        if action == "create":
            parts.append(f"Document created: \"{result.get('title', '')}\" (id: {result['doc_id']}, v{result['version']})")
        elif action == "update":
            parts.append(f"Document updated: \"{result.get('title', '')}\" (v{result['version']})")
        elif action == "edit":
            parts.append(f'Document edited: "{result.get("title", "")}" (v{result.get("version", "?")}, {result.get("applied", 0)} edit(s) applied)')
    elif "error" in result:
        parts.append(f"**Error:** {result['error']}")

    # Surface any additional structured payload (events, tasks, notes, calendars,
    # documents, attachments, etc.) that the dedicated branches above don't show.
    # Without this, tools that return {"response": "...", "events": [...]} would
    # silently drop the events list and the model would only see the summary line.
    extra = {k: v for k, v in result.items() if k not in _FORMATTER_HANDLED_KEYS}
    if extra:
        try:
            extra_json = json.dumps(extra, indent=2, default=str, ensure_ascii=False)
            # Cap to avoid blowing the context window on huge payloads.
            if len(extra_json) > 8000:
                extra_json = extra_json[:8000] + f"\n... (truncated, {len(extra_json)} chars total)"
            parts.append(f"**data:**\n```json\n{extra_json}\n```")
        except (TypeError, ValueError):
            pass

    return "\n".join(parts)
