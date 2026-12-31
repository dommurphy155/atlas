"""Hands-free voice lane tests: brain exclusion, STT/TTS chains.

Fakes only — no network, no model downloads, no real keys.
"""
from __future__ import annotations

import asyncio

import pytest


@pytest.fixture()
def atlas_db(_db_env):
    from dashboard.api.services.atlas import store as atlas_store
    from dashboard.api.services.chat import store as chat_store
    chat_store.init_chat_tables()
    atlas_store.ensure()
    return _db_env


def _cand(provider="kilo", model="free/model", **kw):
    from dashboard.api.services.atlas.brain import Candidate
    defaults = dict(provider=provider, model=model, tier="no_api_key",
                    cost_class="keyless", tool_evidence="yes",
                    context_length=128000)
    defaults.update(kw)
    return Candidate(**defaults)


class TestVoiceBrainExclusion:
    def test_glm_never_voice_brain(self, atlas_db):
        from dashboard.api.services.atlas import brain
        glm = _cand(provider="dahl", model="zai-org/GLM-5.3-Flash",
                    tier="free", cost_class="free")
        nemotron = _cand(model="nvidia/nemotron-3.5-lightning:free")
        voice = brain.choose("voice", candidates=[glm, nemotron],
                             excluded=[])
        assert voice.selected is nemotron
        assert any("GLM" in c.excluded or "voice lane" in c.excluded
                   for c in voice.excluded)
        # Planner lane is untouched: GLM may plan.
        planner = brain.choose("planner", candidates=[
            _cand(provider="dahl", model="zai-org/GLM-5.3-Flash",
                  tier="free", cost_class="free")], excluded=[])
        assert planner.selected is not None

    def test_glm_only_candidate_voice_unavailable(self, atlas_db):
        from dashboard.api.services.atlas import brain
        voice = brain.choose(
            "voice",
            candidates=[_cand(provider="openrouter",
                              model="z-ai/glm-5.2:free",
                              tier="free", cost_class="free")],
            excluded=[])
        assert voice.selected is None

    def test_glm_pin_rejected_for_voice(self, atlas_db):
        from dashboard.api.services.atlas import brain
        voice = brain.choose(
            "voice", pin="dahl/zai-org/GLM-5.3-Flash",
            candidates=[_cand(provider="dahl",
                              model="zai-org/GLM-5.3-Flash",
                              tier="free", cost_class="free"),
                        _cand(model="nvidia/nemotron-3.5-lightning:free")],
            excluded=[])
        assert voice.selected is None
        assert "voice lane" in voice.reason

    def test_tilde_glm_pin_rejected_for_voice(self, atlas_db):
        # OpenRouter's real GLM id starts with "~" (~z-ai/glm-latest:free).
        # The pin parser must accept it so the voice gate can refuse it,
        # instead of silently treating the pin as Auto.
        from dashboard.api.services.atlas import brain
        from dashboard.api.services.chat.agents import parse_atlas_pin
        assert parse_atlas_pin("openrouter/~z-ai/glm-latest:free") == (
            "openrouter", "~z-ai/glm-latest:free")
        voice = brain.choose(
            "voice", pin="openrouter/~z-ai/glm-latest:free",
            candidates=[_cand(provider="openrouter",
                              model="~z-ai/glm-latest:free",
                              tier="free", cost_class="free"),
                        _cand(model="nvidia/nemotron-3.5-lightning:free")],
            excluded=[])
        assert voice.selected is None
        assert "voice lane" in voice.reason

    def test_slow_planner_shapes_excluded(self):
        from dashboard.api.services.atlas.brain import voice_excluded_reason
        for model in ("nvidia/nemotron-3-ultra-550b-a55b:free",
                      "deepseek/deepseek-r1:free",
                      "qwen/qwen3-235b-a22b-thinking",
                      "meta/llama-405b-instruct"):
            assert voice_excluded_reason(model), model
        for model in ("nvidia/nemotron-3.5-lightning:free",
                      "kilo-auto/free",
                      "google/gemini-flash:free"):
            assert voice_excluded_reason(model) == "", model

    def test_fast_name_ranks_first_for_voice(self, atlas_db):
        from dashboard.api.services.atlas import brain
        generic = _cand(model="some/generic-model:free", catalogue_rank=0)
        fast = _cand(model="nvidia/nemotron-3.5-lightning:free",
                     catalogue_rank=5)
        voice = brain.choose("voice", candidates=[generic, fast],
                             excluded=[])
        assert voice.selected is fast


class TestVoiceSettings:
    def test_defaults_are_auto_edge_first(self, atlas_db):
        from dashboard.api.services.atlas import store
        settings = store.get_settings()
        assert settings["atlas_voice_provider"] == "auto"
        assert settings["atlas_stt_provider"] == "auto"
        assert settings["atlas_whisper_model"] == "tiny.en"
        assert settings["atlas_moonshine_model"] == "base"
        assert settings["atlas_edge_voice"] == "en-GB-RyanNeural"
        assert settings["atlas_voice_pitch_hz"] == "0"

    def test_edge_voice_selection_persists(self, atlas_db):
        from dashboard.api.services.atlas import store
        for voice in (
                "en-GB-HollieNeural", "en-GB-OliverNeural",
                "en-US-AvaMultilingualNeural",
                "en-US-AndrewMultilingualNeural",
                "en-US-EmmaMultilingualNeural",
                "en-US-BrianMultilingualNeural"):
            store.set_settings({"atlas_edge_voice": voice})
            assert store.get_settings()["atlas_edge_voice"] == voice

    def test_provider_validation(self, atlas_db):
        from dashboard.api.services.atlas import store
        store.set_settings({"atlas_voice_provider": "piper"})
        with pytest.raises(ValueError):
            store.set_settings({"atlas_voice_provider": "skynet"})
        with pytest.raises(ValueError):
            store.set_settings({"atlas_stt_provider": "edge"})


class TestSttChain:
    def test_moonshine_first_whisper_fallback(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(
            voice, "_transcribe_moonshine",
            lambda audio, **kw: f"heard {len(audio)} bytes via moonshine")
        result = asyncio.run(voice.transcribe(b"fake-audio"))
        assert result["provider"] == "moonshine-local"
        assert result["model"] == "moonshine-base-quantized"
        assert "heard 10 bytes" in result["text"]
        assert result["latency_ms"] >= 0

    def test_no_legs_falls_back_to_browser(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: False)
        monkeypatch.setattr(voice, "_api_key", lambda: "")
        with pytest.raises(voice.VoiceNotConfigured):
            asyncio.run(voice.transcribe(b"fake-audio"))

    def test_browser_pinned_is_not_configured(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        store.set_settings({"atlas_stt_provider": "browser"})
        with pytest.raises(voice.VoiceNotConfigured):
            asyncio.run(voice.transcribe(b"fake-audio"))


class TestTtsChain:
    def test_edge_first_piper_fallback(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)

        async def fake_edge(text, voice_name, speed=1.0, pitch_hz=0):
            return f"mp3:{voice_name}:{text}".encode()

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "/voices/en_GB.onnx")
        monkeypatch.setattr(
            voice, "_tts_piper_sync",
            lambda text, path, speed=1.0: b"RIFF-piper")
        audio, content_type, provider, latency = asyncio.run(
            voice.tts("All idle."))
        assert provider == "edge"
        assert content_type == "audio/mpeg"
        assert b"en-GB-RyanNeural" in audio
        assert latency >= 0
        # Edge absent -> Piper fallback.
        monkeypatch.setattr(
            voice, "_has_module",
            lambda name: name != "edge_tts")
        audio, content_type, provider, _l = asyncio.run(
            voice.tts("All idle."))
        assert provider == "piper"
        assert content_type == "audio/wav"

    def test_edge_failure_falls_to_piper(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "/voices/en_GB.onnx")

        async def broken_edge(text, voice_name, speed=1.0, pitch_hz=0):
            raise RuntimeError("edge boom")

        monkeypatch.setattr(voice, "_tts_edge", broken_edge)
        monkeypatch.setattr(
            voice, "_tts_piper_sync",
            lambda text, path, speed=1.0: b"RIFF-piper")
        audio, content_type, provider, _latency = asyncio.run(
            voice.tts("All idle."))
        assert provider == "piper"
        assert content_type == "audio/wav"

    def test_filler_key_tracks_auto_chain_order(self, monkeypatch):
        from dashboard.api.services.atlas import voice
        settings = {"atlas_voice_provider": "auto"}
        edge_first = voice._filler_key("One moment.", settings)
        monkeypatch.setattr(voice, "TTS_AUTO_CHAIN", ["piper", "edge"])
        assert voice._filler_key("One moment.", settings) != edge_first

    def test_no_legs_falls_back_to_browser(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: False)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "")
        monkeypatch.setattr(voice, "_kokoro_paths",
                            lambda settings=None: None)
        monkeypatch.setattr(voice, "_api_key", lambda: "")
        with pytest.raises(voice.VoiceNotConfigured):
            asyncio.run(voice.tts("All idle."))

    def test_kokoro_pin_and_auto_never_leads(self, atlas_db, monkeypatch):
        # Kokoro measured RTF 1.75-2.86 on the VPS: explicit pin
        # works, auto still leads with Edge.
        from dashboard.api.services.atlas import store, voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(
            voice, "_kokoro_paths",
            lambda settings=None: ("/m/kokoro-v1.0.onnx", "/m/voices.bin"))
        monkeypatch.setattr(
            voice, "_tts_kokoro_sync",
            lambda text, voice_name, paths, speed=1.0, blend="", weight=0:
                f"RIFF:{voice_name}:{speed}:{blend}:{weight}:{text}".encode())

        async def fake_edge(text, voice_name, speed=1.0, pitch_hz=0):
            return b"mp3-edge"

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "")
        _a, _ct, provider, _l = asyncio.run(voice.tts("All idle."))
        assert provider == "edge"
        store.set_settings({"atlas_voice_provider": "kokoro"})
        audio, content_type, provider, _l = asyncio.run(
            voice.tts("All idle."))
        assert provider == "kokoro"
        assert content_type == "audio/wav"
        assert b"bm_george" in audio
        status = voice.status()
        assert status["tts"]["ready"] == "kokoro"
        assert status["tts"]["local"] is True
        assert status["tts"]["voice"] == "bm_george"

    def test_status_reports_ready_legs(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "/voices/en_GB.onnx")
        monkeypatch.setattr(voice, "_api_key", lambda: "")
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "")
        status = voice.status()
        assert status["configured"] is True
        assert status["stt"]["ready"] == "moonshine"
        assert status["stt"]["local"] is True
        assert status["tts"]["ready"] == "edge"


class TestVoiceRoutes:
    def test_transcribe_and_tts_routes(self, atlas_db, monkeypatch):
        import base64

        from dashboard.api.services.atlas import voice
        from tests._chat_helpers import signed_in_client
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "")
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "")
        monkeypatch.setattr(voice, "_transcribe_moonshine",
                            lambda audio, **kw: (_ for _ in ()).throw(RuntimeError("no moonshine")))
        monkeypatch.setattr(voice, "_transcribe_local",
                            lambda audio, model, **kw: "what are my agents doing")

        async def fake_edge(text, voice_name, speed=1.0, pitch_hz=0):
            return b"fake-mp3-bytes"

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "")
        client = signed_in_client("correct horse battery", step_up=False)
        resp = client.post("/api/chat/atlas/voice/transcribe", json={
            "audio_base64": base64.b64encode(b"audio").decode(),
            "mime_type": "audio/webm", "filename": "utterance.webm"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["text"] == "what are my agents doing"
        assert resp.json()["provider"] == "whisper-local"

        resp = client.post("/api/chat/atlas/voice/tts",
                           json={"text": "All idle."})
        assert resp.status_code == 200, resp.text
        assert resp.headers["x-atlas-voice-provider"] == "edge"
        assert resp.content == b"fake-mp3-bytes"

        resp = client.get("/api/chat/atlas/status")
        assert resp.status_code == 200, resp.text
        assert resp.json()["voice"]["stt"]["ready"] == "moonshine"


class TestVoiceEditability:
    def test_speed_and_blend_validation(self, atlas_db):
        from dashboard.api.services.atlas import store
        store.set_settings({"atlas_voice_speed": "1.25",
                            "atlas_voice_pitch_hz": "-8",
                            "atlas_kokoro_blend_voice": "bm_lewis",
                            "atlas_kokoro_blend_weight": "40"})
        settings = store.get_settings()
        assert settings["atlas_voice_speed"] == "1.25"
        assert settings["atlas_voice_pitch_hz"] == "-8"
        assert settings["atlas_kokoro_blend_weight"] == "40"
        with pytest.raises(ValueError):
            store.set_settings({"atlas_voice_speed": "3"})
        with pytest.raises(ValueError):
            store.set_settings({"atlas_kokoro_blend_weight": "101"})
        with pytest.raises(ValueError):
            store.set_settings({"atlas_voice_pitch_hz": "-51"})
        store.set_settings({"atlas_kokoro_blend_voice": ""})

    def test_preview_overrides_apply_without_saving(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        seen = {}

        async def fake_edge(text, voice_name, speed=1.0, pitch_hz=0):
            seen.update(voice=voice_name, speed=speed, pitch_hz=pitch_hz)
            return b"mp3-preview"

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
        _a, _ct, provider, _l = asyncio.run(voice.tts(
            "Preview.", {"atlas_voice_provider": "edge",
                         "atlas_edge_voice": "en-GB-SoniaNeural",
                         "atlas_voice_speed": "1.2",
                         "atlas_voice_pitch_hz": "-8"}))
        assert provider == "edge"
        assert seen == {"voice": "en-GB-SoniaNeural", "speed": 1.2,
                        "pitch_hz": -8}
        # Preview must not persist the unsaved choices.
        assert store.get_settings()["atlas_edge_voice"] == "en-GB-RyanNeural"


class TestNvidiaSpeechSlot:
    """NVIDIA speech = configured slot on the existing key; brain
    routing untouched. Unconfigured = skipped, no network attempt."""

    def test_provider_values_and_settings_validation(self, atlas_db):
        from dashboard.api.services.atlas import store
        store.set_settings({"atlas_stt_provider": "nvidia",
                            "atlas_voice_provider": "nvidia",
                            "atlas_nvidia_stt_model": "nvidia/parakeet-x",
                            "atlas_nvidia_tts_model": "nvidia/magpie-x",
                            "atlas_nvidia_voice": "en-GB-1"})
        settings = store.get_settings()
        assert settings["atlas_nvidia_stt_model"] == "nvidia/parakeet-x"
        # Removed/never-added external legs stay rejected.
        for key, bad in (("atlas_stt_provider", "groq"),
                         ("atlas_stt_provider", "deepgram"),
                         ("atlas_voice_provider", "groq"),
                         ("atlas_voice_provider", "deepgram")):
            with pytest.raises(ValueError):
                store.set_settings({key: bad})
        store.set_settings({"atlas_nvidia_stt_model": "",
                            "atlas_nvidia_tts_model": ""})

    def test_stt_auto_keyless_local_nvidia_pin_only(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        store.set_settings({"atlas_nvidia_stt_model": "nvidia/asr-x"})
        voice._nv_reset()
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "nvapi-test")
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_transcribe_moonshine",
                            lambda audio, **kw: (_ for _ in ()).throw(RuntimeError("no moonshine")))
        monkeypatch.setattr(voice, "_transcribe_local",
                            lambda audio, model, **kw: "local text")

        async def fake_nvidia(audio, filename, ctype, settings):
            return {"text": "nvidia text", "provider": "nvidia",
                    "model": settings["atlas_nvidia_stt_model"]}

        monkeypatch.setattr(voice, "_transcribe_nvidia", fake_nvidia)
        # Auto is keyless: local even with an NVIDIA key present.
        result = asyncio.run(voice.transcribe(b"audio"))
        assert result["provider"] == "whisper-local"
        # Explicit pin still reaches NVIDIA.
        store.set_settings({"atlas_stt_provider": "nvidia"})
        result = asyncio.run(voice.transcribe(b"audio"))
        assert result["provider"] == "nvidia"
        assert result["text"] == "nvidia text"

    def test_stt_auto_unconfigured_nvidia_and_groq_env_ignored(
            self, atlas_db, monkeypatch):
        # No NVIDIA key: auto goes straight to local, and a stray
        # GROQ_API_KEY no longer creates a leg.
        from dashboard.api.services.atlas import voice
        monkeypatch.setenv("GROQ_API_KEY", "gsk-should-be-ignored")
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "")
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_transcribe_moonshine",
                            lambda audio, **kw: (_ for _ in ()).throw(RuntimeError("no moonshine")))
        monkeypatch.setattr(voice, "_transcribe_local",
                            lambda audio, model, **kw: "local text")
        result = asyncio.run(voice.transcribe(b"audio"))
        assert result["provider"] == "whisper-local"
        assert voice._stt_chain("auto") == ["moonshine", "whisper"]
        assert voice._tts_chain("auto") == ["edge", "piper"]
        assert voice._tts_chain("edge") == ["edge"]
        assert voice._tts_chain("piper") == ["piper"]
        assert "kokoro" not in voice._tts_chain("auto")

    def test_tts_auto_keyless_edge_nvidia_pin_only(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        store.set_settings({"atlas_nvidia_tts_model": "nvidia/tts-x"})
        voice._nv_reset()
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "nvapi-test")
        monkeypatch.setattr(voice, "_has_module", lambda name: True)

        async def fake_edge(text, voice_name, speed=1.0, pitch_hz=0):
            return b"mp3-edge"

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)

        async def fake_nvidia(text, speed, settings):
            return b"mp3-nvidia"

        monkeypatch.setattr(voice, "_tts_nvidia", fake_nvidia)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "/voices/en_GB.onnx")
        monkeypatch.setattr(
            voice, "_tts_piper_sync",
            lambda text, path, speed=1.0: b"RIFF-piper")
        audio, _ct, provider, _l = asyncio.run(voice.tts("All idle."))
        assert provider == "edge"
        store.set_settings({"atlas_voice_provider": "nvidia"})
        _a, _ct, provider, _l = asyncio.run(voice.tts("All idle."))
        assert provider == "nvidia"

    def test_kokoro_never_in_auto_even_when_edge_and_piper_fail(
            self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "")
        monkeypatch.setattr(
            voice, "_kokoro_paths",
            lambda settings=None: ("/m/kokoro-v1.0.onnx", "/m/voices.bin"))
        monkeypatch.setattr(voice, "_api_key", lambda: "")
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "")
        called = []
        monkeypatch.setattr(
            voice, "_tts_kokoro_sync",
            lambda *a, **kw: called.append(1) or b"RIFF")

        async def broken_edge(text, voice_name, speed=1.0, pitch_hz=0):
            raise RuntimeError("403")

        monkeypatch.setattr(voice, "_tts_edge", broken_edge)
        with pytest.raises(voice.VoiceUpstreamError):
            asyncio.run(voice.tts("All idle."))
        assert called == []

    def test_nvidia_upstream_shape_and_key_not_echoed(
            self, atlas_db, monkeypatch):
        import httpx

        from dashboard.api.services.atlas import store, voice
        store.set_settings({"atlas_nvidia_stt_model": "nvidia/parakeet-tdt-0.6b",
                            "atlas_nvidia_tts_model": "nvidia/magpie-tts-multilingual",
                            "atlas_nvidia_voice": "en-GB-1"})
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "nvapi-secret")
        seen = {}

        class FakeResp:
            status_code = 200
            content = b"mp3-bytes"

            def json(self):
                return {"text": " heard "}

        class FakeClient:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, data=None,
                           files=None, json=None):
                seen.setdefault("calls", []).append(
                    {"url": url, "headers": headers, "data": data,
                     "json": json})
                return FakeResp()

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
        settings = store.get_settings()
        result = asyncio.run(voice._transcribe_nvidia(
            b"audio", "a.webm", "audio/webm", settings))
        assert result == {"text": "heard", "provider": "nvidia",
                          "model": "nvidia/parakeet-tdt-0.6b"}
        audio = asyncio.run(voice._tts_nvidia("Hi.", 1.0, settings))
        assert audio == b"mp3-bytes"
        calls = seen["calls"]
        assert calls[0]["url"].endswith("/v1/audio/transcriptions")
        assert "invocation.api.nvcf.nvidia.com" in calls[0]["url"]
        assert calls[0]["data"]["language"] == "en-GB"
        assert calls[1]["url"].endswith("/v1/audio/synthesize")
        assert calls[1]["data"]["voice"] == "en-GB-1"
        assert all(c["headers"]["Authorization"] == "Bearer nvapi-secret"
                   for c in calls)
        assert "nvapi-secret" not in str(result)

    def test_status_reports_nvidia_and_chains(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "/voices/en_GB.onnx")
        monkeypatch.setattr(voice, "_api_key", lambda: "")
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "")
        status = voice.status()
        assert status["stt"]["chain"] == ["moonshine", "whisper"]
        assert status["stt"]["nvidia_configured"] is False
        assert status["stt"]["ready"] == "moonshine"
        assert status["tts"]["chain"] == ["edge", "piper"]
        assert status["tts"]["kokoro_auto"] is False
        store.set_settings({"atlas_nvidia_stt_model": "nvidia/asr-x",
                            "atlas_nvidia_tts_model": "nvidia/tts-x"})
        voice._nv_reset()
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "nvapi-test")
        status = voice.status()
        # Keyless auto: NVIDIA key present changes nothing.
        assert status["stt"]["ready"] == "moonshine"
        assert status["tts"]["ready"] == "edge"


class TestLocalSttOptimisation:
    def test_whisper_settings_validation(self, atlas_db):
        from dashboard.api.services.atlas import store
        store.set_settings({"atlas_whisper_model": "base.en",
                            "atlas_whisper_beam_size": "3",
                            "atlas_whisper_vad_min_silence_ms": "300"})
        settings = store.get_settings()
        assert settings["atlas_whisper_model"] == "base.en"
        assert settings["atlas_whisper_beam_size"] == "3"
        for bad in ({"atlas_whisper_model": "../../etc/passwd"},
                    {"atlas_whisper_model": "huge.en"},
                    {"atlas_whisper_beam_size": "9"},
                    {"atlas_whisper_vad_min_silence_ms": "50"}):
            with pytest.raises(ValueError):
                store.set_settings(bad)

    def test_transcribe_local_beam_vad_hotwords(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        store.set_settings({"atlas_whisper_beam_size": "3",
                            "atlas_whisper_vad_min_silence_ms": "300"})
        seen = {}

        class Seg:
            text = " hello atlas "

        class FakeModel:
            def transcribe(self, decoded, **kw):
                seen.update(kw)
                seen["decoded"] = decoded
                return [Seg()], None

        monkeypatch.setattr(voice, "_load_whisper_locked",
                            lambda name: FakeModel())
        monkeypatch.setattr(voice, "_decode_audio", lambda audio: "samples")
        text = voice._transcribe_local(b"audio", "tiny.en")
        assert text == "hello atlas"
        assert seen["beam_size"] == 3
        assert seen["vad_filter"] is True
        assert seen["vad_parameters"]["min_silence_duration_ms"] == 300
        assert "Atlas" in seen["hotwords"]
        # Partials are always greedy regardless of the final beam.
        voice._transcribe_local(b"audio", "tiny.en", partial=True)
        assert seen["beam_size"] == 1

    def test_partial_local_only_busy_and_cached(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        calls = []

        def fake_local(audio, model, **kw):
            calls.append(kw)
            return "partial text"

        monkeypatch.setattr(voice, "_transcribe_moonshine",
                            lambda audio, **kw: (_ for _ in ()).throw(RuntimeError("no moonshine")))
        monkeypatch.setattr(voice, "_transcribe_local", fake_local)
        voice._partial_cache.clear()
        result = asyncio.run(voice.transcribe(
            b"\x00\x00" * 1600, partial=True, audio_format="pcm16"))
        assert result["partial"] is True and result["final"] is False
        assert result["provider"] == "whisper-local"
        assert calls[0]["pcm16"] is True and calls[0]["partial"] is True
        again = asyncio.run(voice.transcribe(
            b"\x00\x00" * 1600, partial=True, audio_format="pcm16"))
        assert again.get("cached") is True
        assert len(calls) == 1

        def busy_local(audio, model, **kw):
            raise voice.VoiceBusyError("busy")

        monkeypatch.setattr(voice, "_transcribe_moonshine",
                            lambda audio, **kw: (_ for _ in ()).throw(RuntimeError("no moonshine")))
        monkeypatch.setattr(voice, "_transcribe_local", busy_local)
        voice._partial_cache.clear()
        result = asyncio.run(voice.transcribe(b"other", partial=True))
        assert result["busy"] is True and result["text"] == ""

    def test_warmup_states(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: False)
        assert voice.warmup()["state"] == "unavailable"
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_load_moonshine",
                            lambda size="base": None)
        monkeypatch.setattr(voice, "_moonshine_ready",
                            lambda size="base": False)
        monkeypatch.setattr(voice, "_whisper_model_cached",
                            lambda name: False)
        monkeypatch.delenv("ATLAS_VOICE_WARMUP", raising=False)
        voice._warm_state = "cold"
        # Passive warm never downloads.
        assert voice.warmup()["state"] == "cold"


class TestFillerAudio:
    def test_filler_synthesises_once_then_cache_hit(
            self, atlas_db, monkeypatch, tmp_path):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_filler_dir",
                            lambda: tmp_path / "filler")
        voice._filler_mem.clear()
        calls = []

        async def fake_edge(text, voice_name, speed=1.0, pitch_hz=0):
            calls.append(text)
            return f"mp3:{text}".encode()

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "")
        audio, ctype, provider, hit = asyncio.run(voice.filler_audio(0))
        assert (provider, hit) == ("edge", False)
        assert audio == b"mp3:One moment."
        audio2, _ct, _p, hit2 = asyncio.run(voice.filler_audio(0))
        assert hit2 is True and audio2 == audio
        assert calls == ["One moment."]
        # Disk cache survives a memory clear (restart).
        voice._filler_mem.clear()
        _a, _ct, _p, hit3 = asyncio.run(voice.filler_audio(0))
        assert hit3 is True and len(calls) == 1
        assert voice.filler_status()["cached"] == 1
        with pytest.raises(voice.VoiceUpstreamError):
            asyncio.run(voice.filler_audio(99))

    def test_partial_filler_warm_routes(self, atlas_db, monkeypatch,
                                         tmp_path):
        import base64

        from dashboard.api.services.atlas import voice
        from tests._chat_helpers import signed_in_client
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_filler_dir",
                            lambda: tmp_path / "filler")
        voice._filler_mem.clear()
        voice._partial_cache.clear()
        monkeypatch.setattr(
            voice, "_transcribe_moonshine",
            lambda audio, **kw: (_ for _ in ()).throw(
                RuntimeError("no moonshine")))
        monkeypatch.setattr(voice, "_load_moonshine",
                            lambda size="base": None)
        monkeypatch.setattr(
            voice, "_transcribe_local",
            lambda audio, model, **kw: "partial words")

        async def fake_edge(text, voice_name, speed=1.0, pitch_hz=0):
            return b"mp3-filler"

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "")
        client = signed_in_client("correct horse battery", step_up=False)

        resp = client.post("/api/chat/atlas/voice/transcribe/partial",
                           json={"audio_base64": base64.b64encode(
                               b"\x00\x00" * 800).decode(),
                               "format": "pcm16"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["partial"] is True
        assert resp.json()["text"] == "partial words"

        resp = client.get("/api/chat/atlas/voice/fillers")
        assert resp.status_code == 200, resp.text
        assert resp.json()["fillers"][0]["text"] == "One moment."
        resp = client.get("/api/chat/atlas/voice/filler/0")
        assert resp.status_code == 200, resp.text
        assert resp.content == b"mp3-filler"
        assert resp.headers["x-atlas-filler-cache"] == "miss"
        resp = client.get("/api/chat/atlas/voice/filler/0")
        assert resp.headers["x-atlas-filler-cache"] == "hit"
        assert client.get(
            "/api/chat/atlas/voice/filler/99").status_code == 404

        resp = client.post("/api/chat/atlas/voice/warm", json={})
        assert resp.status_code == 200, resp.text
        assert "stt" in resp.json() and "filler" in resp.json()


class TestMoonshineBaseConditioningRescue:
    """Base-by-default, audio conditioning, suspect rescue, names."""

    def test_moonshine_model_setting(self, atlas_db):
        from dashboard.api.services.atlas import store, voice
        assert store.get_settings()["atlas_moonshine_model"] == "base"
        store.set_settings({"atlas_moonshine_model": "tiny"})
        assert voice._moonshine_size() == "tiny"
        with pytest.raises(ValueError):
            store.set_settings({"atlas_moonshine_model": "huge"})
        with pytest.raises(ValueError):
            store.set_settings({"atlas_moonshine_model": "../base"})
        # Unknown stored value (legacy/hand-edited) falls back to base.
        assert voice._moonshine_size(
            {"atlas_moonshine_model": "wat"}) == "base"
        assert voice._moonshine_size({}) == "base"

    def test_moonshine_dir_per_size(self, atlas_db, monkeypatch, tmp_path):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_model_dir", lambda: str(tmp_path))
        assert voice._moonshine_dir("base").name == \
            "moonshine-base-quantized"
        assert voice._moonshine_dir("tiny").name == \
            "moonshine-tiny-quantized"
        assert voice._moonshine_ready("base") is False
        d = voice._moonshine_dir("base")
        d.mkdir(parents=True)
        for name in ("encoder_model.onnx", "decoder_model_merged.onnx",
                     "tokenizer.json"):
            (d / name).write_bytes(b"x")
        assert voice._moonshine_ready("base") is True
        assert voice._moonshine_ready("tiny") is False

    def test_moonshine_past_shapes_derived_per_size(self, atlas_db):
        # tiny = 6 layers x 8 heads x 36; base = 8 x 8 x 52. The
        # KV cache must follow the decoder, not a hardcoded shape.
        from dashboard.api.services.atlas import voice

        class Inp:
            def __init__(self, name, shape):
                self.name, self.shape = name, shape

        class Dec:
            def __init__(self, layers, head_dim):
                self._inputs = [Inp("input_ids", ["b", "s"])] + [
                    Inp(f"past_key_values.{i}.{a}.{b}",
                        ["b", 8, "past", head_dim])
                    for i in range(layers)
                    for a in ("decoder", "encoder")
                    for b in ("key", "value")]

            def get_inputs(self):
                return self._inputs

        tiny = voice._moonshine_past(Dec(6, 36))
        assert len(tiny) == 24
        assert tiny["past_key_values.5.encoder.value"].shape == (0, 8, 1, 36)
        base = voice._moonshine_past(Dec(8, 52))
        assert len(base) == 32
        assert base["past_key_values.7.decoder.key"].shape == (0, 8, 1, 52)

    def test_conditioning_quiet_dc_and_padding(self, atlas_db):
        np = pytest.importorskip("numpy")
        from dashboard.api.services.atlas import voice
        t = np.arange(16000, dtype=np.float32) / 16000
        quiet = 0.3 + 0.02 * np.sin(2 * np.pi * 200 * t)  # DC + quiet
        out = voice._condition_audio(quiet.astype(np.float32))
        assert out.size == 16000 + 8000  # 250ms pad each end
        # pads stay quiet vs the normalised peak (FFT ringing only)
        assert float(np.max(np.abs(out[:4000]))) < 0.15
        assert float(np.max(np.abs(out[-4000:]))) < 0.15
        assert abs(float(np.mean(out))) < 0.01  # DC gone
        assert float(np.max(np.abs(out))) > 0.5  # normalised up
        # Clipping attenuated; normal level left alone; silence
        # not pumped into fake speech.
        loud = voice._condition_audio(
            (1.4 * np.sin(2 * np.pi * 200 * t)).astype(np.float32))
        assert float(np.max(np.abs(loud))) <= 0.951
        normal = voice._condition_audio(
            (0.6 * np.sin(2 * np.pi * 200 * t)).astype(np.float32))
        assert 0.5 < float(np.max(np.abs(normal))) < 0.7
        silence = voice._condition_audio(
            np.zeros(16000, dtype=np.float32))
        assert float(np.max(np.abs(silence))) == 0.0
        # Non-array (ffmpeg-missing BytesIO path) passes through.
        sentinel = object()
        assert voice._condition_audio(sentinel) is sentinel

    def test_prepare_pcm16_and_container(self, atlas_db):
        np = pytest.importorskip("numpy")
        import io
        import shutil
        import wave

        from dashboard.api.services.atlas import voice
        t = np.arange(8000, dtype=np.float32) / 16000
        quiet = (0.03 * np.sin(2 * np.pi * 200 * t))
        pcm = (quiet * 32767).astype("<i2").tobytes()
        stats = {}
        out = voice._prepare_samples(pcm, True, stats)
        assert stats["duration_s"] == 0.5
        assert stats["peak"] < 0.05
        assert float(np.max(np.abs(out))) > 0.5
        if shutil.which("ffmpeg"):
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1); wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(pcm)
            stats = {}
            out = voice._prepare_samples(buf.getvalue(), False, stats)
            assert abs(stats["duration_s"] - 0.5) < 0.05
            assert float(np.max(np.abs(out))) > 0.5

    def test_suspect_and_score(self, atlas_db):
        from dashboard.api.services.atlas import voice
        assert voice._transcript_suspect("", 4.0) == "empty"
        assert voice._transcript_suspect("yes", 4.0) == "too-short"
        assert voice._transcript_suspect("yes", 1.0) == ""
        assert voice._transcript_suspect(
            "thank you thank you thank you", 5.0) == "repeated-token"
        assert voice._transcript_suspect(
            "hmm hmm hmm hmm", 3.0) == "repeated-token"
        assert voice._transcript_suspect(
            "brrrt shhh krk", 3.0) == "no-vowels"
        assert voice._transcript_suspect(
            "ask Claude to check the dashboard build", 4.0) == ""
        assert voice._transcript_score(
            "ask Claude to check the dashboard build", 4.0) > \
            voice._transcript_score("yes", 4.0) > \
            voice._transcript_score("", 4.0)

    def test_agent_name_correction_conservative(self, atlas_db):
        from dashboard.api.services.atlas import voice
        fix = voice._correct_agent_names
        assert fix("ask clawed code to fix it") == \
            "ask Claude Code to fix it"
        assert fix("tell code x and hermis") == "tell Codex and Hermes"
        assert fix("Atlas asked cord code to check") == \
            "Atlas asked Claude Code to check"
        assert fix("tell Kodak's and Hermes to stop") == \
            "tell Codex and Hermes to stop"
        assert fix("open code is timing out") == \
            "OpenCode is timing out"
        assert fix("ask open code to read the vault") == \
            "ask OpenCode to read the vault"
        assert fix("ask cloud to check") == "ask Claude to check"
        assert fix("ask pie what time it is") == "ask Pi what time it is"
        assert fix("atlas, what is claude doing") == \
            "Atlas, what is Claude doing"
        # Ordinary speech untouched.
        assert fix("the cloud is grey over Wigan") == \
            "the cloud is grey over Wigan"
        assert fix("a slice of pie for tea") == "a slice of pie for tea"
        assert fix("open the code editor please") == \
            "open the code editor please"
        # Wake dogfood 2026-12-31: duplicated segment + art folder.
        assert fix(
            "get Claude get Claude Go and get Claude to read the "
            "art folder and tell me what it does") == \
            "Go and get Claude to read the Atlas folder and tell " \
            "me what it does"
        assert fix("show me the art folder photos") == \
            "show me the art folder photos"
        assert fix("very very good") == "very very good"

    def _fake_legs(self, monkeypatch, voice, moon_text, whisper_text,
                   duration=4.0):
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_whisper_model_cached",
                            lambda name: False)
        seen = {}

        def fake_moon(audio, **kw):
            if kw.get("stats_out") is not None:
                kw["stats_out"].update(
                    duration_s=duration, rms=0.01, peak=0.05)
            seen["moon_size"] = kw.get("size")
            return moon_text

        def fake_whisper(audio, model, **kw):
            seen["whisper_model"] = model
            if kw.get("stats_out") is not None:
                kw["stats_out"].update(
                    duration_s=duration, rms=0.01, peak=0.05)
            return whisper_text

        monkeypatch.setattr(voice, "_transcribe_moonshine", fake_moon)
        monkeypatch.setattr(voice, "_transcribe_local", fake_whisper)
        return seen

    def test_suspect_moonshine_rescued_by_whisper(
            self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        seen = self._fake_legs(
            monkeypatch, voice, "",
            "ask Claude to check the dashboard")
        result = asyncio.run(voice.transcribe(b"audio"))
        assert result["provider"] == "whisper-local"
        assert result["model"] == "tiny.en"  # base.en not cached
        assert result["fallback"] == "whisper:empty"
        assert result["text"] == "ask Claude to check the dashboard"
        assert seen["moon_size"] == "base"

    def test_rescue_prefers_cached_base_en(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        seen = self._fake_legs(monkeypatch, voice, "yes",
                               "put the blue bin out on Tuesday")
        monkeypatch.setattr(voice, "_whisper_model_cached",
                            lambda name: name == "base.en")
        result = asyncio.run(voice.transcribe(b"audio"))
        assert result["provider"] == "whisper-local"
        assert result["model"] == "base.en"
        assert result["fallback"] == "whisper:too-short"
        assert seen["whisper_model"] == "base.en"

    def test_rescue_keeps_better_moonshine(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        self._fake_legs(monkeypatch, voice, "yes", "")
        result = asyncio.run(voice.transcribe(b"audio"))
        assert result["provider"] == "moonshine-local"
        assert result["text"] == "yes"
        assert "fallback" not in result

    def test_good_moonshine_no_rescue_and_pin_respected(
            self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        seen = self._fake_legs(
            monkeypatch, voice, "ask clawed to check the build",
            "whisper should not run")
        result = asyncio.run(voice.transcribe(b"audio"))
        assert result["provider"] == "moonshine-local"
        assert result["model"] == "moonshine-base-quantized"
        assert result["text"] == "ask Claude to check the build"
        assert "whisper_model" not in seen
        # Explicit moonshine pin: suspect text is NOT rescued.
        store.set_settings({"atlas_stt_provider": "moonshine"})
        seen = self._fake_legs(monkeypatch, voice, "", "rescue text here")
        result = asyncio.run(voice.transcribe(b"audio"))
        assert result["provider"] == "moonshine-local"
        assert result["text"] == ""
        assert "whisper_model" not in seen

    def test_partial_never_rescues(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        seen = self._fake_legs(monkeypatch, voice, "", "rescue text")
        voice._partial_cache.clear()
        result = asyncio.run(voice.transcribe(
            b"\x00\x00" * 800, partial=True, audio_format="pcm16"))
        assert result["partial"] is True
        assert result["provider"] == "moonshine-local"
        assert "whisper_model" not in seen

    def test_status_reports_moonshine_model(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "/voices/en_GB.onnx")
        monkeypatch.setattr(voice, "_api_key", lambda: "")
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "")
        monkeypatch.setattr(voice, "_moonshine_ready",
                            lambda size="base": False)
        monkeypatch.setattr(voice, "_load_moonshine",
                            lambda size="base": None)
        status = voice.status()
        assert status["stt"]["ready"] == "moonshine"
        assert status["stt"]["model"] == "moonshine-base-quantized"
        assert status["stt"]["moonshine_model"] == "base"
        assert status["stt"]["moonshine_cached"] is False
        store.set_settings({"atlas_moonshine_model": "tiny"})
        status = voice.status()
        assert status["stt"]["model"] == "moonshine-tiny-quantized"

    def test_warmup_passive_never_downloads(self, atlas_db, monkeypatch):
        import threading

        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_moonshine_ready",
                            lambda size="base": False)
        monkeypatch.setattr(voice, "_whisper_model_cached",
                            lambda name: False)
        monkeypatch.delenv("ATLAS_VOICE_WARMUP", raising=False)
        voice._moon_sessions.pop("base", None)
        voice._moon_warming.discard("base")
        loaded = threading.Event()
        monkeypatch.setattr(
            voice, "_load_moonshine",
            lambda size="base": loaded.set())
        info = voice.warmup(_passive=True)
        assert info["moonshine"] == {
            "model": "moonshine-base-quantized", "state": "cold",
            "cached": False}
        assert not loaded.is_set()
        # Call-open warmup does fetch/load base in the background.
        info = voice.warmup()
        assert info["moonshine"]["state"] == "warming"
        assert loaded.wait(timeout=5)

    def test_stt_logging_stats_no_transcript(
            self, atlas_db, monkeypatch, caplog):
        import logging

        from dashboard.api.services.atlas import voice
        self._fake_legs(monkeypatch, voice,
                        "zebra banana helicopter", "unused")
        with caplog.at_level(logging.INFO,
                             logger="atlas.operator.voice"):
            asyncio.run(voice.transcribe(b"audio"))
        assert "provider=moonshine-local" in caplog.text
        assert "model=moonshine-base-quantized" in caplog.text
        assert "rms=0.01" in caplog.text and "peak=0.05" in caplog.text
        assert "zebra" not in caplog.text


class TestPiperNaturalness:
    def test_trim_pcm_removes_excess_silence(self):
        import array
        from dashboard.api.services.atlas.voice import _trim_piper_pcm
        samples = array.array("h", [0] * 22050 + [4000] * 2205 + [0] * 22050)
        trimmed = _trim_piper_pcm(samples.tobytes(), 22050)
        assert 2205 * 2 < len(trimmed) < 5000 * 2
