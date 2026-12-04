"""The gateway's auto model (src/gateway_router.py): rules, easy/hard by embeddings with a tiebreaker, one model per
conversation, and images described for a model that cannot read them. No network: the model calls, embeddings,
reachability and image support are stand-ins."""
import asyncio
import json

import pytest

from src import gateway_router as R

# A tiny embedding space: "easy" texts point one way, "hard" ones another, and plain questions ("chat") lean
# toward easy but are their own direction.
EASY, HARD, CHAT, MIDDLE = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.6, 0.0, 0.8], [0.7071, 0.7072, 0.0]


def fake_embed(texts):
    async def go():
        out = []
        for t in texts:
            if t in R.DEFAULTS["examples"]["chat"] or t.startswith("chat"):
                out.append(CHAT)
            elif t in R.DEFAULTS["examples"]["easy"] or t.startswith("easy"):
                out.append(EASY)
            elif t in R.DEFAULTS["examples"]["hard"] or t.startswith("hard"):
                out.append(HARD)
            else:
                out.append(MIDDLE)
        return out
    return go()


class Models:
    """Stands in for asking a gateway model; records each call."""
    def __init__(self, tiebreak="HARD", describe="a bar chart; the error says 'KeyError: x'"):
        self.calls = []
        self.tiebreak, self.describe = tiebreak, describe

    async def __call__(self, model_id, messages, owner, max_tokens):
        self.calls.append(model_id)
        return self.tiebreak if model_id == R.DEFAULTS["tiebreak"] and isinstance(messages[0]["content"], str) \
            else self.describe


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    import src.constants as const
    monkeypatch.setattr(const, "DATA_DIR", str(tmp_path))
    R._sticky.clear(); R._oom.clear(); R._inflight.clear(); R._vision.clear(); R._online.clear(); R._example_vecs.clear(); R._query_vecs.clear()
    monkeypatch.setattr(R, "_reachable", lambda url: "offline" not in url)
    monkeypatch.setitem(R.DEFAULTS, "unavailable", {})     # the lab's Monday mornings: tested on their own
    yield tmp_path


def run(payload, models=None, vision=lambda m: "vl" in m or "qwen3.8" in m, url=lambda m: "http://" + m, **route_kw):
    models = models or Models()

    async def reach(mid):
        return url(mid)

    async def sees(mid):
        return vision(mid)
    return asyncio.run(R.route(payload, "jaron", models, embed=fake_embed, reachable=reach, supports_images=sees,
                               **route_kw)), models


def chat(*msgs, system="You are opencode."):
    return {"model": "auto", "messages": [{"role": "system", "content": system}, *msgs]}


def test_easy_goes_to_the_fast_model_and_hard_to_the_strong_one():
    (out, d), _ = run(chat({"role": "user", "content": "easy: rename this variable"}))
    assert out["model"] == R.DEFAULTS["fast"] and d["route"] == "easy" and "embeddings" in d["reason"]
    (out, d), _ = run(chat({"role": "user", "content": "hard: find out why it crashes"}, system="other session"))
    assert out["model"] == R.DEFAULTS["strong"] and d["route"] == "hard"


def test_a_near_tie_asks_the_tiebreaker():
    (out, d), m = run(chat({"role": "user", "content": "something in between"}), models=Models(tiebreak="EASY"))
    assert d["route"] == "easy" and "tiebreaker" in d["reason"] and m.calls == [R.DEFAULTS["tiebreak"]]


def test_one_model_per_conversation_and_it_only_moves_up():
    first = {"role": "user", "content": "easy: what port is this?"}
    (out, _), _ = run(chat(first))
    assert out["model"] == R.DEFAULTS["fast"]
    # a tool step of the same conversation: no new decision
    (out, d), _ = run(chat(first, {"role": "assistant", "content": "checking"}, {"role": "tool", "content": "7000"}))
    assert out["model"] == R.DEFAULTS["fast"] and "kept" in d["reason"]
    # a new, hard message moves it up ...
    (out, _), _ = run(chat(first, {"role": "assistant", "content": "7000"}, {"role": "user", "content": "hard: now refactor it"}))
    assert out["model"] == R.DEFAULTS["strong"]
    # ... and an easy one later does not move it back down
    (out, _), _ = run(chat(first, {"role": "assistant", "content": "done"}, {"role": "user", "content": "easy: thanks, what time is it"}))
    assert out["model"] == R.DEFAULTS["strong"]


TOOLS = {"tools": [{"type": "function", "function": {"name": "bash", "parameters": {}}}], "tool_choice": "auto"}


def test_a_plain_question_goes_to_the_chat_model_without_tools():
    (out, d), _ = run({**chat({"role": "user", "content": "chat: what does git stash pop do?"}), **TOOLS})
    assert out["model"] == R.DEFAULTS["chat"] and d["route"] == "chat" and "plain question" in d["reason"]
    assert "tools" not in out and "tool_choice" not in out


def test_a_question_that_names_a_file_is_not_plain():
    (out, d), _ = run({**chat({"role": "user", "content": "chat: how many lines are in app.py?"}), **TOOLS})
    assert out["model"] == R.DEFAULTS["fast"] and d["route"] == "easy" and out["tools"]


def test_what_counts_as_naming_a_file():
    for text in ("how many lines are in app.py?", "what is in src/app/main.ts", "cat /etc/hosts", "open ~/notes/todo"):
        assert R._NAMES_A_FILE.search(text), text
    for text in ("/no_think What does git stash pop do?", "/think what is a mutex?",
                 "what does HTTP 502 mean?", "is python pass by reference?"):
        assert not R._NAMES_A_FILE.search(text), text


def test_no_chat_model_once_tools_were_used_or_with_images():
    msgs = chat({"role": "user", "content": "easy: look at the logs"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}, {"role": "tool", "content": "ok"},
                {"role": "user", "content": "chat: what does SIGKILL mean?"}, system="tools used")
    (out, d), _ = run({**msgs, **TOOLS})
    assert out["model"] == R.DEFAULTS["fast"] and out["tools"]
    img = {"role": "user", "content": [{"type": "text", "text": "chat: what is this?"},
                                       {"type": "image_url", "image_url": {"url": "data:image/png;base64,CCCC"}}]}
    (out, d), _ = run(chat(img, system="has an image"))
    assert d["route"] == "easy" and "images" in d["reason"]


def test_a_chat_conversation_moves_up_to_easy_and_gets_its_tools_back():
    first = {"role": "user", "content": "chat: what is a docker volume?"}
    (out, _), _ = run({**chat(first), **TOOLS})
    assert out["model"] == R.DEFAULTS["chat"]
    (out, d), _ = run({**chat(first, {"role": "assistant", "content": "a volume is..."},
                              {"role": "user", "content": "easy: list the volumes on this machine"}), **TOOLS})
    assert out["model"] == R.DEFAULTS["fast"] and d["route"] == "easy" and out["tools"]


def test_chat_model_offline_falls_back_with_tools_kept():
    (out, d), _ = run({**chat({"role": "user", "content": "chat: explain a mutex"}), **TOOLS},
                      url=lambda m: "http://offline" if m == R.DEFAULTS["chat"] else "http://" + m)
    assert out["model"] == R.DEFAULTS["fallback"][0] and "offline" in d["reason"] and out["tools"]


def test_too_long_for_the_fast_model_goes_to_the_long_context_one():
    big = "easy: " + "x" * 150_000          # about 43k tokens: past qwen3:8b's 40k, inside the lab's max_prompt
    (out, d), _ = run(chat({"role": "user", "content": big}))
    assert out["model"] == R.DEFAULTS["long"][0] and "too long" in d["reason"]


def test_an_image_counts_as_a_fixed_amount_not_its_data():
    shot = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 600_000}}
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hard: why is this broken"}, shot, shot, shot]}]
    assert R.estimate_tokens({"messages": msgs}) < 3 * R.IMAGE_TOKENS + 100
    (out, d), _ = run(chat(*msgs))
    assert out["model"] == R.DEFAULTS["strong"] and "too long" not in d["reason"] and d["images"] == 3


def test_too_long_for_every_model_is_an_error_for_the_client():
    huge = "hard: " + "x" * 1_000_000         # about 286k tokens: past every model's context
    (out, d), _ = run(chat({"role": "user", "content": huge}))
    assert d["status"] == 400 and d["code"] == "context_length_exceeded" and not d["model"]
    assert "maximum context length" in d["error"] and "larger than any local model's window (max 49152" in d["error"]


def test_too_long_with_the_long_context_model_offline_is_an_error_not_a_request_to_it():
    big = "easy: " + "x" * 150_000
    (out, d), _ = run(chat({"role": "user", "content": big}),
                      url=lambda m: "http://offline" if m in R.DEFAULTS["long"] else "http://" + m)
    assert d["code"] == "context_length_exceeded" and "offline" in d["error"]


def test_the_next_long_context_model_is_used_when_the_first_cannot_be(clean):
    (clean / "gateway_router.json").write_text(json.dumps(
        {"long": [R.DEFAULTS["strong"], "other:gemma4:26b"]}))
    big = "easy: " + "x" * 150_000
    (out, d), _ = run(chat({"role": "user", "content": big}),
                      url=lambda m: "http://offline" if m == R.DEFAULTS["strong"] else "http://" + m)
    assert out["model"] == "other:gemma4:26b" and "offline" in d["reason"] and not d.get("error")


def test_all_offline_is_an_error_and_a_busy_one_waits():
    (out, d), _ = run(chat({"role": "user", "content": "hard: build a feature"}), url=lambda m: "http://offline")
    assert d["status"] == 503 and d["code"] == "model_unavailable"
    R.begin(R.DEFAULTS["strong"])
    (out, d), _ = run(chat({"role": "user", "content": "hard: build a thing"}, system="s3"),
                      url=lambda m: "http://offline" if m != R.DEFAULTS["strong"] else "http://" + m)
    R.end(R.DEFAULTS["strong"])
    assert out["model"] == R.DEFAULTS["strong"] and "waits" in d["reason"] and not d.get("error")


def test_off_hours_lab_monday_morning():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    cfg = {"unavailable": {"a-liberty-11435": ["Mon 00:00-12:00"]}, "timezone": "America/New_York"}
    ny = ZoneInfo("America/New_York")
    at = lambda *a: datetime(*a, tzinfo=ny).timestamp()
    lab = "a-liberty-11435:qwen3.8:27b"
    assert R.off_hours(cfg, lab, at(2026, 11, 2, 10, 40))          # a Monday, 10:40
    assert not R.off_hours(cfg, lab, at(2026, 11, 2, 12, 0))       # noon: allowed again
    assert not R.off_hours(cfg, lab, at(2026, 11, 3, 9, 0))        # Tuesday
    assert not R.off_hours(cfg, "desktop-jaron:qwen3:8b", at(2026, 11, 2, 10, 40))
    assert R.off_hours({"unavailable": {"a-liberty-11435": "* 00:00-24:00"}}, lab)


def test_the_lab_is_skipped_in_its_off_hours(clean):
    (clean / "gateway_router.json").write_text(json.dumps({"unavailable": {"a-liberty-11435": ["* 00:00-24:00"]}}))
    (out, d), _ = run(chat({"role": "user", "content": "hard: build a feature"}))
    assert out["model"] == R.DEFAULTS["fallback"][0] and "not used at this hour" in d["reason"]
    big = "easy: " + "x" * 150_000            # too long for the fallback, and the lab is out: an error
    (out, d), _ = run(chat({"role": "user", "content": big}, system="s4"))
    assert d["code"] == "context_length_exceeded" and "not used at this hour" in d["error"]


def test_busy_or_offline_endpoints_are_skipped():
    R.begin(R.DEFAULTS["strong"])           # arrietty takes one gateway request at a time
    (out, d), _ = run(chat({"role": "user", "content": "hard: build a feature"}))
    assert out["model"] == R.DEFAULTS["fallback"][0] and "busy" in d["reason"]
    R.end(R.DEFAULTS["strong"])
    (out, d), _ = run(chat({"role": "user", "content": "hard: build another"}, system="s2"),
                      url=lambda m: "http://offline" if m == R.DEFAULTS["strong"] else "http://" + m)
    assert out["model"] == R.DEFAULTS["fallback"][0] and "offline" in d["reason"]


def test_images_are_described_once_for_a_model_that_cannot_read_them(clean):
    msg = {"role": "user", "content": [{"type": "text", "text": "easy: what does this error say?"},
                                       {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}
    (out, d), m = run(chat(msg))
    assert out["model"] == R.DEFAULTS["fast"] and d["images"] == 1 and d["described"] == 1
    parts = out["messages"][-1]["content"]
    assert parts[0]["type"] == "text" and parts[1]["type"] == "text" and "KeyError: x" in parts[1]["text"]
    assert R.DEFAULTS["describer"] in m.calls
    # the next step sends the same image again: the cached description is used
    (out, d), m = run(chat(msg, {"role": "assistant", "content": "ok"}, {"role": "tool", "content": "r"}))
    assert d["described"] == 0 and R.DEFAULTS["describer"] not in m.calls
    assert "KeyError: x" in json.dumps(out["messages"])


def test_a_model_that_reads_images_gets_them_as_they_are():
    msg = {"role": "user", "content": [{"type": "text", "text": "hard: fix the layout in this screenshot"},
                                       {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}}]}
    (out, d), m = run(chat(msg))
    assert out["model"] == R.DEFAULTS["strong"] and out["messages"][-1]["content"][1]["type"] == "image_url"
    assert d["described"] == 0 and R.DEFAULTS["describer"] not in m.calls


def test_no_embeddings_means_the_strong_model(monkeypatch):
    async def broken(texts):
        raise OSError("down")
    out, d = asyncio.run(R.route(chat({"role": "user", "content": "easy: hi"}), "jaron", Models(), embed=broken,
                                 reachable=lambda m: asyncio.sleep(0, "http://x"),
                                 supports_images=lambda m: asyncio.sleep(0, True)))
    assert out["model"] == R.DEFAULTS["strong"] and "embeddings unavailable" in d["reason"]


def test_decisions_are_logged_without_message_content(clean):
    run(chat({"role": "user", "content": "easy: my secret is hunter2"}))
    log = (clean / "logs" / "gateway_router.jsonl").read_text()
    assert "hunter2" not in log and json.loads(log.splitlines()[-1])["model"] == R.DEFAULTS["fast"]


def test_settings_file_overrides_the_defaults(clean):
    assert not (clean / "gateway_router.json").exists()            # reading settings writes nothing
    (clean / "gateway_router.json").write_text(json.dumps({"fast": "x:small", "enabled": False}))
    cfg = R.config()
    assert cfg["fast"] == "x:small" and cfg["strong"] == R.DEFAULTS["strong"] and not R.enabled()


def test_auto_levels_are_read_from_the_model_id():
    assert [R.level_of(m) for m in ("auto", "odysseus:auto", "auto:default", "Auto:Hard", "odysseus:auto:fast")] \
        == ["default", "default", "default", "hard", "fast"]
    assert [R.level_of(m) for m in ("auto:max", "autox", "qwen3:8b", "", None)] == [None] * 5
    assert [m for m, _ in R.model_ids()] == ["auto", "auto:fast", "auto:hard", "auto:remote"]


def test_auto_hard_always_uses_the_strong_model_without_classifying():
    (out, d), m = run({**chat({"role": "user", "content": "chat: what does git stash pop do?"}), "model": "auto:hard"})
    assert out["model"] == R.DEFAULTS["strong"] and d["route"] == "hard" and d["level"] == "hard"
    assert "auto:hard" in d["reason"] and m.calls == []


def test_auto_fast_never_uses_the_strong_model():
    (out, d), _ = run({**chat({"role": "user", "content": "hard: find out why it crashes"}), "model": "auto:fast"})
    assert out["model"] == R.DEFAULTS["fast"] and d["route"] == "easy" and d["level"] == "fast"
    assert "capped at easy by auto:fast" in d["reason"]
    # a plain question can still go to the chat model
    (out, d), _ = run({**chat({"role": "user", "content": "chat: what does git stash pop do?"}, system="other"),
                       "model": "auto:fast"})
    assert out["model"] == R.DEFAULTS["chat"]


def test_auto_remote_answers_each_route_with_its_chatgpt_model_and_effort():
    remote = R.DEFAULTS["remote"]
    (out, d), _ = run({**chat({"role": "user", "content": "hard: find out why it crashes"}), "model": "auto:remote"})
    assert out["model"] == remote["hard"]["model"] and out["reasoning_effort"] == "high" and d["level"] == "remote"
    assert "auto:remote" in d["reason"]
    (out, _), _ = run({**chat({"role": "user", "content": "easy: rename it"}, system="s2"), "model": "auto:remote"})
    assert out["model"] == remote["easy"]["model"] and out["reasoning_effort"] == "low"
    # a plain question goes to the small ChatGPT model, and keeps its tools (it can use them)
    (out, d), _ = run({**chat({"role": "user", "content": "chat: what does git stash pop do?"}, system="s3"),
                       "model": "odysseus:auto:remote", **TOOLS})
    assert out["model"] == remote["chat"]["model"] and out["reasoning_effort"] == "none" and out.get("tools")


def test_auto_remote_keeps_the_clients_effort_and_falls_back_when_chatgpt_is_offline():
    (out, _), _ = run({**chat({"role": "user", "content": "hard: design it"}), "model": "auto:remote",
                       "reasoning_effort": "max"})
    assert out["reasoning_effort"] == "max"
    (out, d), _ = run({**chat({"role": "user", "content": "hard: design it"}, system="s2"), "model": "auto:remote"},
                      url=lambda m: "http://offline" if m.startswith("chatgpt:") else "http://" + m)
    assert out["model"] == R.DEFAULTS["fallback"][0] and "offline" in d["reason"] and "reasoning_effort" not in out


def test_remote_settings_can_name_just_one_model():
    cfg = {"remote": {"hard": "chatgpt:gpt-6-astra"}}
    assert R.remote_pick(cfg, "chat") == R.remote_pick(cfg, "hard") == {"model": "chatgpt:gpt-6-astra", "effort": None}
    assert R.remote_pick({"remote": {"easy": {"model": "x:y", "effort": "LOUD"}}}, "easy") == {"model": "x:y", "effort": None}
    assert R.level_of("auto:remote") == "remote" and "auto:remote" in [m for m, _ in R.model_ids()]


_REAL_REACHABLE = R._reachable      # taken at import: the autouse fixture swaps in a stub for each test


def test_an_add_on_endpoint_counts_as_reachable(monkeypatch):
    # mod://chatgpt/v1 has no host: it was looked up as the host "chatgpt", always failed, and auto:remote never
    # reached ChatGPT (2026-11-01).
    import socket
    tried = []

    def no_network(*a, **k):
        tried.append(a)
        raise OSError("no such host")
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(R, "_online", {})
    assert _REAL_REACHABLE("mod://chatgpt/v1") is True
    assert not tried                                     # no socket for an add-on
    assert _REAL_REACHABLE("http://100.102.86.125:11434/v1") is False   # a real server is still checked
    assert tried


# ── models turned off for auto ("disabled") ───────────────────────────────

def _disable(tmp_path, *ids, **more):
    (tmp_path / "gateway_router.json").write_text(json.dumps({"disabled": list(ids), **more}))


def test_a_disabled_hard_model_at_remote_falls_back_to_easy_with_the_hard_effort(clean):
    sol, terra = R.DEFAULTS["remote"]["hard"]["model"], R.DEFAULTS["remote"]["easy"]["model"]
    _disable(clean, sol)
    (out, d), _ = run({**chat({"role": "user", "content": "hard: find out why it crashes"}), "model": "auto:remote"})
    assert out["model"] == terra and out["reasoning_effort"] == "high"
    assert f"{sol} is turned off for auto" in d["reason"]


def test_remote_falls_through_to_chat_then_to_the_local_fallback_list(clean):
    r = R.DEFAULTS["remote"]
    _disable(clean, r["hard"]["model"], r["easy"]["model"])
    (out, d), _ = run({**chat({"role": "user", "content": "hard: design it"}), "model": "auto:remote"})
    assert out["model"] == r["chat"]["model"] and out["reasoning_effort"] == "high"
    _disable(clean, *[v["model"] for v in r.values()])
    (out, d), _ = run({**chat({"role": "user", "content": "hard: design it"}, system="s2"), "model": "auto:remote"})
    assert out["model"] == R.DEFAULTS["fallback"][0] and "reasoning_effort" not in out


def test_remote_easy_prefers_the_weaker_route_over_the_stronger():
    r = R.DEFAULTS["remote"]
    got = R.remote_pick({"remote": r, "disabled": [r["easy"]["model"]]}, "easy")
    assert got["model"] == r["chat"]["model"] and got["effort"] == "low"


def test_a_disabled_strong_model_goes_to_the_fallback_list(clean):
    _disable(clean, R.DEFAULTS["strong"], long=[])
    (out, d), _ = run(chat({"role": "user", "content": "hard: find out why it crashes"}))
    assert out["model"] == R.DEFAULTS["fallback"][0]
    assert f"{R.DEFAULTS['strong']} is turned off for auto" in d["reason"]


def test_a_disabled_chat_model_uses_the_fast_one(clean):
    _disable(clean, R.DEFAULTS["chat"])
    (out, d), _ = run(chat({"role": "user", "content": "chat: what does rebase do?"}))
    assert out["model"] == R.DEFAULTS["fast"] and "turned off" in d["reason"]


def test_a_disabled_long_context_model_is_never_used(clean):
    _disable(clean, R.DEFAULTS["strong"])
    big = {"role": "user", "content": "hard: " + "x" * 400_000}
    (out, d), _ = run(chat(big))
    assert d.get("error") and d["model"] == ""


def test_everything_disabled_is_the_no_model_error(clean):
    _disable(clean, R.DEFAULTS["strong"], R.DEFAULTS["fast"], *R.DEFAULTS["fallback"])
    (out, d), _ = run(chat({"role": "user", "content": "hard: find out why it crashes"}))
    assert d["status"] == 503 and d["code"] == "model_unavailable" and d["model"] == ""
    assert "turned off for auto" in d["error"]


def test_disabled_helpers(clean):
    _disable(clean, "x:tiebreaker", tiebreak="x:tiebreaker")
    (out, d), models = run(chat({"role": "user", "content": "somewhere in the middle"}))
    assert out["model"] == R.DEFAULTS["strong"] and "tiebreaker is turned off" in d["how"]
    assert "x:tiebreaker" not in models.calls
    _disable(clean, R.DEFAULTS["describer"])
    img = {"role": "user", "content": [{"type": "text", "text": "easy: what is this"},
                                       {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}
    (out, d), models = run(chat(img, system="s2"), vision=lambda m: False)
    assert R.DEFAULTS["describer"] not in models.calls
    assert "could not be described" in json.dumps(out["messages"])
    _disable(clean, R.DEFAULTS["embed_via"])
    (out, d), _ = run(chat({"role": "user", "content": "easy: hi"}, system="s3"))
    assert out["model"] == R.DEFAULTS["strong"] and "embeddings unavailable" in d["how"]


# ── per-session stats ─────────────────────────────────────────────────────

def test_session_ids_from_headers():
    assert R.session_ids({"x-opencode-session-id": "ses_abc123", "x-opencode-parent-session-id": "ses_par9"}) == ("ses_abc123", "ses_par9")
    assert R.session_ids({"x-session-id": "ses_fallback1"}) == ("ses_fallback1", None)
    assert R.session_ids({"x-opencode-session-id": "ses_a", "x-session-id": "ses_b"})[0] == "ses_a"
    for bad in ("", "abc", "ses_", "ses_a b", "ses_../x", "ses_" + "a" * 81, "ses_a\n"):
        assert R.session_ids({"x-opencode-session-id": bad, "x-opencode-parent-session-id": bad}) == (None, None)
    assert R.session_ids({"x-opencode-session-id": "bad", "x-session-id": "ses_ok"})[0] == "ses_ok"


def test_the_decision_log_records_the_session_ids_only(clean):
    async def url(m):
        return "http://" + m

    async def sees(m):
        return True
    asyncio.run(R.route(chat({"role": "user", "content": "easy: secret words"}), "jaron", Models(), embed=fake_embed,
                        reachable=url, supports_images=sees, session="ses_one", parent="ses_up"))
    line = (clean / "logs" / "gateway_router.jsonl").read_text()
    row = json.loads(line)
    assert row["session"] == "ses_one" and row["parent"] == "ses_up" and "secret" not in line


FIXTURE = [
    {"at": 1, "session": "ses_a", "model": "chatgpt:gpt-6.1-sol", "route": "hard", "level": "remote", "how": "embeddings",
     "reason": "hard (embeddings); auto:remote, chatgpt:gpt-6.1-sol at high effort", "tokens": 100},
    {"at": 2, "session": "ses_a", "model": "chatgpt:gpt-6.1-terra", "route": "easy", "level": "remote", "how": "kept",
     "reason": "easy (kept); auto:remote, chatgpt:gpt-6.1-terra at low effort", "tokens": 200},
    {"at": 3, "session": "ses_a", "model": "chatgpt:gpt-6.1-terra", "route": "hard", "level": "remote", "how": "kept",
     "reason": "hard (kept); auto:remote, chatgpt:gpt-6.1-terra at high effort", "tokens": 300},
    {"at": 4, "session": "ses_kid", "parent": "ses_a", "model": "desktop-jaron:qwen3:8b", "route": "easy", "level": "default",
     "how": "x", "reason": "easy", "tokens": 5},
    {"at": 5, "session": "ses_b", "model": "other", "route": "chat", "level": "default", "how": "x", "reason": "y", "tokens": 1},
]


def test_aggregation_of_one_session():
    got = R.aggregate_session(FIXTURE, "ses_a")
    assert got["session"] == "ses_a" and got["requests"] == 3
    assert got["models"] == [{"model": "chatgpt:gpt-6.1-terra", "count": 2, "share": 0.6667},
                             {"model": "chatgpt:gpt-6.1-sol", "count": 1, "share": 0.3333}]
    assert got["routes"] == {"hard": 2, "easy": 1}
    assert got["last"] == {"at": 3, "model": "chatgpt:gpt-6.1-terra", "route": "hard", "level": "remote", "effort": "high",
                           "how": "kept", "reason": FIXTURE[2]["reason"], "tokens": 300}
    assert got["children"] == {"requests": 1, "models": [{"model": "desktop-jaron:qwen3:8b", "count": 1, "share": 1.0}]}
    assert R.aggregate_session(FIXTURE, "ses_none") == {"session": "ses_none", "requests": 0, "models": [], "routes": {},
                                                        "last": None, "children": {"requests": 0, "models": []}}


def test_the_log_is_read_from_the_end_and_cached_by_size_and_mtime(clean, monkeypatch):
    (clean / "logs").mkdir()
    p = clean / "logs" / "gateway_router.jsonl"
    p.write_text("not json\n" + "".join(json.dumps(r) + "\n" for r in FIXTURE))
    assert R.session_stats("ses_a")["requests"] == 3
    first = R._stats_cache["rows"]
    assert R.session_stats("ses_b")["requests"] == 1 and R._stats_cache["rows"] is first      # no re-read
    with open(p, "a") as f:
        f.write(json.dumps({"at": 6, "session": "ses_a", "model": "m", "route": "easy"}) + "\n")
    assert R.session_stats("ses_a")["requests"] == 4
    monkeypatch.setattr(R, "STATS_MAX_LINES", 2)
    R._stats_cache["key"] = None
    assert R.session_stats("ses_a")["requests"] == 1       # only the newest 2 lines
    p.unlink()
    assert R.session_stats("ses_a")["requests"] == 0


def test_auto_remote_in_a_call_keeps_a_plain_question_on_the_fast_model_even_with_tools():
    # An Odysseus chat turn has tools, which reaches the router as no_chat, and a plain question then moves up.
    # In a call on auto:remote it stays on Luna, which takes tools: the call only hands the work to another agent.
    q = {"role": "user", "content": "chat: what does a rebase do?"}
    (out, d), _ = run({**chat(q), "model": "auto:remote"}, no_chat="this turn uses tools", cap_easy=True)
    assert out["model"] == R.DEFAULTS["remote"]["chat"]["model"] and d["route"] == "chat"
    # outside a call, and at the other levels, nothing changes
    (out, d), _ = run({**chat(q, system="s2"), "model": "auto:remote"}, no_chat="this turn uses tools")
    assert d["route"] == "easy"
    (out, d), _ = run(chat(q, system="s3"), no_chat="this turn uses tools", cap_easy=True)
    assert d["route"] == "easy"


def test_a_call_turn_never_uses_the_strong_model_but_the_chat_keeps_its_label():
    hard = chat({"role": "user", "content": "hard: find out why the whole site build crashes"}, system="call")
    (out, d), _ = run({**hard, "model": "auto:remote"}, cap_easy=True)
    assert out["model"] == R.DEFAULTS["remote"]["easy"]["model"] and d["route"] == "easy" and d["label"] == "hard"
    assert "capped at easy by the voice call" in d["reason"]
    (out, d), _ = run({**chat({"role": "user", "content": "hard: find out why the whole site build crashes"}, system="nocall"),
                       "model": "auto:remote"})
    assert out["model"] == R.DEFAULTS["remote"]["hard"]["model"]
    # auto:hard asked for the strong model: a call does not override that
    (out, d), _ = run({**chat({"role": "user", "content": "anything"}, system="hardcall"), "model": "auto:hard"},
                      cap_easy=True)
    assert d["route"] == "hard"


def test_a_message_seen_before_is_not_embedded_again(monkeypatch):
    # 2026-11-29: each new chat message cost an embedding call (about 0.4 s) before the model was asked. Short
    # replies come up again and again across chats; their embedding is kept (only for the real embedder).
    asked = []

    async def counting_embed(cfg, owner, texts):
        asked.append(list(texts))
        return await fake_embed(texts)
    monkeypatch.setattr(R, "_embed", counting_embed)
    cfg = R.config()
    first = asyncio.run(R.classify(cfg, "jaron", "easy: rename this", Models()))
    n = len(asked)
    second = asyncio.run(R.classify(cfg, "jaron", "easy: rename this", Models()))
    assert second == first and len(asked) == n               # no embedding call the second time
    asyncio.run(R.classify(cfg, "jaron", "hard: something new", Models()))
    assert len(asked) == n + 1
    # A caller's own embedder is always asked.
    own = []

    async def own_embed(texts):
        own.append(texts)
        return await fake_embed(texts)
    asyncio.run(R.classify(cfg, "jaron", "easy: rename this", Models(), embed=own_embed))
    assert own == [["easy: rename this"]]


def test_one_model_for_every_route_keeps_its_tools(monkeypatch):
    # when the chat route points at the same model as fast and strong, a plain question must keep its tools
    same = R.DEFAULTS["fast"]
    monkeypatch.setitem(R.DEFAULTS, "chat", same)
    monkeypatch.setitem(R.DEFAULTS, "strong", same)
    (out, d), _ = run({**chat({"role": "user", "content": "chat: what does git stash pop do?"}), **TOOLS})
    assert out["model"] == same and out["tools"] and out["tool_choice"] == "auto"


def test_an_embeddings_endpoint_that_does_not_connect_is_skipped_for_a_while(monkeypatch):
    """A dead embeddings endpoint costs one short connect attempt, then auto skips it instead of waiting each time."""
    import httpx
    from src import openai_gateway as gw
    R._embed_down_until.clear()
    monkeypatch.setattr(gw, "resolve", lambda model, owner: ("http://pc.invalid:11434/api/chat", {}, "m", None))
    calls = []

    async def no_connect(httpx_mod, url, headers, cfg, texts):
        calls.append(url)
        raise httpx.ConnectTimeout("no route")

    monkeypatch.setattr(R, "_embed_post", no_connect)
    cfg = {"embed_via": "desktop-jaron:qwen3:8b", "embed_model": "e"}
    with pytest.raises(httpx.ConnectTimeout):
        asyncio.run(R._embed(cfg, "jaron", ["hi"]))
    with pytest.raises(R.EmbeddingsDown):
        asyncio.run(R._embed(cfg, "jaron", ["hi again"]))
    assert len(calls) == 1
    # after the quiet period it is tried again
    R._embed_down_until["desktop-jaron:qwen3:8b"] = 0.0
    with pytest.raises(httpx.ConnectTimeout):
        asyncio.run(R._embed(cfg, "jaron", ["later"]))
    assert len(calls) == 2
    R._embed_down_until.clear()


def test_embeddings_connect_quickly():
    assert R.EMBED_CONNECT_S <= 5


# ── windows: the prompt must fit, sticky or not; out of memory; never the cloud for plain auto ─────────

MOE, BACKUP, LAB = "moe:unrestricted", "box3090:qwen3.8-27b", "a-liberty-11435:qwen3.8:27b"


def _subagent_first(tmp_path, **more):
    """Like the settings of 2026-12-03: one model for every route with a 64k window, the 3090 as the backup."""
    cfg = {"strong": MOE, "fast": MOE, "chat": "", "long": [BACKUP, LAB], "fallback": [BACKUP, LAB],
           "context": {**R.DEFAULTS["context"], "unrestricted": 65536}, **more}
    (tmp_path / "gateway_router.json").write_text(json.dumps(cfg))


def _sized(tokens, text="hard: list the tasks"):
    return text + " " + "x" * int(tokens * 3.5)


def test_a_kept_route_yields_when_the_prompt_no_longer_fits(clean):
    _subagent_first(clean)
    first = {"role": "user", "content": "hard: find out why it crashes"}
    (out, d), _ = run(chat(first))
    assert out["model"] == MOE and d["route"] == "hard"
    # the next step of the same conversation is about 60k tokens: past moe's window (65536 less a tenth, with 4096 for the answer)
    grown = chat(first, {"role": "assistant", "content": "x" * int(60_000 * 3.5)},
                 {"role": "tool", "tool_call_id": "1", "content": "ok"})
    (out, d), _ = run(grown)
    assert d["how"] == "kept for this conversation" and d["label"] == "hard"
    assert out["model"] == BACKUP and not d.get("error")
    assert "too long for hard's model" in d["reason"] and f"{MOE} reads at most 58982 tokens" in d["reason"]
    assert f"{BACKUP} reads it" in d["reason"]


def test_max_prompt_is_read_by_model_id_endpoint_slug_or_name():
    assert R.max_prompt_of({"max_prompt": {LAB: 1000}}, LAB) == 1000
    assert R.max_prompt_of({"max_prompt": {"a-liberty-11435": 2000}}, LAB) == 2000
    assert R.max_prompt_of({"max_prompt": {"qwen3.8": 3000}}, LAB) == 3000
    assert R.max_prompt_of({"max_prompt": {}}, LAB) is None
    assert R.window_of({"context": {"qwen3.8:27b": 262144}, "max_prompt": {"a-liberty-11435": 49152}}, LAB) == 49152


def test_too_long_for_every_local_model_fails_fast_with_the_size(clean):
    _subagent_first(clean, max_prompt={"box3090": 32768, "a-liberty-11435": 32768})
    (out, d), m = run(chat({"role": "user", "content": _sized(60_000)}))
    assert d["status"] == 400 and d["code"] == "context_length_exceeded" and d["model"] == ""
    assert f"prompt of {d['tokens']} tokens is larger than any local model's window (max 58982" in d["error"]


def test_a_model_that_ran_out_of_memory_is_not_sent_that_size_again(clean, monkeypatch):
    _subagent_first(clean)
    assert R.is_oom('{"error":{"message":"ROCm error: out of memory\\n  current device: 0"}}')
    assert R.is_oom(b"CUDA error: out of memory") and R.is_oom("hipErrorOutOfMemory")
    assert not R.is_oom('{"error":{"message":"rate limited"}}')
    payload = chat({"role": "user", "content": _sized(40_000)})
    (out, d), _ = run(payload)
    assert out["model"] == MOE
    R.note_oom(MOE, d["tokens"])
    R._sticky.clear()
    (out, d), _ = run(payload)
    assert out["model"] == BACKUP and f"{MOE} ran out of memory on a prompt this long lately" in d["reason"]
    small = chat({"role": "user", "content": _sized(5_000)}, system="other")
    (out, d), _ = run(small)
    assert out["model"] == MOE                         # a smaller prompt still goes to it
    t = R.time.time()
    monkeypatch.setattr(R.time, "time", lambda: t + 3600)    # after oom_ttl_s it is tried again
    R._sticky.clear()
    (out, d), _ = run(payload)
    assert out["model"] == MOE


def test_plain_auto_never_uses_a_cloud_model(clean):
    terra = R.DEFAULTS["remote"]["easy"]["model"]
    _subagent_first(clean, long=[terra, BACKUP], fallback=[terra, BACKUP])
    (out, d), _ = run(chat({"role": "user", "content": "hard: fix it"}), url=lambda m: "http://offline" if m == MOE else "http://" + m)
    assert out["model"] == BACKUP and f"{terra} is a cloud model, used only by auto:remote" in d["reason"]
    (out, d), _ = run(chat({"role": "user", "content": _sized(60_000)}, system="s2"))
    assert out["model"] == BACKUP
    _subagent_first(clean, long=[terra], fallback=[terra])
    (out, d), _ = run(chat({"role": "user", "content": _sized(60_000)}, system="s3"))
    assert d["code"] == "context_length_exceeded" and d["model"] == ""
    # auto:remote is unchanged: its own models
    (out, d), _ = run({**chat({"role": "user", "content": "hard: design it"}, system="s4"), "model": "auto:remote"})
    assert out["model"] == R.DEFAULTS["remote"]["hard"]["model"]
