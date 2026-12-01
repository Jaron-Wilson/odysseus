# routes/ext_voice_routes.py
"""Voice for the Ask Odysseus side panel (the browser extension).

    GET  /api/ext/voices   [{id, name, provider: "elevenlabs"|"kokoro", preview_url?}]
    POST /api/ext/tts      {text, voice_id?, app: "ext"} -> audio/mpeg
    POST /api/ext/stt      multipart `audio` (webm/opus or wav) -> {text}

Callers: a browser session, or an API token with the "ext" scope (the
panel's token; routes/ext_routes.py has the rest of the panel's API).

Voice ids are one string (services/tts/app_voices.py): an ElevenLabs
voice_id, or "kokoro:<name>" for a local Kokoro voice. Without voice_id the
"ext" app's voice speaks (Settings > AI Defaults > Voices per app), which is
the main voice until someone picks another one.

Speech to text is local only: the Parakeet engine the phone line uses
(services/stt/stt_service.py transcribe_on_device), never an API. A WebM or
Ogg recording is turned into 16 kHz mono WAV with ffmpeg first.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from typing import Optional

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from src.auth_helpers import require_user
from src.upload_limits import STT_MAX_AUDIO_BYTES, read_upload_limited

logger = logging.getLogger(__name__)

EXT_SCOPE = "ext"
EXT_APP = "ext"
MAX_TTS_CHARS = 5000
FFMPEG_TIMEOUT = 60


class ExtTTSRequest(BaseModel):
    text: str
    voice_id: Optional[str] = None
    app: Optional[str] = EXT_APP


def ext_caller(request: Request) -> str:
    """The user a call is for: the signed-in user, or the owner of an API
    token with the "ext" scope. Other tokens get 403.

    routes/ext_routes.py (the rest of the panel's API) checks callers the
    same way; when both are in, this can use that helper instead."""
    if getattr(request.state, "api_token", False):
        if EXT_SCOPE not in (getattr(request.state, "api_token_scopes", None) or []):
            raise HTTPException(403, f"API token missing required scope: {EXT_SCOPE}")
        owner = getattr(request.state, "api_token_owner", None)
        if not owner:
            raise HTTPException(403, "API token has no owner")
        return owner
    return require_user(request)


def _ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg")


def _is_mp3(data: bytes) -> bool:
    return data[:3] == b"ID3" or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)


def _is_wav(data: bytes) -> bool:
    return data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def _run_ffmpeg(args, data: bytes) -> bytes:
    exe = _ffmpeg()
    if not exe:
        raise RuntimeError("ffmpeg is not installed")
    p = subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", *args, "pipe:1"],
                       input=data, capture_output=True, timeout=FFMPEG_TIMEOUT)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError((p.stderr or b"").decode("utf-8", "replace")[:200] or "ffmpeg failed")
    return p.stdout


def to_mp3(data: bytes) -> bytes:
    """MP3 as it is; WAV (Kokoro) encoded to MP3 with ffmpeg."""
    if _is_mp3(data):
        return data
    return _run_ffmpeg(["-f", "mp3", "-codec:a", "libmp3lame", "-q:a", "4"], data)


def to_wav16k(data: bytes) -> bytes:
    """WAV as it is; anything else (webm/opus, ogg, mp4) to 16 kHz mono WAV."""
    if _is_wav(data):
        return data
    return _run_ffmpeg(["-vn", "-ac", "1", "-ar", "16000", "-f", "wav"], data)


def setup_ext_voice_routes(tts_service=None, stt_service=None) -> APIRouter:
    router = APIRouter(prefix="/api/ext", tags=["ext"])

    def _tts():
        if tts_service is not None:
            return tts_service
        from services.tts import get_tts_service
        return get_tts_service()

    def _stt():
        if stt_service is not None:
            return stt_service
        from services.stt import get_stt_service
        return get_stt_service()

    @router.get("/voices")
    async def ext_voices(request: Request, refresh: bool = False):
        ext_caller(request)
        from services.tts import app_voices
        voices, _problem = await run_in_threadpool(app_voices.all_voices, _tts(), refresh)
        out = []
        for v in voices:
            item = {"id": v["id"], "name": v["name"], "provider": v["provider"]}
            if v.get("preview_url"):
                item["preview_url"] = v["preview_url"]
            out.append(item)
        return out

    @router.post("/tts")
    async def ext_tts(body: ExtTTSRequest, request: Request):
        ext_caller(request)
        from services.tts import app_voices
        from services.tts.kokoro_local import TTSError
        text = (body.text or "").strip()
        if not text:
            raise HTTPException(400, "text is required")
        text = text[:MAX_TTS_CHARS]
        # The panel speaks as "ext"; another known app name picks that app's voice.
        app = body.app if body.app in app_voices.APP_IDS else EXT_APP
        provider = voice = None
        if body.voice_id:
            provider, voice = app_voices.from_ref(body.voice_id)
        svc = _tts()
        try:
            audio = await run_in_threadpool(
                lambda: svc.synthesize_checked(text, voice=voice, provider=provider, app=app))
        except TTSError as e:
            detail = {"message": e.message}
            if getattr(e, "fallback", None):
                detail["fallback"] = e.fallback
            raise HTTPException(e.status if e.status != 401 else 400, detail)
        if not audio:
            raise HTTPException(502, "Text to speech gave nothing")
        try:
            mp3 = await run_in_threadpool(to_mp3, audio)
        except Exception as e:
            # No ffmpeg: send the WAV as it is, typed correctly.
            logger.warning("ext tts: could not encode MP3 (%s); sending WAV", e)
            return Response(audio, media_type="audio/wav")
        return Response(mp3, media_type="audio/mpeg")

    @router.post("/stt")
    async def ext_stt(request: Request, audio: UploadFile = File(...)):
        ext_caller(request)
        from services.stt.local_models import STTError
        data = await read_upload_limited(audio, STT_MAX_AUDIO_BYTES, "Audio")
        if not data:
            raise HTTPException(400, "Empty audio")
        try:
            wav = await run_in_threadpool(to_wav16k, data)
        except Exception as e:
            raise HTTPException(400, f"Could not read the recording: {str(e)[:200]}")
        try:
            text = await run_in_threadpool(_stt().transcribe_on_device, wav, "parakeet")
        except STTError as e:
            raise HTTPException(e.status if e.status != 401 else 400, {"message": e.message})
        return {"text": text or ""}

    return router
