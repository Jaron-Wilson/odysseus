"""A voice per app (services/tts/app_voices.py) and the Ask Odysseus voice
routes (routes/ext_voice_routes.py).

Calls keep the main voice until someone picks another; chat read aloud, the
phone line, the panel and other add-ons can each pick any ElevenLabs voice
(through the add-on) or a local Kokoro voice. ElevenLabs is a fake add-on on
loopback, Kokoro, Parakeet and ffmpeg are fakes: nothing leaves the machine
and no credits are spent."""
import io
import wave
from pathlib import Path

import pytest

from services.tts import app_voices
from services.tts.kokoro_local import TTSError
from services.tts.tts_service import TTSService
from tests.mods_helpers import mods_dir  # noqa: F401
from tests.test_tts_addon_voice import MP3, FakeKokoro, addon  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
MAIN_VOICE = "IKne3meq5aSn9XLyUdCD"      # the call voice


@pytest.fixture
def store(monkeypatch):
    """settings.json in memory, with ElevenLabs as the main voice."""
    import src.settings as S
    data = {"tts_enabled": True, "tts_provider": "elevenlabs", "tts_model": "tts-1", "tts_voice": MAIN_VOICE,
            "tts_speed": "1", "tts_kokoro_model": "", "tts_app_voices": {}}
    monkeypatch.setattr(S, "load_settings", lambda: dict(data))

    def save(new):
        data.clear()
        data.update(new)
    monkeypatch.setattr(S, "save_settings", save)
    return data


def _svc(tmp_path, monkeypatch):
    svc = TTSService(cache_dir=str(tmp_path / "cache"))
    kok = FakeKokoro(True)
    kok.loaded, kok.loading, kok.last, kok.max_concurrent = None, False, None, 1
    monkeypatch.setattr(svc, "_get_kokoro", lambda: kok)
    monkeypatch.setattr(svc, "_kokoro_model", lambda settings: "kokoro-int8")
    svc.kok = kok
    return svc


# ── Storage ─────────────────────────────────────────────────────────────

def test_default_setting_is_empty_so_every_app_uses_the_main_voice():
    from src.settings import DEFAULT_SETTINGS
    assert DEFAULT_SETTINGS["tts_app_voices"] == {}
    assert {a["id"] for a in app_voices.APPS} == {"calls", "phone", "chat", "ext", "mods"}


def test_save_and_clear_choices(store):
    out = app_voices.save_choices({"chat": {"provider": "local", "voice": "af_bella"},
                                   "ext": {"provider": "mod:elevenlabs", "voice": "abc123"}})
    assert out == {"chat": {"provider": "local", "voice": "af_bella"},
                   "ext": {"provider": "mod:elevenlabs", "voice": "abc123"}}
    assert store["tts_app_voices"] == out and store["tts_voice"] == MAIN_VOICE   # the rest is kept
    assert app_voices.save_choices({"chat": None}) == {"ext": {"provider": "mod:elevenlabs", "voice": "abc123"}}
    for bad in ({"nope": {"provider": "local", "voice": "x"}},
                {"chat": {"provider": "openai", "voice": "x"}},
                {"chat": {"provider": "local", "voice": "a b<script>"}},
                ["chat"]):
        with pytest.raises(ValueError):
            app_voices.save_choices(bad)


def test_a_hand_edited_setting_is_read_defensively():
    s = {"tts_app_voices": {"chat": "af_bella", "ext": {"provider": "local", "voice": "af_kore"},
                            "bogus": {"provider": "local", "voice": "x"}}}
    assert app_voices.choices(s) == {"ext": {"provider": "local", "voice": "af_kore"}}
    assert app_voices.choices({"tts_app_voices": "junk"}) == {}


def test_one_string_voice_ids():
    assert app_voices.from_ref("kokoro:af_heart") == ("local", "af_heart")
    assert app_voices.from_ref("am_michael") == ("local", "am_michael")
    assert app_voices.from_ref("IKne3meq5aSn9XLyUdCD") == ("mod:elevenlabs", "IKne3meq5aSn9XLyUdCD")
    assert app_voices.to_ref("local", "af_heart") == "kokoro:af_heart"
    assert app_voices.to_ref("mod:elevenlabs", "abc") == "abc"


# ── Speaking ────────────────────────────────────────────────────────────

def test_calls_keep_the_main_voice_until_someone_picks_another(addon, store, tmp_path, monkeypatch):
    app_voices.save_choices({"chat": {"provider": "mod:elevenlabs", "voice": "otherVoice"}})
    svc = _svc(tmp_path, monkeypatch)
    for app in (None, "calls", "phone"):
        assert svc.synthesize_checked("Hello.", app=app) == MP3
        assert addon.calls[-1][2]["voice"] == MAIN_VOICE
    assert svc.synthesize_checked("Hello.", app="chat") == MP3
    assert addon.calls[-1][2]["voice"] == "otherVoice"


def test_an_app_can_speak_with_kokoro_while_the_main_voice_is_elevenlabs(addon, store, tmp_path, monkeypatch):
    app_voices.save_choices({"ext": {"provider": "local", "voice": "am_michael"}})
    svc = _svc(tmp_path, monkeypatch)
    n = len(addon.calls)
    assert svc.synthesize_checked("Local please.", app="ext")[:4] == b"RIFF"
    assert svc.kok.said == ["Local please."]
    assert not [c for c in addon.calls[n:] if c[0] == "POST"]          # no credits spent
    stats = svc.get_stats(app="ext")
    assert stats["provider"] == "local" and stats["voice"] == "am_michael" and stats["app_voice"] is True
    calls = svc.get_stats(app="calls")
    assert calls["provider"] == "mod:elevenlabs" and calls["voice"] == MAIN_VOICE and calls["app_voice"] is False


def test_an_app_voice_does_not_override_the_off_switch(store, tmp_path, monkeypatch):
    store["tts_enabled"] = False
    app_voices.save_choices({"chat": {"provider": "local", "voice": "af_bella"}})
    with pytest.raises(TTSError):
        _svc(tmp_path, monkeypatch).synthesize_checked("Hi.", app="chat")


def test_the_phone_line_speaks_as_phone_and_other_mods_as_mods():
    src = (ROOT / "src" / "mods" / "host_api.py").read_text(encoding="utf-8")
    assert 'app = "phone" if e.get("id") == "phone" else "mods"' in src
    assert 'get_tts_service().synthesize, text, True, "wav", app)' in src


def test_the_app_pages_say_who_is_speaking():
    js = ROOT / "static" / "js"
    assert "app: 'calls'" in (js / "voiceCall.js").read_text(encoding="utf-8")
    assert "/api/tts/stats?app=calls" in (js / "voiceCall.js").read_text(encoding="utf-8")
    assert "app: 'chat'" in (js / "tts-ai.js").read_text(encoding="utf-8")
    assert "/api/tts/stats?app=chat" in (js / "tts-ai.js").read_text(encoding="utf-8")
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="app-voices-settings"' in html and "/static/js/appVoices.js" in html
    page = (js / "appVoices.js").read_text(encoding="utf-8")
    # ElevenLabs previews play the recorded sample, never a fresh synthesis.
    assert "preview_url" in page and "provider: 'local'" in page


# ── Settings routes ─────────────────────────────────────────────────────

VOICES = [{"voice_id": "IKne3meq5aSn9XLyUdCD", "name": "Call voice", "category": "cloned",
           "labels": {"gender": "male"}, "preview_url": "https://storage.example/call.mp3"},
          {"voice_id": "premade1", "name": "Rachel", "category": "premade", "labels": {}, "preview_url": ""}]


def _tts_client(svc, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import tts_routes
    monkeypatch.setattr(tts_routes, "require_admin", lambda request: None)
    app = FastAPI()
    app.include_router(tts_routes.setup_tts_routes(svc))
    return TestClient(app)


def test_app_voices_routes(store, tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    monkeypatch.setattr(svc, "mod_voices", lambda provider, refresh=False: VOICES)
    c = _tts_client(svc, monkeypatch)
    d = c.get("/api/tts/app-voices").json()
    assert [a["id"] for a in d["apps"]][0] == "calls" and d["choices"] == {}
    assert d["main"] == {"provider": "mod:elevenlabs", "voice": MAIN_VOICE}
    el = [v for v in d["voices"] if v["provider"] == "elevenlabs"]
    assert el[0]["preview_url"] == "https://storage.example/call.mp3" and "preview_url" not in el[1]
    assert any(v["id"] == "kokoro:af_heart" for v in d["voices"])
    r = c.put("/api/tts/app-voices", json={"chat": {"provider": "local", "voice": "bf_emma"}})
    assert r.status_code == 200 and r.json()["choices"]["chat"]["voice"] == "bf_emma"
    assert c.put("/api/tts/app-voices", json={"nope": None}).status_code == 400
    # Read aloud with app "chat" now speaks with Kokoro.
    r = c.post("/api/tts/synthesize", json={"text": "Read me.", "app": "chat"})
    assert r.status_code == 200 and svc.kok.said == ["Read me."]


def test_the_list_survives_a_missing_add_on(store, tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)

    def gone(provider, refresh=False):
        raise TTSError("Install the ElevenLabs voice add-on", 400)
    monkeypatch.setattr(svc, "mod_voices", gone)
    voices, problem = app_voices.all_voices(svc)
    assert "Install" in problem and voices and all(v["provider"] == "kokoro" for v in voices)


def test_preview_only_makes_local_audio(store, tmp_path, monkeypatch):
    c = _tts_client(_svc(tmp_path, monkeypatch), monkeypatch)
    assert c.post("/api/tts/preview", json={"provider": "mod:elevenlabs", "voice": "x"}).status_code == 400
    r = c.post("/api/tts/preview", json={"provider": "local", "voice": "af_kore"})
    assert r.status_code == 200 and r.content[:4] == b"RIFF"


# ── /api/ext voice routes ───────────────────────────────────────────────

class FakeSTT:
    def __init__(self, text="hello from parakeet"):
        self.text = text
        self.got = []

    def transcribe_on_device(self, audio, engine="parakeet"):
        self.got.append((audio, engine))
        return self.text


def _wav(seconds=0.2):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    return buf.getvalue()


def _ext_client(svc, stt, monkeypatch, scopes=("ext",), token=True, owner="ann"):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from routes import ext_voice_routes as R
    monkeypatch.setattr(R, "require_user", lambda request: "browser-user")
    ffmpeg_calls = []

    def fake_ffmpeg(args, data):
        ffmpeg_calls.append(args)
        return (b"ID3" + b"\x01" * 16) if "mp3" in args else _wav()
    monkeypatch.setattr(R, "_run_ffmpeg", fake_ffmpeg)
    app = FastAPI()

    @app.middleware("http")
    async def as_token(request: Request, call_next):
        if token:
            request.state.api_token = True
            request.state.api_token_owner = owner
            request.state.api_token_scopes = list(scopes)
            request.state.current_user = "api"
        return await call_next(request)

    app.include_router(R.setup_ext_voice_routes(svc, stt))
    c = TestClient(app)
    c.ffmpeg_calls = ffmpeg_calls
    return c


def test_ext_voices(store, tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    monkeypatch.setattr(svc, "mod_voices", lambda provider, refresh=False: VOICES)
    c = _ext_client(svc, FakeSTT(), monkeypatch)
    v = c.get("/api/ext/voices").json()
    assert v[0] == {"id": MAIN_VOICE, "name": "Call voice", "provider": "elevenlabs",
                    "preview_url": "https://storage.example/call.mp3"}
    assert v[1] == {"id": "premade1", "name": "Rachel", "provider": "elevenlabs"}
    assert {"id": "kokoro:af_heart", "name": "Heart (US, female)", "provider": "kokoro"} in v


def test_ext_tts_uses_the_ext_voice_by_default(addon, store, tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    c = _ext_client(svc, FakeSTT(), monkeypatch)
    # No ext choice: the main voice.
    r = c.post("/api/ext/tts", json={"text": "Hi there.", "app": "ext"})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg" and r.content == MP3
    assert addon.calls[-1][2]["voice"] == MAIN_VOICE
    app_voices.save_choices({"ext": {"provider": "mod:elevenlabs", "voice": "panelVoice"}})
    c.post("/api/ext/tts", json={"text": "Hi again."})
    assert addon.calls[-1][2]["voice"] == "panelVoice"
    # An explicit voice_id wins.
    c.post("/api/ext/tts", json={"text": "Third.", "voice_id": "premade1"})
    assert addon.calls[-1][2]["voice"] == "premade1"


def test_ext_tts_kokoro_comes_back_as_mp3(store, tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    c = _ext_client(svc, FakeSTT(), monkeypatch)
    r = c.post("/api/ext/tts", json={"text": "Local voice.", "voice_id": "kokoro:bf_emma"})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg" and r.content[:3] == b"ID3"
    assert svc.kok.said == ["Local voice."] and c.ffmpeg_calls
    assert c.post("/api/ext/tts", json={"text": "  "}).status_code == 400


def test_ext_stt_wav_goes_straight_to_parakeet(store, tmp_path, monkeypatch):
    stt = FakeSTT()
    c = _ext_client(_svc(tmp_path, monkeypatch), stt, monkeypatch)
    wav = _wav()
    r = c.post("/api/ext/stt", files={"audio": ("a.wav", wav, "audio/wav")})
    assert r.status_code == 200 and r.json() == {"text": "hello from parakeet"}
    assert stt.got == [(wav, "parakeet")] and c.ffmpeg_calls == []


def test_ext_stt_webm_is_converted_first(store, tmp_path, monkeypatch):
    stt = FakeSTT()
    c = _ext_client(_svc(tmp_path, monkeypatch), stt, monkeypatch)
    webm = b"\x1aE\xdf\xa3" + b"\x00" * 100
    r = c.post("/api/ext/stt", files={"audio": ("a.webm", webm, "audio/webm;codecs=opus")})
    assert r.status_code == 200 and stt.got[0][0][:4] == b"RIFF" and stt.got[0][1] == "parakeet"
    assert "16000" in c.ffmpeg_calls[0]
    assert c.post("/api/ext/stt", files={"audio": ("a.wav", b"", "audio/wav")}).status_code == 400


def test_ext_stt_reports_parakeet_not_ready(store, tmp_path, monkeypatch):
    from services.stt.local_models import STTError

    class NotReady(FakeSTT):
        def transcribe_on_device(self, audio, engine="parakeet"):
            raise STTError("The Parakeet model is not downloaded yet.")
    c = _ext_client(_svc(tmp_path, monkeypatch), NotReady(), monkeypatch)
    r = c.post("/api/ext/stt", files={"audio": ("a.wav", _wav(), "audio/wav")})
    assert r.status_code == 503 and "Parakeet" in r.json()["detail"]["message"]


def test_ext_routes_need_the_ext_scope(store, tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    monkeypatch.setattr(svc, "mod_voices", lambda provider, refresh=False: [])
    c = _ext_client(svc, FakeSTT(), monkeypatch, scopes=("chat",))
    assert c.get("/api/ext/voices").status_code == 403
    assert c.post("/api/ext/tts", json={"text": "x"}).status_code == 403
    c = _ext_client(svc, FakeSTT(), monkeypatch, owner=None)
    assert c.get("/api/ext/voices").status_code == 403
    # A browser session works too.
    c = _ext_client(svc, FakeSTT(), monkeypatch, token=False)
    assert c.get("/api/ext/voices").status_code == 200


# ── Local speech to text never goes to an API ───────────────────────────

def test_transcribe_on_device_uses_parakeet_even_when_hears_with_is_an_api(monkeypatch):
    from services.stt.stt_service import STTService
    svc = STTService()
    monkeypatch.setattr(svc, "_load_settings", lambda: {"stt_enabled": True, "stt_provider": "endpoint:7",
                                                        "stt_model": "whisper-1", "stt_parakeet_model": "",
                                                        "stt_language": ""})
    seen = []
    monkeypatch.setattr(svc, "_transcribe_engine", lambda engine, audio, settings: seen.append(engine) or "ok")
    monkeypatch.setattr(svc, "_transcribe_api", lambda *a, **k: pytest.fail("no cloud STT"))
    assert svc.transcribe_on_device(b"RIFF") == "ok" and seen == ["parakeet"]
