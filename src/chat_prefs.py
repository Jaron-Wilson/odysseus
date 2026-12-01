"""Per-chat switches the user sets for one chat only.

For now, which coding agents the agent may use in this chat: Claude Code and
OpenCode, separately (both engines of the claude_code tool). Asked for: "let
me disable and enable claude code per chat", then "disabling claude code
should be separate from opencode, but disabling coding agents should disable
both". With both off the tool is left out of the agent's tool list for the
chat (src/agent_loop.py); the tool itself refuses a switched-off engine
(claude_code_tool), and bash refuses its CLI (tool_execution).
"""

import json
import os
import tempfile
from typing import Dict

from src.constants import DATA_DIR

PREFS_FILE = os.path.join(DATA_DIR, "chat_prefs.json")
# "tidy": when the chat gets full, write its notes and prune (chat_tidy.py).
# "bash_limit": bash calls in a row in one turn before the agent must stop and
# report (agent_loop.py); 0 is no limit. Asked for: "in the chat let me be able
# to change tool bash calls, current limit is 12 but i want to in the chat
# bypass that limit".
# "claude" / "opencode" / "antigravity": which coding-agent engines this chat
# may use (src/agent_tools/claude_code_tool.py ENGINES).
# "private": never sent to a model or shared with other chats (src/private_chats.py).
# "instructions": text pinned to this chat's system prompt on every turn, set
# from the browser extension's side panel (routes/ext_routes.py), e.g. a
# writing coach's rules for one chat. "" is none.
DEFAULTS = {"claude": True, "opencode": True, "antigravity": True, "tidy": False, "bash_limit": 12,
            "private": False, "instructions": ""}
ENGINE_KEYS = ("opencode", "claude", "antigravity")
BASH_LIMIT_MAX = 1000
INSTRUCTIONS_MAX = 20000


def _load() -> Dict[str, dict]:
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, PermissionError):
        return {}


def _save(data: Dict[str, dict]) -> None:
    d = os.path.dirname(PREFS_FILE) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".chat_prefs_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, PREFS_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get(session_id: str) -> dict:
    stored = dict(_load().get(session_id or "") or {})
    # Before the two were separate, one "claude_code" switch covered both.
    legacy = stored.pop("claude_code", None)
    # A chat switched fully off before Antigravity existed stays fully off.
    if stored.get("claude") is False and stored.get("opencode") is False and "antigravity" not in stored:
        stored["antigravity"] = False
    out = {**DEFAULTS, **({k: False for k in ENGINE_KEYS} if legacy is False else {}), **stored}
    return {k: out[k] for k in DEFAULTS}


def set_pref(session_id: str, key: str, value) -> dict:
    if key not in DEFAULTS:
        raise ValueError(f"unknown setting {key!r}")
    data = _load()
    entry = get(session_id)                    # folds in the old single switch
    if key == "bash_limit":
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ValueError("bash_limit must be a whole number (0 for no limit)")
        if not 0 <= value <= BASH_LIMIT_MAX:
            raise ValueError(f"bash_limit must be between 0 (no limit) and {BASH_LIMIT_MAX}")
    if key == "instructions":
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError("instructions must be text")
        value = value.strip()
        if len(value) > INSTRUCTIONS_MAX:
            raise ValueError(f"instructions must be at most {INSTRUCTIONS_MAX} characters")
    entry[key] = type(DEFAULTS[key])(value)
    if entry == DEFAULTS:
        data.pop(session_id, None)              # back to the defaults: nothing to keep
    else:
        data[session_id] = entry
    _save(data)
    return get(session_id)


def engine_allowed(session_id: str, engine: str) -> bool:
    """Whether this chat allows the coding agent `engine` ("opencode",
    "claude" or "antigravity"; anything else counts as OpenCode)."""
    if not session_id:
        return True
    return bool(get(session_id).get(engine if engine in ENGINE_KEYS else "opencode", True))


def claude_code_allowed(session_id: str) -> bool:
    """Whether any coding agent is allowed in this chat (the tool at all)."""
    return any(engine_allowed(session_id, e) for e in ENGINE_KEYS)


def bash_limit(session_id: str) -> int:
    """This chat's cap on bash calls in a row; 0 means no limit."""
    if not session_id:
        return DEFAULTS["bash_limit"]
    try:
        return int(get(session_id).get("bash_limit", DEFAULTS["bash_limit"]))
    except (TypeError, ValueError):
        return DEFAULTS["bash_limit"]


def instructions(session_id: str) -> str:
    """This chat's pinned instructions ("" when none)."""
    if not session_id:
        return ""
    v = (_load().get(session_id) or {}).get("instructions")
    return v.strip() if isinstance(v, str) else ""


INSTRUCTIONS_HEADER = "Instructions the user pinned to this chat (follow them on every turn):"


def apply_instructions(messages: list, session_id: str) -> None:
    """Add the chat's pinned instructions to the system message of a turn's
    context (in place), the way other per-turn notes join it, so a model
    that takes a single system message still gets them."""
    text = instructions(session_id)
    if not text or not isinstance(messages, list):
        return
    note = f"{INSTRUCTIONS_HEADER}\n{text}"
    if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
        if note in messages[0]["content"]:
            return
        messages[0]["content"] = (messages[0]["content"] or "") + "\n\n" + note
    else:
        messages.insert(0, {"role": "system", "content": note})
