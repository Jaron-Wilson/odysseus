"""OpenAI-compatible gateway: GET /v1/models, POST /v1/chat/completions and POST /v1/audio/speech.

Point any OpenAI-compatible client at ``<odysseus>/v1`` with a ``ody_`` API token (Settings > API tokens, "chat" scope)
and it can use every chat model added in Settings > Models. The model list and routing are in src/openai_gateway.py;
this file only checks the token and gets the answer back to the caller: passed straight through for servers that speak
the OpenAI format, or translated (src/openai_translate.py) for Anthropic, ChatGPT sign-in, Copilot, native Ollama and
add-on models, which go through the same provider code a chat turn uses.
Speech (text to speech) uses the same token and the same "chat" scope; src/gateway_speech.py sends it through
Odysseus's TTS service, so the voice, fallback and cache settings of the web app apply.
Requests are never logged with their content, and the caller's token is never sent upstream.
Every chat request is counted in <data>/gateway_usage.db (src/gateway_usage.py): who, the model asked for, the model it
resolved to, tokens, latency. The resolved model is also in the X-Odysseus-Model response header, and for auto it is
the ``model`` of the response (and of every streamed chunk), as OpenRouter does it.
Refusal fallback (src/refusal_fallback.py, off by default): when a paired model refuses a clean, direct request from an
allowed owner, the same request is re-sent to the model's abliterated twin, behind the same input and output guard;
the response then says so in X-Odysseus-Fallback.
"""
import asyncio
import json
import logging
import time

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from src import gateway_router as auto_router
from src import gateway_speech as speech
from src import gateway_usage as usage_log
from src import openai_gateway as gw
from src import refusal_fallback as fallback
from src.openai_translate import Translator
from src.auth_helpers import effective_user

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_S = 15
READ_TIMEOUT_S = 900     # a long generation on a slow local model can be quiet for a while


def _error(status: int, message: str, code: str = None):
    kind = "invalid_request_error" if status < 500 else "api_error"
    return JSONResponse(status_code=status, content={"error": {"message": message, "type": kind, "code": code}})


def _allowed(request: Request) -> bool:
    """A bearer token needs the chat scope; a signed-in browser session is fine."""
    if getattr(request.state, "api_token", False):
        return "chat" in set(getattr(request.state, "api_token_scopes", []) or [])
    return True


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S), follow_redirects=False)


def _llm_stream(*args, **kwargs):
    """Odysseus's provider layer; one place to replace in tests."""
    from src.llm_core import stream_llm
    return stream_llm(*args, **kwargs)


def _num(v, cast):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


async def _complete(model_id: str, messages: list, owner, max_tokens: int) -> str:
    """One short non-streamed answer from a gateway model, for the auto router's tiebreaker and image descriptions."""
    url, headers, model, translate = await asyncio.to_thread(gw.resolve, model_id, owner)
    if translate:
        tr = Translator(model)
        agen = _llm_stream(url, model, messages, headers=headers, owner=owner or None, max_tokens=max_tokens)
        try:
            async for chunk in agen:
                tr.feed(chunk)
        finally:
            try:
                await agen.aclose()
            except Exception:
                pass
        if tr.error and not tr.text:
            raise RuntimeError(tr.error["message"])
        return "".join(tr.text)
    client = _client()
    try:
        r = await client.post(url, headers=headers, json={"model": model, "messages": messages,
                                                          "max_tokens": max_tokens, "stream": False})
        r.raise_for_status()
        return str(((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    finally:
        await client.aclose()


async def _translated(url: str, headers: dict, model: str, payload: dict, owner, done=lambda: None, extra=None,
                      log=None):
    """Answer a request for a model that does not take a plain OpenAI request."""
    opts = payload.get("stream_options")
    tr = Translator(str(payload.get("model") or model), include_usage=isinstance(opts, dict) and bool(opts.get("include_usage")))
    kw = {"headers": headers, "owner": owner or None}
    if payload.get("tools"):
        kw["tools"] = payload["tools"]
    temp = _num(payload.get("temperature"), float)
    if temp is not None:
        kw["temperature"] = temp
    mt = _num(payload.get("max_completion_tokens") or payload.get("max_tokens"), int)
    if mt:
        kw["max_tokens"] = mt
    agen = _llm_stream(url, model, payload["messages"], **kw)
    closed = []

    def fin(status, error=None):
        if log:
            u = tr.usage or {}
            i, o = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
            log(status, {"prompt_tokens": i, "completion_tokens": o, "total_tokens": i + o} if i or o else None,
                len("".join(tr.text)), error)

    async def close():
        try:
            await agen.aclose()
        except Exception:
            pass
        if not closed:
            closed.append(True)
            done()

    if not payload.get("stream"):
        try:
            async for chunk in agen:
                tr.feed(chunk)
        finally:
            await close()
        if tr.error and not (tr.text or tr.calls):
            fin(tr.error["status"], tr.error["message"])
            return _error(tr.error["status"], tr.error["message"], "upstream_error")
        tr.finish()
        fin(200)
        return JSONResponse(tr.completion(), headers=extra or None)

    first = []
    try:
        async for chunk in agen:
            first = tr.feed(chunk)
            if tr.error and not tr.started:
                await close()
                fin(tr.error["status"], tr.error["message"])
                return _error(tr.error["status"], tr.error["message"], "upstream_error")
            if first:
                break
    except Exception:
        await close()
        fin(502, "no answer before output")
        logger.warning("gateway: translated stream failed before output")
        return _error(502, "the model did not answer", "upstream_unreachable")

    async def body():
        try:
            for line in first:
                yield line
            if not tr.done:
                async for chunk in agen:
                    for line in tr.feed(chunk):
                        yield line
                    if tr.done:
                        break
            for line in tr.finish():
                yield line
        finally:
            fin(502 if tr.error else 200, tr.error["message"] if tr.error else None)
            await close()
    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **(extra or {})})


async def _from_twin(twin_id: str, payload: dict, owner, want_stream: bool, extra: dict, state: dict, log, s: dict):
    """The twin's answer to a request the normal model refused, or None when the twin cannot be used or its answer
    is blocked by the output guard (the caller then returns the normal model's refusal)."""
    try:
        url, headers, model, translate = await asyncio.to_thread(gw.resolve, twin_id, owner)
    except LookupError:
        logger.warning("gateway: refusal fallback twin %s is not a gateway model", twin_id)
        return None
    if translate:
        return None
    body = fallback.twin_payload(payload, model, s)
    body["stream"] = False             # read whole, so the output guard sees the answer before the caller does
    body.pop("stream_options", None)
    auto_router.begin(twin_id)
    client = _client()
    try:
        r = await client.post(url, json=body, headers=headers)
        data = r.content
    except httpx.HTTPError as e:
        logger.warning("gateway: refusal fallback twin unreachable: %s", type(e).__name__)
        return None
    finally:
        await client.aclose()
        auto_router.end(twin_id)
    if r.status_code >= 400:
        logger.warning("gateway: refusal fallback twin answered %s", r.status_code)
        return None
    text, _ = fallback.completion_text(data)
    blocked = fallback.check_output(text)
    if blocked:
        logger.info("gateway: refusal fallback answer blocked by the output guard (%s)", blocked)
        return None
    state["resolved"] = twin_id
    state["reason"] = f"refusal fallback from {payload.get('model') or '?'}"[:300]
    extra = dict(extra, **{"X-Odysseus-Fallback": f"refusal -> {twin_id}".encode("ascii", "replace").decode(),
                           "X-Odysseus-Model": twin_id.encode("ascii", "replace").decode()})
    data, tok, chars = usage_log.rewrite_completion(data, twin_id)
    log(200, tok, chars)
    if not want_stream:
        return Response(content=data, status_code=200, media_type="application/json", headers=extra)
    # the caller asked for a stream: send the whole answer as one SSE chunk, then [DONE]
    try:
        j = json.loads(data)
        ch = (j.get("choices") or [{}])[0] or {}
        msg = ch.get("message") or {}
        delta = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("tool_calls"):
            delta["tool_calls"] = [dict(tc, index=i) for i, tc in enumerate(msg["tool_calls"])]
        chunk = {"id": j.get("id") or "fallback", "object": "chat.completion.chunk", "created": j.get("created") or 0,
                 "model": twin_id, "choices": [{"index": 0, "delta": delta, "finish_reason": ch.get("finish_reason") or "stop"}]}
        if j.get("usage"):
            chunk["usage"] = j["usage"]
        sse = b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]\n\n"
    except Exception:
        return None
    return Response(content=sse, status_code=200, media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **extra})


def setup_openai_gateway_routes() -> APIRouter:
    router = APIRouter(tags=["openai_gateway"])

    @router.get("/v1/models")
    async def list_models(request: Request):
        if not _allowed(request):
            return _error(403, "this token needs the 'chat' scope", "insufficient_scope")
        items = await asyncio.to_thread(gw.catalog, effective_user(request))
        data = [{"id": i["id"], "object": "model", "created": 0, "owned_by": i["endpoint_name"]} for i in items]
        if await asyncio.to_thread(auto_router.enabled):
            data[:0] = [{"id": mid, "object": "model", "created": 0, "owned_by": "Odysseus router", "description": what}
                        for mid, what in auto_router.model_ids()]
        try:
            data += await asyncio.to_thread(speech.catalog, effective_user(request))
        except Exception:
            logger.warning("gateway: could not list the speech models", exc_info=True)
        seen, merged = set(), []
        for m in data:                     # a chat model that happens to be called tts:<x> keeps its place
            if m["id"] not in seen:
                seen.add(m["id"])
                merged.append(m)
        return {"object": "list", "data": merged}

    @router.get("/v1/router/session/{session_id}")
    async def router_session(session_id: str, request: Request):
        """What the auto model did for one opencode session (and its sub-agents): requests, models by share, routes,
        the last decision. Counts only; no message content is in the log. An unknown session is all zeros."""
        if not _allowed(request):
            return _error(403, "this token needs the 'chat' scope", "insufficient_scope")
        if not auto_router.SESSION_RE.fullmatch(session_id):
            return _error(400, "not a session id", "invalid_session")
        return await asyncio.to_thread(auto_router.session_stats, session_id)

    @router.get("/v1/usage")
    async def usage(request: Request, days: int = 14):
        """The gateway's own usage log as JSON: totals and per day, resolved model, requested model and caller."""
        if not _allowed(request):
            return _error(403, "this token needs the 'chat' scope", "insufficient_scope")
        return await asyncio.to_thread(usage_log.summary, max(1, min(365, days)))

    @router.post("/v1/audio/speech")
    async def audio_speech(request: Request):
        """Text to speech, as OpenAI's: JSON {model, input, voice, response_format, speed, instructions} in, audio out."""
        if not _allowed(request):
            return _error(403, "this token needs the 'chat' scope", "insufficient_scope")
        try:
            body = await request.json()
        except Exception:
            return _error(400, "the body must be JSON")
        owner = effective_user(request)
        try:
            req = speech.validate(body)
            target = await asyncio.to_thread(speech.resolve, req["model"], owner)
            audio, info = await asyncio.to_thread(speech.speak, target, req["text"], req["voice"], req["speed"],
                                                  req["fmt"], owner)
        except speech.SpeechError as e:
            return _error(e.status, e.message, e.code)
        await asyncio.to_thread(speech.record, owner, info, len(req["text"].strip()))
        headers = speech.response_headers(info)
        if info["format"] != req["fmt"]:
            # This server cannot convert (PyAV is not installed): say what the bytes are rather than label them wrong.
            headers["X-Odysseus-Audio-Format"] = info["format"]
        return Response(content=audio, media_type=speech.FORMATS[info["format"]], headers=headers)

    @router.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        if not _allowed(request):
            return _error(403, "this token needs the 'chat' scope", "insufficient_scope")
        try:
            payload = await request.json()
        except Exception:
            return _error(400, "the body must be JSON")
        if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
            return _error(400, "send a JSON object with 'model' and 'messages'")
        owner = effective_user(request)
        extra = {}
        t0 = time.time()
        requested = str(payload.get("model") or "")[:120]
        is_auto = bool(auto_router.level_of(payload.get("model")))
        who = usage_log.caller_of(request)
        want = bool(payload.get("stream"))
        state = {"resolved": None, "reason": None}
        logged = []

        def log(status, tokens=None, chars=0, error=None):
            """One usage row for this request (once). Tokens: the upstream's own, else an estimate."""
            if logged:
                return
            logged.append(True)
            tok, est = dict(tokens or {}), 0
            if not (tok.get("prompt_tokens") or tok.get("completion_tokens")):
                try:
                    p, c = auto_router.estimate_tokens(payload), int(chars / 3.5)
                except Exception:
                    p, c = 0, 0
                tok, est = {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}, 1
            usage_log.record(owner=owner, requested=requested, resolved=state["resolved"], route_reason=state["reason"],
                             stream=int(want), status=status, ok=int(status < 400), error=(error or None) and str(error)[:300],
                             latency_ms=int((time.time() - t0) * 1000), estimated=est, **who, **tok)

        if is_auto:
            if not await asyncio.to_thread(auto_router.enabled):
                log(404, error="auto is turned off")
                return _error(404, "the auto model is turned off (gateway_router.json)", "model_not_found")
            session, parent = auto_router.session_ids(request.headers)
            asked = payload
            payload, decision = await auto_router.route(payload, owner, _complete, session=session, parent=parent)
            if decision.get("error"):
                log(decision.get("status") or 503, error=decision["error"])
                return _error(decision.get("status") or 503, decision["error"], decision.get("code"))
            extra["X-Odysseus-Route"] = f"{decision['model']}; {decision['reason']}"[:500]
            state["reason"] = str(decision.get("reason") or "")[:300]
        else:
            # a model asked for by name that cannot read images still gets them, described (src/gateway_router.py)
            try:
                payload, relayed = await auto_router.relay_images(payload, owner, _complete)
            except Exception as e:
                relayed = None
                logger.warning("gateway: image relay failed: %s", type(e).__name__)
            if relayed:
                extra["X-Odysseus-Images"] = relayed["reason"].encode("ascii", "replace").decode()[:300]
                state["reason"] = relayed["reason"][:300]
        retried = False
        while True:
            model_id = str(payload.get("model") or "")
            state["resolved"] = model_id
            extra["X-Odysseus-Model"] = model_id.encode("ascii", "replace").decode()
            if is_auto:
                extra["X-Odysseus-Requested"] = requested.encode("ascii", "replace").decode()
            try:
                url, headers, model, translate = await asyncio.to_thread(gw.resolve, model_id, owner)
            except LookupError as e:
                log(404, error=str(e))
                return _error(404, str(e), "model_not_found")
            fb_s = await asyncio.to_thread(fallback.settings)
            twin, _why = fallback.plan(model_id, payload, owner, translate, fb_s)
            auto_router.begin(model_id)                    # how busy each endpoint is, for the auto model
            ended = []

            def done():
                if not ended:
                    ended.append(True)
                    auto_router.end(model_id)
            if translate:
                try:
                    return await _translated(url, headers, model, payload, owner, done=done, extra=extra, log=log)
                except BaseException:
                    done()
                    raise
            upstream = dict(payload, model=model)
            want_stream = bool(upstream.get("stream"))
            client = _client()
            try:
                resp = await client.send(client.build_request("POST", url, json=upstream, headers=headers), stream=True)
            except httpx.HTTPError as e:
                await client.aclose()
                done()
                log(502, error=f"unreachable ({type(e).__name__})")
                logger.warning("gateway: %s unreachable: %s", url, type(e).__name__)
                return _error(502, f"the model's server did not answer ({type(e).__name__})", "upstream_unreachable")
            # an auto request whose model ran out of memory: that model is not sent prompts this large for a while
            # (src/gateway_router.py note_oom), and the request is routed once more, to a model that fits
            if not (is_auto and resp.status_code >= 400 and not retried):
                break
            try:
                err = await resp.aread()
            finally:
                await resp.aclose()
                await client.aclose()
                done()
            if not auto_router.is_oom(err):
                log(resp.status_code, None, 0, err[:200].decode("utf-8", "replace"))
                return Response(content=err, status_code=resp.status_code,
                                media_type=resp.headers.get("content-type") or "application/json", headers=extra or None)
            retried = True
            auto_router.note_oom(model_id, int(decision.get("tokens") or auto_router.estimate_tokens(asked)))
            payload, decision = await auto_router.route(asked, owner, _complete, session=session, parent=parent)
            note = f"{model_id} ran out of memory, so routed again: "
            if decision.get("error"):
                state["reason"] = (note + str(decision.get("reason") or ""))[:300]
                log(decision.get("status") or 503, error=decision["error"])
                return _error(decision.get("status") or 503, decision["error"], decision.get("code"))
            extra["X-Odysseus-Route"] = f"{decision['model']}; {note}{decision['reason']}"[:500]
            state["reason"] = (note + str(decision.get("reason") or ""))[:300]
        ctype = resp.headers.get("content-type") or ("text/event-stream" if want_stream else "application/json")
        if not want_stream:
            try:
                data = await resp.aread()
            finally:
                await resp.aclose()
                await client.aclose()
                done()
            tok, chars = {}, 0
            if twin and resp.status_code < 400:
                text, tools = fallback.completion_text(data)
                if not tools and fallback.looks_like_refusal(text, int(fb_s.get("probe_chars") or 400)):
                    alt = await _from_twin(twin, payload, owner, False, extra, state, log, fb_s)
                    if alt is not None:
                        return alt
            if resp.status_code < 400:
                # for auto, the answer says which model gave it; an explicit model's answer is left as the server sent it
                data, tok, chars = usage_log.rewrite_completion(data, model_id if is_auto else None)
            log(resp.status_code, tok, chars, None if resp.status_code < 400 else data[:200].decode("utf-8", "replace"))
            return Response(content=data, status_code=resp.status_code, media_type=ctype, headers=extra or None)

        tap = usage_log.SseTap(model_id if is_auto and resp.status_code < 400 else None)
        upstream_iter = resp.aiter_bytes().__aiter__()
        head = []
        if twin and resp.status_code < 400:
            # read the start of the answer; on a refusal from a clean direct request, ask the twin instead
            probe = fallback.StreamProbe(int(fb_s.get("probe_chars") or 400))
            verdict = None
            try:
                while verdict is None:
                    try:
                        chunk = await upstream_iter.__anext__()
                    except StopAsyncIteration:
                        verdict = probe.decide(final=True)
                        break
                    verdict = probe.feed(chunk)
            except httpx.HTTPError:
                verdict = False
            head = probe.raw
            if verdict:
                alt = await _from_twin(twin, payload, owner, True, extra, state, log, fb_s)
                if alt is not None:
                    await resp.aclose()
                    await client.aclose()
                    done()
                    return alt

        async def upstream_chunks():
            for chunk in head:
                yield chunk
            async for chunk in upstream_iter:
                yield chunk

        async def body():
            try:
                async for chunk in upstream_chunks():
                    try:
                        chunk = tap.feed(chunk)
                    except Exception:
                        pass
                    if chunk:
                        yield chunk
                rest = tap.flush()
                if rest:
                    yield rest
            finally:
                log(resp.status_code, tap.tokens, tap.chars, None if resp.status_code < 400 else "upstream error")
                await resp.aclose()
                await client.aclose()
                done()
        return StreamingResponse(body(), status_code=resp.status_code, media_type=ctype,
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **extra})

    return router
