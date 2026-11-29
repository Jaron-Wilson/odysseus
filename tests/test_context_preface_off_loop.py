"""The chat's context preface is built off the event loop, its lookups side by side.

Profiled 2026-11-29: before the model was called, each turn spent about a
second on memory search and document search (each embeds the message and asks
Chroma) and the like, all inside ``build_context_preface`` called straight
from the async ``build_chat_context``. The event loop stood still meanwhile,
so every other chat's stream and every page request waited too.

Here the Chroma-backed lookups are stand-ins that sleep like a Chroma call.
"""
import asyncio
import time
from types import SimpleNamespace

import pytest

from routes import chat_helpers
from src.chat_processor import ChatProcessor

LOOKUP_S = 0.15


class _Memory:
    def __init__(self):
        self.bumped = []

    def load(self, owner=None):
        return [
            {"id": "p1", "text": "The user is called Sam.", "pinned": True, "category": "identity"},
            {"id": "m1", "text": "Sam prints PLA on a Bambu P1S printer", "category": "fact", "timestamp": time.time()},
            {"id": "m2", "text": "Sam likes green tea", "category": "preference", "timestamp": time.time()},
        ]

    def increment_uses(self, ids):
        self.bumped.extend(ids)


class _Vector:
    healthy = True

    def search(self, message, k=10):
        time.sleep(LOOKUP_S)                       # embed + Chroma query
        return [{"memory_id": "m1", "score": 0.9}]


class _Rag:
    def search(self, message, k=5, owner=None):
        time.sleep(LOOKUP_S)                       # embed + Chroma query
        return [{"document": "Printer manual: use 210C for PLA.", "similarity": 0.8,
                 "metadata": {"filename": "p1s.pdf"}}]


class _Skills:
    def index_for(self, owner=None):
        return [{"name": "slicer", "category": "printing", "description": "Slice a model"}]


def _processor():
    return ChatProcessor(memory_manager=_Memory(), personal_docs_manager=SimpleNamespace(rag_manager=_Rag()),
                         memory_vector=_Vector(), skills_manager=_Skills())


_KW = dict(message="What temperature for PLA on my printer?", session=None, use_rag=True, use_memory=True,
           preset_system_prompt="You are Odysseus.", owner="sam", agent_mode=True, use_skills=True)


def test_the_async_build_gives_the_same_preface_as_the_sync_one():
    sync_p = _processor()
    preface, rag, web, = sync_p.build_context_preface(**_KW)
    used_sync = sync_p._last_used_memories
    apreface, arag, aweb, used = asyncio.run(_processor().abuild_context_preface(**_KW))
    assert apreface == preface
    assert arag == rag and aweb == web == []
    assert used == used_sync
    assert [u["type"] for u in used] == ["pinned", "recalled"]
    # The order is fixed: head, memory, documents, skills.
    labels = [m["content"][:40] for m in preface]
    assert labels[0] == "You are Odysseus."
    assert any("retrieved documents" in m["content"] for m in preface)
    assert "available skills index" in preface[-1]["content"]


def test_the_lookups_run_side_by_side_and_the_loop_keeps_running():
    async def main():
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.01)

        t = asyncio.create_task(ticker())
        t0 = time.perf_counter()
        out = await chat_helpers._build_preface_off_loop(_processor(), dict(_KW))
        took = time.perf_counter() - t0
        stop = True
        await t
        return out, took, ticks

    (preface, rag, _web, used), took, ticks = asyncio.run(main())
    assert rag and used
    # Two lookups of LOOKUP_S each: side by side, well under their sum.
    assert took < 2 * LOOKUP_S * 0.85, took
    # The loop ran other work meanwhile (it would tick about once if blocked).
    assert ticks >= 5, ticks


def test_a_processor_with_only_the_sync_method_runs_it_in_a_thread():
    calls = []

    def build(**kw):
        calls.append(kw["message"])
        time.sleep(LOOKUP_S)
        return [{"role": "system", "content": "sys"}], [], []

    proc = SimpleNamespace(build_context_preface=build, _last_used_memories=[{"text": "x"}])

    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            for _ in range(100):
                ticks += 1
                await asyncio.sleep(0.01)

        t = asyncio.create_task(ticker())
        out = await chat_helpers._build_preface_off_loop(proc, {"message": "hi"})
        t.cancel()
        return out, ticks

    (preface, rag, web, used), ticks = asyncio.run(main())
    assert calls == ["hi"] and preface[0]["content"] == "sys" and used == [{"text": "x"}]
    assert ticks >= 5


def test_two_chats_building_at_once_keep_their_own_used_memories():
    proc = _processor()

    async def main():
        a = proc.abuild_context_preface(**dict(_KW, use_memory=True))
        b = proc.abuild_context_preface(**dict(_KW, use_memory=False))
        return await asyncio.gather(a, b)

    (_, _, _, used_a), (_, _, _, used_b) = asyncio.run(main())
    assert len(used_a) == 2 and used_b == []


@pytest.mark.parametrize("flag", ["use_memory", "use_rag"])
def test_turning_a_lookup_off_skips_it(flag):
    proc = _processor()
    preface, rag, _web, used = asyncio.run(proc.abuild_context_preface(**dict(_KW, **{flag: False})))
    if flag == "use_memory":
        assert used == [] and rag
    else:
        assert rag == [] and used
