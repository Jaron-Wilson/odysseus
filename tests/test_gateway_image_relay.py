"""Images for text-only models (src/gateway_router.py describe_images / relay_images): every image part shape is
found, descriptions are cached by image, a cap on new descriptions, OCR only when tesseract is there, the settings
lists for what a model reads, and a model asked for by name. No network: the model calls are stand-ins."""
import asyncio
import json

import pytest

from src import gateway_router as R

PNG = "data:image/png;base64,AAAA"


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    import src.constants as const
    monkeypatch.setattr(const, "DATA_DIR", str(tmp_path))
    R._vision.clear()
    monkeypatch.setattr(R, "_tesseract", lambda: None)
    yield tmp_path


def settings(tmp_path, **values):
    (tmp_path / "gateway_router.json").write_text(json.dumps(values))


class Describer:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    async def __call__(self, model_id, messages, owner, max_tokens):
        self.calls.append((model_id, messages))
        if self.fail:
            raise OSError("describer offline")
        return f"<think>hm</think>a screenshot #{len(self.calls)}\nVisible text: KeyError: x"


def user(*parts):
    return {"role": "user", "content": list(parts)}


def text(t):
    return {"type": "text", "text": t}


def img(url=PNG):
    return {"type": "image_url", "image_url": {"url": url}}


def describe(messages, complete, **cfg):
    return asyncio.run(R.describe_images({**R.DEFAULTS, **cfg}, "jaron", messages, complete))


def test_every_image_shape_is_found_and_read_as_a_url():
    shapes = [
        img(),
        {"type": "image_url", "image_url": PNG},                       # url given as a plain string
        {"type": "input_image", "image_url": PNG},                     # OpenAI Responses
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "BBBB"}},   # Anthropic
        {"type": "image", "source": {"type": "url", "url": "https://x.test/a.png"}},
    ]
    assert [R.image_url_of(p) for p in shapes] == [PNG, PNG, PNG, "data:image/jpeg;base64,BBBB", "https://x.test/a.png"]
    assert R._images_in([user(text("hi"), *shapes)]) == 5
    # the token estimate counts none of the image data as text
    assert "BBBB" not in json.dumps(R._without_images([user(*shapes)]))


def test_images_become_marked_descriptions_with_their_text():
    d = Describer()
    out, n, fresh = describe([user(text("what does this error say?"), img())], d)
    assert (n, fresh) == (1, 1)
    part = out[0]["content"][1]
    assert part["type"] == "text"
    assert part["text"].startswith(f"[image 1 (ref {R.image_ref(PNG)}), described by {R.DEFAULTS['describer']}: ")
    assert "Visible text: KeyError: x" in part["text"] and "<think>" not in part["text"]
    prompt = d.calls[0][1][0]["content"][0]["text"]
    assert "verbatim transcript" in prompt and "what does this error say?" in prompt


def test_descriptions_are_cached_by_image_across_turns():
    d = Describer()
    first = user(text("what is this?"), img())
    describe([first], d)
    out, n, fresh = describe([first, {"role": "assistant", "content": "a screenshot"},
                              user(text("and this one?"), img("data:image/png;base64,CCCC"))], d)
    assert (n, fresh) == (2, 1) and len(d.calls) == 2          # only the new image went to the describer
    assert "#1" in out[0]["content"][1]["text"] and "#2" in out[2]["content"][1]["text"]


def test_the_same_image_twice_in_one_request_is_described_once():
    d = Describer()
    out, n, fresh = describe([user(text("compare"), img(), img())], d)
    assert (n, fresh) == (2, 1) and len(d.calls) == 1
    assert out[0]["content"][1]["text"].startswith("[image 1 ") and out[0]["content"][2]["text"].startswith("[image 2 ")


def test_at_most_max_images_new_descriptions_newest_first():
    d = Describer()
    urls = [f"data:image/png;base64,{c * 4}" for c in "ABCD"]
    out, n, fresh = describe([user(text("q"), *[img(u) for u in urls])], d, max_images=2)
    assert (n, fresh) == (4, 2)
    texts = [p["text"] for p in out[0]["content"][1:]]
    assert "more than 2 new images" in texts[0] and "more than 2 new images" in texts[1]
    assert "described by" in texts[2] and "described by" in texts[3]


def test_the_cache_survives_two_writers(clean):
    R._desc_save({"a": "1"})
    R._desc_save({"b": "2"})
    assert R._desc_cache() == {"a": "1", "b": "2"}


def test_a_failed_describer_falls_back_to_ocr_only_when_tesseract_is_installed(monkeypatch):
    out, _n, fresh = describe([user(text("q"), img())], Describer(fail=True))
    assert fresh == 0 and "could not be described: OSError" in out[0]["content"][1]["text"]

    monkeypatch.setattr(R, "_tesseract", lambda: "/usr/bin/tesseract")

    async def ocr(url):
        return "Traceback: KeyError: x"
    monkeypatch.setattr(R, "_ocr", ocr)
    out, _n, fresh = describe([user(text("q"), img())], Describer(fail=True))
    assert fresh == 0 and "text read by OCR: Traceback: KeyError: x" in out[0]["content"][1]["text"]
    # turned off in the settings: no OCR
    out, _n, _f = describe([user(text("q"), img())], Describer(fail=True), ocr_fallback=False)
    assert "OCR" not in out[0]["content"][1]["text"]


def test_ocr_reads_only_data_urls(monkeypatch):
    monkeypatch.setattr(R, "_tesseract", lambda: "/usr/bin/tesseract")
    with pytest.raises(RuntimeError):
        R._ocr_sync("https://x.test/a.png")


def test_no_describer_set_is_a_note_not_a_crash():
    out, _n, fresh = describe([user(text("q"), img())], Describer(), describer="")
    assert fresh == 0 and "could not be described" in out[0]["content"][1]["text"]


def test_settings_lists_decide_what_a_model_reads(clean, monkeypatch):
    from src import openai_gateway as gw
    monkeypatch.setattr(gw, "resolve", lambda *a: (_ for _ in ()).throw(AssertionError("the server is not asked")))
    settings(clean, text_only=["subagent-moe:unrestricted"], vision=["gemma4:26b"])
    assert asyncio.run(R._supports_images("subagent-moe:unrestricted", "jaron")) is False
    assert asyncio.run(R._supports_images("a-liberty-11435:gemma4:26b", "jaron")) is True


def test_a_llama_server_without_vision_says_so_in_props(clean, monkeypatch):
    import httpx
    from src import openai_gateway as gw
    monkeypatch.setattr(gw, "resolve", lambda m, o: ("http://moe.test:11438/v1/chat/completions", {}, "unrestricted", False))

    def handler(request):
        if request.url.path == "/api/show":
            return httpx.Response(404)
        assert request.url.path == "/props"
        return httpx.Response(200, json={"modalities": {"vision": False, "audio": False}})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert asyncio.run(R._supports_images("subagent-moe:unrestricted", "jaron")) is False


def run_relay(payload, sees, complete):
    async def supports(mid):
        return sees(mid)
    return asyncio.run(R.relay_images(payload, "jaron", complete, supports_images=supports))


def test_a_model_asked_for_by_name_gets_its_images_described(clean):
    d = Describer()
    payload = {"model": "desktop-jaron:qwen3:8b", "messages": [user(text("what is this?"), img())]}
    out, info = run_relay(payload, lambda m: False, d)
    assert info["images"] == 1 and info["described"] == 1 and "described by" in info["reason"]
    assert out["messages"][0]["content"][1]["type"] == "text" and out["model"] == "desktop-jaron:qwen3:8b"
    assert payload["messages"][0]["content"][1]["type"] == "image_url"       # the caller's payload is not changed


def test_relay_leaves_vision_models_and_the_switches_alone(clean):
    d = Describer()
    payload = {"model": "desktop-jaron:qwen2.5vl:7b", "messages": [user(text("q"), img())]}
    assert run_relay(payload, lambda m: True, d) == (payload, None)
    no_images = {"model": "x:y", "messages": [user(text("q"))]}
    assert run_relay(no_images, lambda m: False, d) == (no_images, None)
    settings(clean, describe_direct=False)
    assert run_relay(payload, lambda m: False, d) == (payload, None)
    settings(clean, describe_images=False)
    assert run_relay(payload, lambda m: False, d) == (payload, None)
    assert d.calls == []


def test_auto_with_describing_off_sends_images_as_they_are(clean):
    settings(clean, describe_images=False)
    msg = user(text("easy: what does this error say?"), img())

    async def embed(texts):
        return [[1.0, 0.0] for _ in texts]

    async def reach(mid):
        return "http://" + mid

    async def sees(mid):
        return False
    d = Describer()
    out, dec = asyncio.run(R.route({"model": "auto:fast", "messages": [msg]}, "jaron", d, embed=embed,
                                   reachable=reach, supports_images=sees))
    assert out["messages"][-1]["content"][1]["type"] == "image_url" and dec["described"] == 0
    assert all(m != R.DEFAULTS["describer"] for m, _ in d.calls)
