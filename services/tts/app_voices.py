# services/tts/app_voices.py
"""Which voice each app speaks with.

The main voice ("Speaks with" and "Voice" in Settings > AI Defaults > Voice
call: tts_provider and tts_voice) speaks for every app that has no choice of
its own. An app can pick any other voice: one of the ElevenLabs account's
voices (through the add-on, provider "mod:elevenlabs") or a local Kokoro
voice (provider "local"). The choices are one setting:

    "tts_app_voices": {"chat": {"provider": "local", "voice": "af_bella"},
                       "ext":  {"provider": "mod:elevenlabs", "voice": "<voice_id>"}}

An app missing from it uses the main voice, so calls keep the voice they
have today until someone picks another one for them.

Voice ids outside the core (the Ask Odysseus panel, /api/ext/voices) are one
string: an ElevenLabs voice_id as it is, a Kokoro voice as "kokoro:<name>".
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

SETTING = "tts_app_voices"

# id, label, what it covers. Order is the order in Settings.
APPS: List[Dict[str, str]] = [
    {"id": "calls", "label": "Voice calls",
     "help": "The voice call in the app (the phone button by the composer, /call)."},
    {"id": "phone", "label": "Phone line",
     "help": "Phone calls through the Phone & Messages add-on."},
    {"id": "chat", "label": "Chat read aloud",
     "help": "Read aloud on a reply in the chat, and /tts."},
    {"id": "ext", "label": "Ask Odysseus",
     "help": "The Ask Odysseus side panel in the browser."},
    {"id": "mods", "label": "Other add-ons",
     "help": "Any other add-on that speaks through Odysseus (meetings, Discord ...)."},
]
APP_IDS = {a["id"] for a in APPS}

KOKORO_PREFIX = "kokoro:"
DEFAULT_ELEVENLABS = "mod:elevenlabs"
_VOICE_RE = re.compile(r"^[A-Za-z0-9_+.\-]{1,100}$")


def valid_provider(provider: str) -> bool:
    p = provider or ""
    return p == "local" or (p.startswith("mod:") and len(p) > 4) or (p.startswith("endpoint:") and len(p) > 9)


def clean_choice(raw: Any) -> Optional[Dict[str, str]]:
    """A stored choice as {"provider", "voice"}, or None when it is not one."""
    if not isinstance(raw, dict):
        return None
    provider = str(raw.get("provider") or "").strip()
    voice = str(raw.get("voice") or "").strip()
    if not valid_provider(provider):
        return None
    if voice and not _VOICE_RE.match(voice):
        return None
    return {"provider": provider, "voice": voice}


def choices(settings: Optional[dict] = None) -> Dict[str, Dict[str, str]]:
    """Every app's own choice (apps on the main voice are left out)."""
    if settings is None:
        from src.settings import load_settings
        settings = load_settings()
    raw = settings.get(SETTING) if isinstance(settings, dict) else None
    out: Dict[str, Dict[str, str]] = {}
    if isinstance(raw, dict):
        for app, value in raw.items():
            if app in APP_IDS:
                c = clean_choice(value)
                if c:
                    out[app] = c
    return out


def choice_for(app: Optional[str], settings: Optional[dict] = None) -> Optional[Dict[str, str]]:
    if not app or app not in APP_IDS:
        return None
    return choices(settings).get(app)


def save_choices(new: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """Replace the apps named in `new`: a choice sets it, None or {} puts the
    app back on the main voice. Raises ValueError for an unknown app or a bad
    choice. Returns all the choices."""
    from src.settings import load_settings, save_settings
    if not isinstance(new, dict):
        raise ValueError("send an object of app: {provider, voice}")
    current = dict(load_settings())
    out = choices(current)
    for app, value in new.items():
        if app not in APP_IDS:
            raise ValueError(f"unknown app: {app}")
        if value in (None, "", {}):
            out.pop(app, None)
            continue
        c = clean_choice(value)
        if not c:
            raise ValueError(f"bad voice for {app}: provider must be local, mod:<id> or endpoint:<id>")
        out[app] = c
    current[SETTING] = out
    save_settings(current)
    return out


# ── One-string voice ids (the Ask Odysseus panel) ──

def to_ref(provider: str, voice: str) -> str:
    if provider == "local":
        return KOKORO_PREFIX + (voice or "")
    return voice or ""


def from_ref(ref: str, kokoro_ids: Optional[set] = None) -> Tuple[str, str]:
    """(provider, voice) for a one-string id: "kokoro:<name>" or a bare Kokoro
    voice name is local, anything else an ElevenLabs voice_id."""
    ref = (ref or "").strip()
    if ref.startswith(KOKORO_PREFIX):
        return "local", ref[len(KOKORO_PREFIX):]
    if kokoro_ids is None:
        from services.tts.kokoro_local import VOICES
        kokoro_ids = {v["id"] for v in VOICES}
    if ref in kokoro_ids:
        return "local", ref
    return DEFAULT_ELEVENLABS, ref


def all_voices(tts_service, refresh: bool = False) -> Tuple[List[Dict[str, Any]], str]:
    """Every voice an app can pick: the ElevenLabs account's voices (with the
    add-on's preview_url, a recorded sample, so listening costs no credits)
    and the local Kokoro voices. Returns (voices, why ElevenLabs is missing)."""
    from services.tts.kokoro_local import TTSError, VOICES
    out: List[Dict[str, Any]] = []
    problem = ""
    try:
        for v in tts_service.mod_voices(DEFAULT_ELEVENLABS, refresh):
            labels = v.get("labels") if isinstance(v.get("labels"), dict) else {}
            item = {"id": str(v["voice_id"]), "name": str(v.get("name") or v["voice_id"]),
                    "provider": "elevenlabs", "category": str(v.get("category") or ""),
                    "labels": labels}
            if v.get("preview_url"):
                item["preview_url"] = str(v["preview_url"])
            out.append(item)
    except TTSError as e:
        problem = e.message
    except Exception as e:  # the add-on is optional: never take the list down
        problem = f"Could not list the ElevenLabs voices ({type(e).__name__})."
    for v in VOICES:
        out.append({"id": KOKORO_PREFIX + v["id"], "name": v["label"], "provider": "kokoro"})
    return out, problem
