"""Chat composer attachments: image/video upload, storage, delivery prep.

Uploads arrive as JSON base64 (the dashboard's CSRF middleware requires
application/json mutations and python-multipart is not a dependency).
Files are stored under DATA_DIR/chat-attachments/ named by a random id
plus an extension derived from sniffed magic bytes — the client filename
is display-only and never touches the filesystem path. A JSON sidecar
carries owner/kind/mime so serving and send-time resolution can enforce
ownership without a new DB table.

Per-harness delivery (verified against the installed CLIs):
  * Claude Code stream-json input: base64 image content blocks.
  * Codex app-server turn/start: {"type": "localImage", "path": ...}
    (generated schema, codex 0.164); exec fallback: -i <file>.
  * Hermes ACP session/prompt: {"type": "image", "data": b64,
    "mimeType": ...}; Hermes advertises promptCapabilities.image=True
    (acp_adapter/server.py) and converts to image_url parts. The
    one-shot fallback has no image channel, so it gets file paths in
    the prompt text instead (honest degradation, noted in the UI).
  * Video: no harness takes native video here, so ffmpeg extracts up
    to MAX_VIDEO_FRAMES stills and those travel as images; the UI and
    the prompt both say so.

Voice transcription: there is no server-side transcriber (no whisper
install, no proxy audio endpoint), so dictation is browser Web Speech
only. capabilities() reports that honestly instead of faking a
MediaRecorder upload path with nowhere to send it.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from ...config import DATA_DIR

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VIDEO_BYTES = 25 * 1024 * 1024
MAX_PER_MESSAGE = 4
MAX_VIDEO_FRAMES = 4
# Anthropic rejects base64 images over ~5MB; normalise bigger images to
# a delivery copy under this size (original kept for serving/preview).
DELIVERY_MAX_BYTES = 4_500_000
_ID_RE = re.compile(r"^[a-f0-9]{32}$")

# magic -> (kind, mime, ext). SVG is deliberately absent: it is script-
# bearing markup, not a raster the harnesses can see.
def sniff(data: bytes) -> tuple[str, str, str] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image", "image/png", "png")
    if data.startswith(b"\xff\xd8\xff"):
        return ("image", "image/jpeg", "jpg")
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ("image", "image/gif", "gif")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("image", "image/webp", "webp")
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return ("audio", "audio/mpeg", "mp3")
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ("audio", "audio/wav", "wav")
    if data[:4] == b"OggS":
        return ("audio", "audio/ogg", "ogg")
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return ("video", "video/webm", "webm")
    if len(data) > 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand[:2] == b"qt":
            return ("video", "video/quicktime", "mov")
        return ("video", "video/mp4", "mp4")
    return None


def attach_dir() -> Path:
    # Resolved per call: tests pin DATA_DIR via env/monkeypatch.
    from ... import config
    d = Path(config.DATA_DIR) / "chat-attachments"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _meta_path(aid: str) -> Path:
    return attach_dir() / f"{aid}.json"


def _safe_name(raw: str) -> str:
    name = Path(raw or "").name.strip()[:120]
    return name or "attachment"


def store_upload(owner: str, filename: str, data_b64: str) -> dict[str, Any]:
    """Validate + persist one upload. Raises ValueError with a user
    message on any rejection; returns the public attachment record."""
    if not owner:
        raise ValueError("not signed in")
    # Cheap size gate before decoding: base64 inflates by 4/3.
    if len(data_b64) > (MAX_VIDEO_BYTES * 4 // 3) + 1024:
        raise ValueError(
            f"file too large (max {MAX_VIDEO_BYTES // (1024 * 1024)}MB video, "
            f"{MAX_IMAGE_BYTES // (1024 * 1024)}MB image)")
    try:
        data = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("upload was not valid base64") from None
    if not data:
        raise ValueError("empty file")
    found = sniff(data)
    if found is None:
        raise ValueError(
            "unsupported file type — attach a PNG, JPEG, GIF or WebP "
            "image, an MP4, MOV or WebM video, or an MP3, WAV or OGG voice note")
    kind, mime, ext = found
    cap = MAX_IMAGE_BYTES if kind == "image" else MAX_VIDEO_BYTES
    if len(data) > cap:
        raise ValueError(
            f"{kind} too large ({len(data) // (1024 * 1024)}MB, "
            f"max {cap // (1024 * 1024)}MB)")
    aid = uuid.uuid4().hex
    d = attach_dir()
    path = d / f"{aid}.{ext}"
    path.write_bytes(data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    meta: dict[str, Any] = {
        "id": aid, "owner": owner, "kind": kind, "mime": mime,
        "ext": ext, "name": _safe_name(filename), "size": len(data),
        "created_at": int(time.time()), "frames": [],
        "delivery": "", "note": "",
    }
    if kind == "video":
        meta["frames"] = _extract_frames(path, aid)
        if meta["frames"]:
            meta["note"] = (
                f"video: {len(meta['frames'])} frame(s) extracted and "
                "sent as images (no harness here takes native video)")
        else:
            meta["note"] = ("video stored, but frame extraction failed "
                            "(ffmpeg unavailable or unreadable video); "
                            "the agent receives the file path only")
    elif len(data) > DELIVERY_MAX_BYTES:
        meta["delivery"] = _normalise_image(path, aid)
        if not meta["delivery"]:
            meta["note"] = ("large image could not be downscaled; "
                            "the harness may reject it")
    _meta_path(aid).write_text(json.dumps(meta), encoding="utf-8")
    return public(meta)


def public(meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": meta["id"], "kind": meta["kind"], "mime": meta["mime"],
        "name": meta["name"], "size": meta["size"],
        "frames": len(meta.get("frames") or []),
        "note": meta.get("note", ""),
        "url": f"/api/chat/attachments/{meta['id']}",
    }


def load(aid: str, owner: str) -> dict[str, Any] | None:
    """Owner-checked metadata load. Any id that is not exactly our
    uuid-hex shape (traversal, separators, dots) is simply unknown."""
    if not _ID_RE.match(aid or ""):
        return None
    try:
        meta = json.loads(_meta_path(aid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("owner") != owner:
        return None
    return meta


def file_path(meta: dict[str, Any]) -> Path:
    return attach_dir() / f"{meta['id']}.{meta['ext']}"


def resolve_for_send(ids: list[str], owner: str) -> list[dict[str, Any]]:
    """Turn client-supplied ids into delivery records, owner-checked.
    Raises ValueError on unknown/foreign ids or too many."""
    if len(ids) > MAX_PER_MESSAGE:
        raise ValueError(f"at most {MAX_PER_MESSAGE} attachments per message")
    out = []
    for aid in ids:
        meta = load(str(aid), owner)
        if meta is None:
            raise ValueError("unknown attachment (upload it again)")
        out.append(delivery_record(meta))
    return out


def delivery_record(meta: dict[str, Any]) -> dict[str, Any]:
    """What the runtime hands a harness: image files to inline/reference.
    For video that is the extracted frames; for a big image the
    downscaled copy when one exists."""
    d = attach_dir()
    images: list[dict[str, str]] = []
    if meta["kind"] == "image":
        if meta.get("delivery"):
            images.append({"path": str(d / meta["delivery"]),
                           "mime": "image/jpeg"})
        else:
            images.append({"path": str(file_path(meta)),
                           "mime": meta["mime"]})
    else:
        for frame in meta.get("frames") or []:
            images.append({"path": str(d / frame), "mime": "image/jpeg"})
    return {
        "id": meta["id"], "kind": meta["kind"], "name": meta["name"],
        "mime": meta["mime"], "path": str(file_path(meta)),
        "images": images, "note": meta.get("note", ""),
    }


def marker(rec: dict[str, Any]) -> str:
    """Line persisted in the user message so the bubble can re-render
    the attachment after reload. Stripped before display; never sent
    to a harness as prompt text."""
    return f"[[attachment:{rec['id']}:{rec['kind']}:{rec['name']}]]"


def harness_note(records: list[dict[str, Any]]) -> str:
    """Prompt-side note describing attachments that are not native
    (video frames / path-only). Empty when every image goes native."""
    lines = []
    for r in records:
        if r["kind"] == "video":
            if r["images"]:
                lines.append(
                    f"[Attached video \"{r['name']}\": no native video "
                    f"input here, so {len(r['images'])} frame(s) "
                    "extracted from it are attached as images, in order.]")
            else:
                lines.append(
                    f"[Attached video \"{r['name']}\" saved at {r['path']}; "
                    "frame extraction failed, so no frames are attached.]")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# ffmpeg helpers (best-effort; absence degrades, never crashes a turn)
# ---------------------------------------------------------------------------
def _run(cmd: list[str], timeout: float = 60.0) -> bool:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _duration(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30)
        return max(0.0, float((proc.stdout or "0").strip() or 0))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


def _extract_frames(path: Path, aid: str) -> list[str]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return []
    dur = _duration(path)
    # Evenly spaced stills, avoiding the very first/last frame.
    if dur > 1:
        stamps = [dur * f for f in (0.1, 0.37, 0.63, 0.9)][:MAX_VIDEO_FRAMES]
    else:
        stamps = [0.0]
    frames: list[str] = []
    for i, ts in enumerate(stamps):
        name = f"{aid}.frame{i}.jpg"
        out = attach_dir() / name
        ok = _run([ffmpeg, "-y", "-v", "error", "-ss", f"{ts:.2f}",
                   "-i", str(path), "-frames:v", "1",
                   "-vf", "scale='min(1024,iw)':-2", "-q:v", "4", str(out)])
        if ok and out.exists() and out.stat().st_size > 0:
            frames.append(name)
        else:
            out.unlink(missing_ok=True)
    return frames


def _normalise_image(path: Path, aid: str) -> str:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return ""
    name = f"{aid}.delivery.jpg"
    out = attach_dir() / name
    ok = _run([ffmpeg, "-y", "-v", "error", "-i", str(path),
               "-vf", "scale='min(1568,iw)':-2", "-q:v", "5", str(out)])
    if ok and out.exists() and 0 < out.stat().st_size <= DELIVERY_MAX_BYTES:
        return name
    out.unlink(missing_ok=True)
    return ""


def capabilities() -> dict[str, Any]:
    """Honest capability matrix for the composer UI."""
    return {
        "voice": {
            "browser_speech": True,  # if the browser exposes it
            "server_transcription": False,
            "reason": ("No server transcriber is installed (no whisper, "
                       "no proxy audio endpoint), so dictation needs a "
                       "browser with Web Speech recognition (Chrome/Edge) "
                       "on a secure context (https or localhost)."),
        },
        "image": {
            "claude": "native base64 image block (stream-json input)",
            "codex": "native localImage input (app-server); -i on exec fallback",
            "hermes": "native ACP image block (promptCapabilities.image)",
            "opencode": "native file attachment (-f)",
            "pi": "saved file named in the prompt (Pi opens it with its read tool)",
        },
        "video": {
            "ffmpeg": bool(shutil.which("ffmpeg")),
            "claude": "extracted frames as images",
            "codex": "extracted frames as images",
            "hermes": "extracted frames as images",
            "opencode": "extracted frames as images",
            "pi": "extracted frames named in the prompt",
        },
        "limits": {
            "max_image_bytes": MAX_IMAGE_BYTES,
            "max_video_bytes": MAX_VIDEO_BYTES,
            "max_per_message": MAX_PER_MESSAGE,
        },
    }
