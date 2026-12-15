"""Capability gate: image/video/voice to incapable models is blocked
with a plain message, never sent upstream."""
from dashboard.api.services import model_service
from dashboard.api.services.chat import attachments


def _fake_catalogue(mods):
    return lambda provider, free_only=True: {
        "ok": True, "models": [{"id": "x/model:free", "modalities": mods}]}


def test_image_blocked_for_text_only(monkeypatch):
    monkeypatch.setattr(model_service, "catalogue", _fake_catalogue(["text"]))
    msg = model_service.capability_block("openrouter", "x/model:free", ["image"])
    assert msg and "does not allow images" in msg and "x/model:free" in msg


def test_video_blocked_for_text_only(monkeypatch):
    monkeypatch.setattr(model_service, "catalogue", _fake_catalogue(["text"]))
    msg = model_service.capability_block("openrouter", "x/model:free", ["video"])
    assert msg and "does not allow videos" in msg


def test_voice_blocked_without_audio(monkeypatch):
    monkeypatch.setattr(model_service, "catalogue",
                        _fake_catalogue(["text", "image"]))
    msg = model_service.capability_block("openrouter", "x/model:free", ["audio"])
    assert msg and "does not allow voice notes" in msg


def test_allowed_when_modalities_present(monkeypatch):
    monkeypatch.setattr(model_service, "catalogue",
                        _fake_catalogue(["text", "image", "audio"]))
    assert model_service.capability_block(
        "openrouter", "x/model:free", ["image", "audio"]) is None


def test_unknown_model_not_false_blocked_for_image(monkeypatch):
    monkeypatch.setattr(model_service, "catalogue",
                        lambda provider, free_only=True: {"ok": True, "models": []})
    assert model_service.capability_block(
        "openrouter", "unknown/model", ["image"]) is None


def test_audio_sniff():
    assert attachments.sniff(b"ID3" + b"\x00" * 20)[0] == "audio"
    assert attachments.sniff(b"RIFF\x00\x00\x00\x00WAVEfmt ")[0] == "audio"
    assert attachments.sniff(b"OggS" + b"\x00" * 20)[0] == "audio"
