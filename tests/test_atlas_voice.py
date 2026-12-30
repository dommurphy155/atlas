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
    def test_defaults_are_auto_local_first(self, atlas_db):
        from dashboard.api.services.atlas import store
        settings = store.get_settings()
        assert settings["atlas_voice_provider"] == "auto"
        assert settings["atlas_stt_provider"] == "auto"
        assert settings["atlas_whisper_model"] == "tiny.en"
        assert settings["atlas_edge_voice"] == "en-GB-RyanNeural"

    def test_provider_validation(self, atlas_db):
        from dashboard.api.services.atlas import store
        store.set_settings({"atlas_voice_provider": "piper"})
        with pytest.raises(ValueError):
            store.set_settings({"atlas_voice_provider": "skynet"})
        with pytest.raises(ValueError):
            store.set_settings({"atlas_stt_provider": "edge"})


class TestSttChain:
    def test_local_whisper_first(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(
            voice, "_transcribe_local",
            lambda audio, model: f"heard {len(audio)} bytes via {model}")
        result = asyncio.run(voice.transcribe(b"fake-audio"))
        assert result["provider"] == "whisper-local"
        assert result["model"] == "tiny.en"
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
    def test_edge_first(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)

        async def fake_edge(text, voice_name, speed=1.0):
            return f"mp3:{voice_name}:{text}".encode()

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
        audio, content_type, provider, latency = asyncio.run(
            voice.tts("All idle."))
        assert provider == "edge"
        assert content_type == "audio/mpeg"
        assert b"en-GB-RyanNeural" in audio
        assert latency >= 0

    def test_edge_failure_falls_to_piper(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "/voices/en_GB.onnx")

        async def broken_edge(text, voice_name, speed=1.0):
            raise RuntimeError("403 from unofficial endpoint")

        monkeypatch.setattr(voice, "_tts_edge", broken_edge)
        monkeypatch.setattr(
            voice, "_tts_piper_sync",
            lambda text, path, speed=1.0: b"RIFF-fake-wav")
        audio, content_type, provider, _latency = asyncio.run(
            voice.tts("All idle."))
        assert provider == "piper"
        assert content_type == "audio/wav"
        assert audio.startswith(b"RIFF")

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

        async def fake_edge(text, voice_name, speed=1.0):
            return b"mp3-edge"

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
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
        status = voice.status()
        assert status["configured"] is True
        assert status["stt"]["ready"] == "whisper"
        assert status["stt"]["local"] is True
        assert status["tts"]["ready"] == "edge"


class TestVoiceRoutes:
    def test_transcribe_and_tts_routes(self, atlas_db, monkeypatch):
        import base64

        from dashboard.api.services.atlas import voice
        from tests._chat_helpers import signed_in_client
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        monkeypatch.setattr(voice, "_transcribe_local",
                            lambda audio, model: "what are my agents doing")

        async def fake_edge(text, voice_name, speed=1.0):
            return b"fake-mp3-bytes"

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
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
        assert resp.json()["voice"]["stt"]["ready"] == "whisper"


class TestVoiceEditability:
    def test_speed_and_blend_validation(self, atlas_db):
        from dashboard.api.services.atlas import store
        store.set_settings({"atlas_voice_speed": "1.25",
                            "atlas_kokoro_blend_voice": "bm_lewis",
                            "atlas_kokoro_blend_weight": "40"})
        settings = store.get_settings()
        assert settings["atlas_voice_speed"] == "1.25"
        assert settings["atlas_kokoro_blend_weight"] == "40"
        with pytest.raises(ValueError):
            store.set_settings({"atlas_voice_speed": "3"})
        with pytest.raises(ValueError):
            store.set_settings({"atlas_kokoro_blend_weight": "101"})
        store.set_settings({"atlas_kokoro_blend_voice": ""})

    def test_preview_overrides_apply_without_saving(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import store, voice
        monkeypatch.setattr(voice, "_has_module", lambda name: True)
        seen = {}

        async def fake_edge(text, voice_name, speed=1.0):
            seen.update(voice=voice_name, speed=speed)
            return b"mp3-preview"

        monkeypatch.setattr(voice, "_tts_edge", fake_edge)
        _a, _ct, provider, _l = asyncio.run(voice.tts(
            "Preview.", {"atlas_voice_provider": "edge",
                         "atlas_edge_voice": "en-GB-SoniaNeural",
                         "atlas_voice_speed": "1.2"}))
        assert provider == "edge"
        assert seen == {"voice": "en-GB-SoniaNeural", "speed": 1.2}
        # Preview must not persist the unsaved choices.
        assert store.get_settings()["atlas_edge_voice"] == "en-GB-RyanNeural"
