# routes/tts_routes.py
"""
TTS API routes: multi-provider (local Kokoro, API endpoint, an add-on voice, browser).
"""

import base64
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from core.middleware import require_admin
from services.tts.kokoro_local import TTSError

logger = logging.getLogger(__name__)

PREVIEW_TEXT = "Hi, I'm your assistant. This is how I sound when I read a reply out loud."


class TTSRequest(BaseModel):
    text: str
    format: str = "audio"  # "audio" or "base64"
    # Who is speaking ("calls", "chat" ...): that app's own voice, if it has
    # one (services/tts/app_voices.py); else the main voice.
    app: Optional[str] = None


class PreviewRequest(BaseModel):
    voice: Optional[str] = None
    speed: Optional[float] = None
    text: Optional[str] = None
    # Only "local" here (a Kokoro voice for an app, in Settings > Voices per
    # app). ElevenLabs voices preview from their recorded sample instead, so
    # listening costs no credits.
    provider: Optional[str] = None


def _tts_error(e: TTSError) -> HTTPException:
    detail = {"message": e.message}
    if getattr(e, "fallback", None):
        detail["fallback"] = e.fallback
    return HTTPException(status_code=e.status, detail=detail)


def _fallback_headers(tts_service) -> dict:
    """A short note for the app when an add-on voice was paused for this audio."""
    fb = tts_service.current_fallback() if hasattr(tts_service, "current_fallback") else None
    if not fb:
        return {}
    # Header values must be latin-1; the reason is plain ASCII text.
    reason = str(fb.get("reason", "")).encode("ascii", "replace").decode("ascii")[:200]
    return {"X-TTS-Fallback": str(fb.get("to", "")), "X-TTS-Fallback-Reason": reason}


def _audio_response(audio_data: bytes, headers: Optional[dict] = None) -> Response:
    # Detect format from magic bytes (MP3: ID3 tag or sync word ff e0+)
    is_mp3 = audio_data[:3] == b'ID3' or (len(audio_data) >= 2 and audio_data[0] == 0xff and (audio_data[1] & 0xe0) == 0xe0)
    mime = "audio/mpeg" if is_mp3 else "audio/wav"
    return Response(
        content=audio_data,
        media_type=mime,
        headers={"Content-Disposition": "inline; filename=speech.mp3" if is_mp3 else "inline; filename=speech.wav",
                 **(headers or {})},
    )


def setup_tts_routes(tts_service):
    """Setup TTS routes with the provided TTS service"""
    router = APIRouter(prefix="/api/tts", tags=["tts"])

    @router.get("/stats")
    async def get_tts_stats(warm: bool = True, app: str = ""):
        """Provider, model, voice, speed, loaded, device and last latency.
        Also starts loading the local Kokoro model in the background, so a
        voice call that checks this on start speaks its first sentence sooner.
        With `app`, what speaks for that app (its own voice, else the main one)."""
        try:
            # An add-on voice's status is a (cached) call to the add-on.
            stats = await run_in_threadpool(lambda: tts_service.get_stats(app=app or None))
            if warm and hasattr(tts_service, "warm") and stats.get("available") and stats.get("engine") == "kokoro" \
                    and not stats.get("model_loaded"):
                stats["loading"] = tts_service.warm(app=app or None) or stats.get("loading", False)
            return stats
        except Exception as e:
            logger.error(f"Failed to get TTS stats: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @router.get("/engines")
    async def get_tts_engines():
        """The local Kokoro engine: installed or not (and the pip command),
        each model's size and download state, and the voices."""
        return await run_in_threadpool(tts_service.engines)

    @router.post("/download")
    async def download_tts_model(request: Request):
        """Admin: download a Kokoro model now (background; poll /engines)."""
        require_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        model = str((body or {}).get("model") or "")
        if not model:
            raise HTTPException(status_code=400, detail={"message": "model is required"})
        try:
            return tts_service.start_download(model)
        except TTSError as e:
            raise HTTPException(status_code=e.status, detail={"message": e.message})

    @router.post("/synthesize")
    async def synthesize_speech(request: TTSRequest):
        """Synthesize speech from text. The voice call sends one sentence per
        request, so it can play the first while the next is made."""
        try:
            # Synthesis and model loading block: keep them off the event loop.
            audio_data = await run_in_threadpool(
                lambda: tts_service.synthesize_checked(request.text, app=request.app or None))
        except TTSError as e:
            raise _tts_error(e)
        except Exception as e:
            logger.error(f"Synthesis error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail={"message": f"Synthesis failed: {str(e)}"})
        headers = _fallback_headers(tts_service)
        if request.format == "base64":
            out = {"audio": base64.b64encode(audio_data).decode("utf-8")}
            if headers:
                out["fallback"] = {"to": headers["X-TTS-Fallback"], "reason": headers["X-TTS-Fallback-Reason"]}
            return out
        return _audio_response(audio_data, headers)

    @router.post("/preview")
    async def preview_voice(request: PreviewRequest):
        """A short sample in `voice` at `speed` (the Settings preview button),
        without saving either."""
        text = (request.text or PREVIEW_TEXT)[:300]
        if request.provider and request.provider != "local":
            raise HTTPException(status_code=400, detail={
                "message": "Only a local voice previews here; an add-on voice plays its recorded sample."})
        try:
            audio_data = await run_in_threadpool(
                lambda: tts_service.synthesize_checked(text, voice=request.voice or None, speed=request.speed,
                                                       provider=request.provider or None))
        except TTSError as e:
            raise _tts_error(e)
        return _audio_response(audio_data, _fallback_headers(tts_service))

    # ── Add-on voices (mods that provide tts.voice, like ElevenLabs) ──
    # The add-on keeps its own key and settings on its own page.

    @router.get("/voices")
    async def addon_voices(provider: str = "", refresh: bool = False):
        """The voices of an add-on voice provider ("mod:<id>"): id, name,
        category, labels. Empty for the other providers."""
        try:
            voices = await run_in_threadpool(tts_service.mod_voices, provider, refresh)
        except TTSError as e:
            raise _tts_error(e)
        return {"voices": voices}

    # ── Voices per app (services/tts/app_voices.py) ──

    @router.get("/app-voices")
    async def get_app_voices(refresh: bool = False):
        """The apps, each one's own voice (missing = the main voice), the
        main voice, and every voice an app can pick (ElevenLabs voices with
        their preview_url, and the local Kokoro voices)."""
        from services.tts import app_voices
        voices, problem = await run_in_threadpool(app_voices.all_voices, tts_service, refresh)
        main = await run_in_threadpool(tts_service._load_settings)
        return {"apps": app_voices.APPS, "choices": app_voices.choices(), "voices": voices,
                "elevenlabs_problem": problem,
                "main": {"provider": main.get("tts_provider"), "voice": main.get("tts_voice")}}

    @router.put("/app-voices")
    async def put_app_voices(request: Request):
        """Admin: {app: {provider, voice}} sets that app's voice; {app: null}
        puts it back on the main voice. Apps not named are left alone."""
        require_admin(request)
        from services.tts import app_voices
        try:
            body = await request.json()
        except Exception:
            body = None
        try:
            saved = app_voices.save_choices(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail={"message": str(e)})
        return {"choices": saved}

    @router.post("/clear-cache")
    async def clear_tts_cache():
        """Clear TTS cache"""
        try:
            tts_service.clear_cache()
            return {"success": True, "message": "Cache cleared"}
        except Exception as e:
            logger.error(f"Failed to clear cache: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    return router
