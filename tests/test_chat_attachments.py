"""Composer attachments: upload validation, storage, per-harness delivery.

Covers the voice/image/video partition: magic-byte sniffing (client
mime/filename never trusted), owner-checked serving ids (traversal is
a 404), video frame extraction, and the exact delivery shapes each
harness transport builds (Claude base64 blocks via runtime, Codex
localImage / exec -i, Hermes ACP image blocks / one-shot path note).
"""
from __future__ import annotations

import base64
import json
import shutil
import struct
import subprocess
import zlib

import pytest

from dashboard.api import config
from dashboard.api.services.chat import attachments as att
from dashboard.api.services.chat import hermes_acp, providers

OWNER = "owner-a"
OTHER = "owner-b"


def _png(w=8, h=8) -> bytes:
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\xff\x7f\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


@pytest.fixture()
def attach_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    return tmp_path


def _upload(data: bytes, name="pic.png", owner=OWNER):
    return att.store_upload(owner, name, base64.b64encode(data).decode())


class TestSniffAndStore:
    def test_png_roundtrip_owner_checked(self, attach_tmp):
        rec = _upload(_png())
        assert rec["kind"] == "image" and rec["mime"] == "image/png"
        meta = att.load(rec["id"], OWNER)
        assert meta is not None
        assert att.file_path(meta).read_bytes() == _png()
        assert att.load(rec["id"], OTHER) is None

    def test_client_filename_never_a_path(self, attach_tmp):
        rec = _upload(_png(), name="../../etc/evil.png")
        meta = att.load(rec["id"], OWNER)
        assert meta["name"] == "evil.png"
        assert att.file_path(meta).parent == att.attach_dir()

    @pytest.mark.parametrize("bad", [
        "../" + "a" * 32, "a" * 31, "A" * 32, "a" * 32 + "/x",
        "..%2f" + "a" * 30, "", "g" * 32,
    ])
    def test_traversal_ids_are_unknown(self, attach_tmp, bad):
        assert att.load(bad, OWNER) is None

    def test_rejects_non_media_and_svg(self, attach_tmp):
        with pytest.raises(ValueError, match="unsupported"):
            _upload(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
                    name="x.svg")
        with pytest.raises(ValueError, match="unsupported"):
            _upload(b"MZ\x90\x00 executable", name="x.png")

    def test_rejects_bad_base64_and_empty(self, attach_tmp):
        with pytest.raises(ValueError, match="base64"):
            att.store_upload(OWNER, "x.png", "!!!not-base64!!!")
        with pytest.raises(ValueError, match="empty"):
            att.store_upload(OWNER, "x.png", "")

    def test_image_size_cap(self, attach_tmp, monkeypatch):
        monkeypatch.setattr(att, "MAX_IMAGE_BYTES", 64)
        with pytest.raises(ValueError, match="too large"):
            _upload(_png(64, 64))

    def test_resolve_for_send_owner_and_count(self, attach_tmp):
        rec = _upload(_png())
        out = att.resolve_for_send([rec["id"]], OWNER)
        assert out[0]["images"][0]["mime"] == "image/png"
        with pytest.raises(ValueError, match="unknown attachment"):
            att.resolve_for_send([rec["id"]], OTHER)
        with pytest.raises(ValueError, match="at most"):
            att.resolve_for_send([rec["id"]] * 5, OWNER)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
class TestVideoFrames:
    def test_mp4_frames_extracted(self, attach_tmp, tmp_path):
        src = tmp_path / "clip.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=2:size=160x120:rate=10",
             "-pix_fmt", "yuv420p", str(src)],
            check=True, capture_output=True, timeout=60)
        rec = _upload(src.read_bytes(), name="clip.mp4")
        assert rec["kind"] == "video"
        assert rec["frames"] >= 1
        assert "frame" in rec["note"]
        meta = att.load(rec["id"], OWNER)
        delivery = att.delivery_record(meta)
        assert delivery["images"]
        assert all(i["mime"] == "image/jpeg" for i in delivery["images"])
        note = att.harness_note([delivery])
        assert "frame" in note and "clip.mp4" in note


class TestDeliveryShapes:
    def _rec(self, tmp_path):
        p = tmp_path / "img.png"
        p.write_bytes(_png())
        return {"id": "a" * 32, "kind": "image", "name": "img.png",
                "mime": "image/png", "path": str(p),
                "images": [{"path": str(p), "mime": "image/png"}],
                "note": ""}

    def test_codex_app_server_local_image(self, tmp_path):
        turn = providers.Turn(prompt="what?", attachments=[self._rec(tmp_path)])
        params = providers.codex_turn_params(turn, "ask", "thread-1")
        assert params["input"][0] == {"type": "text", "text": "what?"}
        assert params["input"][1] == {
            "type": "localImage", "path": str(tmp_path / "img.png")}

    def test_codex_exec_image_flag(self, tmp_path, monkeypatch):
        adapter = providers.CodexAdapter()
        monkeypatch.setattr(adapter, "available", lambda: "/bin/codex")
        turn = providers.Turn(prompt="what?", attachments=[self._rec(tmp_path)])
        argv = adapter.argv(turn)
        assert argv is not None
        assert argv[argv.index("-i") + 1] == str(tmp_path / "img.png")
        assert argv.index("-i") < argv.index("what?")

    def test_hermes_acp_image_block(self, tmp_path):
        turn = providers.Turn(prompt="what?", attachments=[self._rec(tmp_path)])
        ctx = hermes_acp.new_ctx(turn, "ask")
        blocks = hermes_acp.prompt_blocks(ctx)
        assert blocks[0] == {"type": "text", "text": "what?"}
        assert blocks[1]["type"] == "image"
        assert blocks[1]["mimeType"] == "image/png"
        assert base64.b64decode(blocks[1]["data"]) == _png()

    def test_hermes_oneshot_path_note(self, tmp_path, monkeypatch):
        adapter = providers.HermesAdapter()
        monkeypatch.setattr(adapter, "available", lambda: "/bin/hermes")
        turn = providers.Turn(prompt="what?", attachments=[self._rec(tmp_path)])
        argv = adapter.argv(turn)
        assert argv is not None
        joined = " ".join(argv)
        assert str(tmp_path / "img.png") in joined
        assert "Attached image" in joined

    def test_marker_format(self, tmp_path):
        assert att.marker(self._rec(tmp_path)) == \
            f"[[attachment:{'a' * 32}:image:img.png]]"

    def test_capabilities_honest_voice(self):
        caps = att.capabilities()
        assert caps["voice"]["server_transcription"] is False
        assert "whisper" in caps["voice"]["reason"]
        # Image capabilities now include opencode and pi in addition to the original three
        assert set(caps["image"]) == {"claude", "codex", "hermes", "opencode", "pi"}


class TestUploadRoute:
    # FastAPI's telemetry import warns via opentelemetry._logs in this
    # venv; the suite-wide error::DeprecationWarning turns any FastAPI
    # import into a failure (pre-existing, hits existing route tests).
    @pytest.mark.filterwarnings("ignore::DeprecationWarning")
    def test_route_requires_auth(self, attach_tmp):
        # Mini app with just this router: importing dashboard.api.main
        # trips a pre-existing opentelemetry DeprecationWarning-as-error
        # in this venv (existing TestRoutes error the same way).
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from dashboard.api.routers.chat_pkg import attachments as routes
        app = FastAPI()
        app.include_router(routes.router)
        client = TestClient(app, raise_server_exceptions=False)
        r = client.post("/api/chat/attachments", json={
            "filename": "x.png",
            "data_base64": base64.b64encode(_png()).decode()})
        assert r.status_code == 401
        r = client.get("/api/chat/attachments/" + "a" * 32)
        assert r.status_code == 401
        r = client.get("/api/chat/capabilities")
        assert r.status_code == 401
