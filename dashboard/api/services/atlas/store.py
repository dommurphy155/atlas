"""Atlas Operator persistence — additive tables, own module.

Following the chat/appearance additive-schema pattern: ``db.py`` is
untouched, tables are created IF NOT EXISTS on first use.

Tables
------
* ``atlas_memory``        explicit/inferred operator memory (scanned:
                          secret-shaped text is refused, never stored)
* ``atlas_session_state`` per-Atlas-session summary + last brain
* ``operator_action``     audit intent/outcome row per tool call
* ``atlas_undo``          one undo stack (snapshot payloads)
* ``atlas_brain_route``   per provider/model telemetry, cooldown, probe
* ``atlas_brain_usage``   per-day token/cost accounting (budget gates)
* ``atlas_paid_consent``  remembered paid consent (provider+cap+expiry)
* ``atlas_setting``       operator settings (policy, caps, vault path…)
* ``atlas_vault_chunk``   read-only Obsidian vault index chunks
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from typing import Any

from ... import db

_SCHEMA = """
CREATE TABLE IF NOT EXISTS atlas_memory (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL DEFAULT 'fact',
    text          TEXT NOT NULL,
    scope         TEXT NOT NULL DEFAULT 'global',
    source        TEXT NOT NULL DEFAULT 'user_explicit',
    confidence    REAL NOT NULL DEFAULT 1.0,
    pinned        INTEGER NOT NULL DEFAULT 0,
    local_only    INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL,
    expires_at    INTEGER NOT NULL DEFAULT 0,
    superseded_by TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS atlas_session_state (
    session_id    TEXT PRIMARY KEY,
    summary       TEXT NOT NULL DEFAULT '',
    last_provider TEXT NOT NULL DEFAULT '',
    last_model    TEXT NOT NULL DEFAULT '',
    updated_at    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS operator_action (
    id             TEXT PRIMARY KEY,
    ts             INTEGER NOT NULL,
    session_id     TEXT NOT NULL DEFAULT '',
    brain_provider TEXT NOT NULL DEFAULT '',
    brain_model    TEXT NOT NULL DEFAULT '',
    tool           TEXT NOT NULL,
    args_redacted  TEXT NOT NULL DEFAULT '',
    tier           INTEGER NOT NULL DEFAULT 0,
    decision       TEXT NOT NULL DEFAULT 'pending',
    approver       TEXT NOT NULL DEFAULT '',
    before_hash    TEXT NOT NULL DEFAULT '',
    after_hash     TEXT NOT NULL DEFAULT '',
    undo_id        TEXT NOT NULL DEFAULT '',
    result         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_operator_action_ts ON operator_action(ts DESC);
CREATE TABLE IF NOT EXISTS atlas_undo (
    id         TEXT PRIMARY KEY,
    ts         INTEGER NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL,
    label      TEXT NOT NULL DEFAULT '',
    payload    TEXT NOT NULL DEFAULT '{}',
    applied_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS atlas_brain_route (
    provider       TEXT NOT NULL,
    model          TEXT NOT NULL,
    successes      INTEGER NOT NULL DEFAULT 0,
    failures       INTEGER NOT NULL DEFAULT 0,
    tool_failures  INTEGER NOT NULL DEFAULT 0,
    empty          INTEGER NOT NULL DEFAULT 0,
    rate_limited   INTEGER NOT NULL DEFAULT 0,
    ewma_latency_ms REAL NOT NULL DEFAULT 0,
    cooldown_until INTEGER NOT NULL DEFAULT 0,
    probe_ok       INTEGER NOT NULL DEFAULT -1,
    probe_at       INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT NOT NULL DEFAULT '',
    updated_at     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, model)
);
CREATE TABLE IF NOT EXISTS atlas_brain_usage (
    day        TEXT NOT NULL,
    provider   TEXT NOT NULL,
    model      TEXT NOT NULL,
    tokens     INTEGER NOT NULL DEFAULT 0,
    cost_usd   REAL NOT NULL DEFAULT 0,
    turns      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, provider, model)
);
CREATE TABLE IF NOT EXISTS atlas_paid_consent (
    id         TEXT PRIMARY KEY,
    provider   TEXT NOT NULL,
    cap_usd    REAL NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS atlas_setting (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS atlas_vault_chunk (
    path       TEXT NOT NULL,
    heading    TEXT NOT NULL DEFAULT '',
    chunk      TEXT NOT NULL,
    mtime      INTEGER NOT NULL DEFAULT 0,
    hash       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (path, heading, hash)
);
CREATE INDEX IF NOT EXISTS idx_atlas_vault_path ON atlas_vault_chunk(path);
"""

_ensured_for: str = ""


def ensure() -> None:
    # Keyed by DB path so a swapped DB (tests, restore) re-creates the
    # additive tables instead of trusting a stale process flag.
    global _ensured_for
    if _ensured_for == str(db.DB_PATH):
        return
    with db.connect() as conn:
        conn.executescript(_SCHEMA)
    _ensured_for = str(db.DB_PATH)


def _uid(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:16]


def _now() -> int:
    return int(time.time())


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
# Defaults are the safe shipped policy: Auto-Free (never silently spend),
# no paid allowlist, small caps when paid is explicitly enabled, probe
# on (one canned tool call, cached), vault off until a path is set.
SETTING_DEFAULTS: dict[str, str] = {
    "atlas_brain_policy": "auto_free",       # auto_free | auto_best
    "atlas_paid_allowlist": "",              # comma-separated providers
    "atlas_paid_per_turn_cap_usd": "0.50",
    "atlas_paid_daily_cap_usd": "2.00",
    "atlas_daily_token_cap": "0",            # 0 = no operator token cap
    "atlas_max_steps": "100",
    # Delegation: bounded in-turn wait before Atlas replies
    # "still running", and how long the background watcher follows up.
    "atlas_delegate_wait_seconds": "75",
    "atlas_delegation_watch_timeout_seconds": "7200",
    "atlas_probe_enabled": "true",
    "atlas_kill_switch": "false",
    "atlas_vault_path": "",
    "atlas_vault_inbox": "Atlas Inbox.md",
    "atlas_stt_model": "whisper-1",
    "atlas_tts_model": "gpt-4o-mini-tts",
    "atlas_tts_voice": "alloy",
    # Voice legs — existing providers only, no new external service:
    # STT auto = local Moonshine -> local faster-whisper -> browser.
    # TTS auto = Edge -> Piper -> browser. NVIDIA/OpenAI/Kokoro are
    # explicit pins only (Kokoro measured too slow on the VPS to sit
    # in the auto chain). Existing "auto" settings migrate with the
    # chain order; explicit provider pins are preserved.
    # Explicit values (moonshine|nvidia|whisper|openai|browser /
    # nvidia|edge|piper|kokoro|openai|browser) pin one leg.
    "atlas_voice_provider": "auto",
    "atlas_stt_provider": "auto",
    # tiny.en = fastest (measured ~1.3-1.7s/5.5s utterance);
    # base.en = better accuracy, roughly 2-3x the decode time;
    # small.en = better again, slower still. Pick per box.
    "atlas_whisper_model": "tiny.en",
    # Moonshine is the auto STT lead. tiny (27MB) missed real iPad
    # speech; base quantized (61MB, ~546ms vs tiny ~356ms on the
    # VPS) is the default. tiny stays selectable for weak boxes.
    "atlas_moonshine_model": "base",
    # Final-pass beam (partials always greedy beam=1 for latency).
    # 1 = greedy/fastest; 2-5 trades latency for accuracy.
    "atlas_whisper_beam_size": "1",
    # VAD silence that ends a speech chunk. faster-whisper's own
    # default (2000ms) keeps long pauses in the decode; 500ms trims
    # them, which is most of the win on short utterances.
    "atlas_whisper_vad_min_silence_ms": "500",
    # Vocabulary bias for names the model otherwise mangles.
    "atlas_stt_hotwords": "Atlas Claude Codex Hermes OpenCode",
    # NVIDIA speech (existing NVIDIA key, brain unchanged):
    # Parakeet ASR + Magpie TTS via NVCF invocation endpoints.
    # Circuit breaker in voice.py skips a down leg in auto.
    "atlas_nvidia_stt_model": "nvidia/parakeet-tdt-0.6b",
    "atlas_nvidia_stt_language": "en-GB",
    "atlas_nvidia_stt_function": "",
    "atlas_nvidia_tts_function": "",
    "atlas_nvidia_tts_model": "nvidia/magpie-tts-multilingual",
    "atlas_nvidia_voice": "Magpie-Multilingual.EN-US.Aria",
    "atlas_nvidia_tts_voice": "",
    "atlas_voice_filler": "true",
    "atlas_edge_voice": "en-GB-RyanNeural",
    "atlas_piper_voice": "",
    "atlas_kokoro_voice": "bm_george",  # Kokoro en-GB male; bf_emma etc.
    # Voice editability: speed applies to every TTS leg; Kokoro
    # voices are style vectors, so a second voice can be blended in
    # by weight (0 = pure primary voice).
    "atlas_voice_speed": "1",
    # Edge-only pitch offset in Hz; presets use small negative values
    # for a calmer, deeper British male delivery.
    "atlas_voice_pitch_hz": "0",
    "atlas_kokoro_blend_voice": "",
    "atlas_kokoro_blend_weight": "0",
}

SETTING_KEYS = frozenset(SETTING_DEFAULTS)

_BOOL_KEYS = {"atlas_probe_enabled", "atlas_kill_switch",
              "atlas_voice_filler"}
_FLOAT_KEYS = {"atlas_paid_per_turn_cap_usd", "atlas_paid_daily_cap_usd",
               "atlas_voice_speed"}
_INT_KEYS = {"atlas_daily_token_cap", "atlas_max_steps",
             "atlas_delegate_wait_seconds",
             "atlas_delegation_watch_timeout_seconds",
             "atlas_kokoro_blend_weight", "atlas_voice_pitch_hz",
             "atlas_whisper_beam_size",
             "atlas_whisper_vad_min_silence_ms"}


def get_settings() -> dict[str, str]:
    ensure()
    out = dict(SETTING_DEFAULTS)
    with db.connect() as conn:
        for row in conn.execute("SELECT key, value FROM atlas_setting"):
            if row["key"] in SETTING_KEYS:
                out[row["key"]] = row["value"]
    return out


def validate_settings(values: dict[str, Any]) -> dict[str, str]:
    """Validate operator settings; raises ValueError with a human reason.

    The model never calls this — settings change only via the authed
    settings route (or the kill-switch *enable* tool). In particular
    there is no tool path that disables the kill switch or widens the
    paid policy.
    """
    unknown = set(values) - SETTING_KEYS
    if unknown:
        raise ValueError(f"unknown atlas setting(s): {', '.join(sorted(unknown))}")
    clean: dict[str, str] = {}
    for key, raw in values.items():
        v = str(raw).strip()
        if key == "atlas_brain_policy":
            v = v.lower().replace("-", "_")
            if v not in ("auto_free", "auto_best"):
                raise ValueError("atlas_brain_policy must be auto_free or auto_best")
        elif key in _BOOL_KEYS:
            if v.lower() not in ("true", "false"):
                raise ValueError(f"{key} must be true or false")
            v = v.lower()
        elif key in _FLOAT_KEYS:
            try:
                f = float(v)
            except ValueError:
                raise ValueError(f"{key} must be a number") from None
            lo_f, hi_f = ((0.5, 2.0) if key == "atlas_voice_speed"
                          else (0.0, 1000.0))
            if not (lo_f <= f <= hi_f):
                raise ValueError(f"{key} must be between {lo_f} and {hi_f}")
            v = f"{f:.4f}".rstrip("0").rstrip(".") or "0"
        elif key in _INT_KEYS:
            try:
                n = int(v)
            except ValueError:
                raise ValueError(f"{key} must be an integer") from None
            hi, lo = {
                "atlas_max_steps": (100, 1),
                "atlas_delegate_wait_seconds": (300, 0),
                "atlas_delegation_watch_timeout_seconds": (86400, 60),
                "atlas_kokoro_blend_weight": (100, 0),
                "atlas_voice_pitch_hz": (50, -50),
                "atlas_whisper_beam_size": (5, 1),
                "atlas_whisper_vad_min_silence_ms": (2000, 100),
            }.get(key, (100_000_000, 0))
            if not (lo <= n <= hi):
                raise ValueError(f"{key} must be between {lo} and {hi}")
            v = str(n)
        elif key == "atlas_paid_allowlist":
            parts = [p.strip().lower() for p in v.split(",") if p.strip()]
            for p in parts:
                if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", p):
                    raise ValueError(f"invalid provider in paid allowlist: {p!r}")
            v = ",".join(dict.fromkeys(parts))
        elif key == "atlas_vault_path":
            if v:
                if "\x00" in v or len(v) > 4096:
                    raise ValueError("atlas_vault_path is invalid")
                # Existence is checked at index time (the folder may be
                # mounted later); here only shape is enforced. Secret
                # paths are refused outright.
                from ..room.safeguards import is_secret_path
                if is_secret_path(v):
                    raise ValueError("atlas_vault_path must not be a secret path")
        elif key == "atlas_vault_inbox":
            # A single note name inside the vault — never a path escape.
            if not v or "/" in v or "\\" in v or ".." in v or len(v) > 200:
                raise ValueError("atlas_vault_inbox must be a plain note filename")
            if not v.lower().endswith(".md"):
                v += ".md"
        elif key in ("atlas_stt_model", "atlas_tts_model", "atlas_tts_voice",
                     "atlas_voice_provider", "atlas_stt_provider",
                     "atlas_whisper_model", "atlas_moonshine_model",
                     "atlas_edge_voice",
                     "atlas_kokoro_voice", "atlas_kokoro_blend_voice",
                     "atlas_nvidia_stt_model", "atlas_nvidia_tts_model",
                     "atlas_nvidia_tts_voice", "atlas_nvidia_voice",
                     "atlas_nvidia_stt_language",
                     "atlas_nvidia_stt_function",
                     "atlas_nvidia_tts_function"):
            if v == "" and key in ("atlas_kokoro_blend_voice",
                                   "atlas_nvidia_stt_model",
                                   "atlas_nvidia_tts_model",
                                   "atlas_nvidia_tts_voice", "atlas_nvidia_voice",
                                   "atlas_nvidia_stt_language",
                                   "atlas_nvidia_stt_function",
                                   "atlas_nvidia_tts_function"):
                pass  # empty = no blend / NVIDIA leg not configured
            elif key in ("atlas_nvidia_stt_model",
                         "atlas_nvidia_tts_model",
                         "atlas_nvidia_tts_voice", "atlas_nvidia_voice",
                         "atlas_nvidia_stt_language",
                         "atlas_nvidia_stt_function",
                         "atlas_nvidia_tts_function"):
                if not re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9._/-]{0,149}", v):
                    raise ValueError(f"{key} is invalid")
            elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", v):
                raise ValueError(f"{key} is invalid")
            if key == "atlas_voice_provider" and v not in (
                    "auto", "nvidia", "edge", "piper", "kokoro",
                    "openai", "browser"):
                raise ValueError(
                    "atlas_voice_provider must be auto, nvidia, edge, "
                    "piper, kokoro, openai or browser")
            if key == "atlas_stt_provider" and v not in (
                    "auto", "moonshine", "nvidia", "whisper", "openai",
                    "browser"):
                raise ValueError(
                    "atlas_stt_provider must be auto, moonshine, "
                    "nvidia, whisper, openai or browser")
            if key == "atlas_moonshine_model" and v not in (
                    "tiny", "base"):
                # Allowlist: the value becomes a model dir / HF path
                # segment in voice.py.
                raise ValueError(
                    "atlas_moonshine_model must be tiny or base")
            if key == "atlas_whisper_model" and v not in (
                    "tiny.en", "base.en", "small.en", "medium.en",
                    "tiny", "base", "small", "medium",
                    "large-v3-turbo"):
                # Allowlist, not free text: the value is handed to
                # faster-whisper as a model id / cache path segment.
                raise ValueError(
                    "atlas_whisper_model must be tiny.en, base.en, "
                    "small.en, medium.en, tiny, base, small, medium "
                    "or large-v3-turbo")
        elif key == "atlas_stt_hotwords":
            if len(v) > 200 or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9 .,_'-]*", v or "x"):
                raise ValueError("atlas_stt_hotwords is invalid")
        elif key == "atlas_piper_voice":
            # Empty = auto-discover ~/.piper_voices/*.onnx. A value is
            # a plain voice name or an absolute .onnx path (authed
            # settings route only; never model-controlled).
            if v and not re.fullmatch(
                    r"([A-Za-z0-9][A-Za-z0-9._-]{0,99}|/[A-Za-z0-9._/-]+\.onnx)",
                    v):
                raise ValueError("atlas_piper_voice is invalid")
        if len(v) > 4096:
            raise ValueError(f"{key} too long")
        clean[key] = v
    return clean


def set_settings(values: dict[str, Any]) -> dict[str, str]:
    clean = validate_settings(values)
    ensure()
    with db.connect() as conn:
        for k, v in clean.items():
            conn.execute(
                "INSERT INTO atlas_setting (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v))
    return get_settings()


def kill_switch_on() -> tuple[bool, bool]:
    """(on, env_forced). Env ``ATLAS_OPERATOR_KILL=1`` forces it on and
    cannot be cleared from the UI — the operator's hard stop."""
    if os.environ.get("ATLAS_OPERATOR_KILL", "").strip() in ("1", "true", "yes"):
        return True, True
    try:
        return get_settings().get("atlas_kill_switch") == "true", False
    except Exception:  # noqa: BLE001 — fail safe: unknown = killed
        return True, False


def set_kill_switch(enabled: bool) -> dict[str, Any]:
    set_settings({"atlas_kill_switch": "true" if enabled else "false"})
    on, forced = kill_switch_on()
    return {"kill_switch": on, "env_forced": forced}


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------
MEMORY_KINDS = ("fact", "preference", "rule", "decision", "project")
MEMORY_SCOPES = ("global", "project", "session")
MEMORY_SOURCES = ("user_explicit", "inferred", "session_summary", "vault")

_SECRET_SCAN = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"nvapi-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|password|passwd|secret|token)\s*[:=]\s*\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-~+/=]{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}\b"),
    re.compile(r"(?i)(^|[\s'\"])(~?/)?(\.ssh/|\.aws/|\.gnupg/|\.env\b|id_rsa|credentials)"),
)


def scan_memory_text(text: str) -> str | None:
    """Reason string when ``text`` looks secret-shaped, else None.

    Memory is fed back into model context (possibly a cloud brain), so
    a key pasted into "remember this" must be refused, not redacted
    and stored.
    """
    for pat in _SECRET_SCAN:
        if pat.search(text or ""):
            return "text looks like it contains a secret or credential path"
    return None


def memory_add(text: str, *, kind: str = "fact", scope: str = "global",
               source: str = "user_explicit", confidence: float = 1.0,
               pinned: bool = False, local_only: bool = False,
               expires_at: int = 0) -> dict[str, Any]:
    text = " ".join((text or "").split())[:2000]
    if not text:
        raise ValueError("memory text is empty")
    reason = scan_memory_text(text)
    if reason:
        raise ValueError(f"refusing to store memory: {reason}")
    kind = kind if kind in MEMORY_KINDS else "fact"
    scope = scope if scope in MEMORY_SCOPES else "global"
    source = source if source in MEMORY_SOURCES else "inferred"
    ensure()
    # Exact-duplicate guard: remembering the same thing twice updates
    # the existing row's timestamp instead of stacking copies.
    with db.write_lock() as conn:
        row = conn.execute(
            "SELECT * FROM atlas_memory WHERE text = ? AND superseded_by = ''",
            (text,)).fetchone()
        if row is not None:
            conn.execute("UPDATE atlas_memory SET updated_at = ? WHERE id = ?",
                         (_now(), row["id"]))
            return _memory_dict(row)
        mid = _uid("mem_")
        ts = _now()
        conn.execute(
            "INSERT INTO atlas_memory (id, kind, text, scope, source, "
            "confidence, pinned, local_only, created_at, updated_at, "
            "expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (mid, kind, text, scope, source,
             max(0.0, min(float(confidence), 1.0)),
             1 if pinned else 0, 1 if local_only else 0, ts, ts,
             int(expires_at or 0)))
    return memory_get(mid)  # type: ignore[return-value]


def _memory_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["pinned"] = bool(d.get("pinned"))
    d["local_only"] = bool(d.get("local_only"))
    return d


def memory_get(mid: str) -> dict[str, Any] | None:
    ensure()
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM atlas_memory WHERE id = ?",
                           (mid,)).fetchone()
    return _memory_dict(row) if row else None


def memory_list(limit: int = 100, include_superseded: bool = False) -> list[dict[str, Any]]:
    ensure()
    limit = max(1, min(int(limit or 100), 500))
    sql = "SELECT * FROM atlas_memory"
    if not include_superseded:
        sql += " WHERE superseded_by = ''"
    sql += " ORDER BY pinned DESC, updated_at DESC LIMIT ?"
    with db.connect() as conn:
        return [_memory_dict(r) for r in conn.execute(sql, (limit,))]


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]{3,}", (text or "").lower())}


def memory_search(query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Deterministic retrieval: token overlap + pinned/recency boost.

    No embeddings, no FTS dependency: the memory store is small by
    design (curated facts, not transcripts), so a bounded scan with
    transparent scoring beats an opaque index.
    """
    ensure()
    limit = max(1, min(int(limit or 10), 50))
    q = _tokens(query)
    now = _now()
    with db.connect() as conn:
        rows = [_memory_dict(r) for r in conn.execute(
            "SELECT * FROM atlas_memory WHERE superseded_by = '' "
            "AND (expires_at = 0 OR expires_at > ?) "
            "ORDER BY updated_at DESC LIMIT 1000", (now,))]
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        overlap = len(q & _tokens(row["text"])) if q else 0
        if q and overlap == 0 and not row["pinned"]:
            continue
        age_days = max(0.0, (now - int(row["updated_at"])) / 86400.0)
        score = overlap * 10.0 + (5.0 if row["pinned"] else 0.0) \
            + max(0.0, 2.0 - age_days / 30.0) + float(row["confidence"])
        scored.append((score, row))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _score, row in scored[:limit]]


def memory_retrieve(query: str, *, char_budget: int = 2400,
                    local_brain: bool = False) -> list[dict[str, Any]]:
    """Pinned + rules always in (kept small), then search hits, budgeted.

    ``local_only`` memories are only retrieved for a local brain —
    they must never ride into a cloud model's context.
    """
    ensure()
    now = _now()
    with db.connect() as conn:
        pinned = [_memory_dict(r) for r in conn.execute(
            "SELECT * FROM atlas_memory WHERE superseded_by = '' "
            "AND (pinned = 1 OR kind = 'rule') "
            "AND (expires_at = 0 OR expires_at > ?) "
            "ORDER BY pinned DESC, updated_at DESC LIMIT 50", (now,))]
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    used = 0
    for row in pinned + memory_search(query, limit=20):
        if row["id"] in seen:
            continue
        if row["local_only"] and not local_brain:
            continue
        cost = len(row["text"]) + 40
        if used + cost > char_budget and out:
            continue
        seen.add(row["id"])
        out.append(row)
        used += cost
    return out


def memory_update(mid: str, *, text: str | None = None,
                  kind: str | None = None, pinned: bool | None = None,
                  local_only: bool | None = None) -> dict[str, Any] | None:
    """Edit a memory. A text edit supersedes: the old row stays for
    provenance, the new row replaces it (never append-and-hope)."""
    ensure()
    current = memory_get(mid)
    if current is None or current.get("superseded_by"):
        return None
    if text is not None and " ".join(text.split()) != current["text"]:
        new = memory_add(
            text, kind=kind or current["kind"], scope=current["scope"],
            source=current["source"], confidence=current["confidence"],
            pinned=current["pinned"] if pinned is None else pinned,
            local_only=current["local_only"] if local_only is None else local_only)
        with db.connect() as conn:
            conn.execute(
                "UPDATE atlas_memory SET superseded_by = ?, updated_at = ? "
                "WHERE id = ?", (new["id"], _now(), mid))
        return new
    fields: dict[str, Any] = {}
    if kind is not None and kind in MEMORY_KINDS:
        fields["kind"] = kind
    if pinned is not None:
        fields["pinned"] = 1 if pinned else 0
    if local_only is not None:
        fields["local_only"] = 1 if local_only else 0
    if fields:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with db.connect() as conn:
            conn.execute(f"UPDATE atlas_memory SET {cols} WHERE id = ?",
                         (*fields.values(), mid))
    return memory_get(mid)


def memory_forget(mid: str) -> dict[str, Any] | None:
    """Hard-delete one memory; returns the deleted row (for undo)."""
    ensure()
    current = memory_get(mid)
    if current is None:
        return None
    with db.connect() as conn:
        conn.execute("DELETE FROM atlas_memory WHERE id = ?", (mid,))
    return current


def memory_restore(row: dict[str, Any]) -> dict[str, Any]:
    """Re-insert a forgotten memory verbatim (undo path)."""
    ensure()
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO atlas_memory (id, kind, text, scope, "
            "source, confidence, pinned, local_only, created_at, "
            "updated_at, expires_at, superseded_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["id"], row.get("kind", "fact"), row["text"],
             row.get("scope", "global"), row.get("source", "user_explicit"),
             float(row.get("confidence", 1.0)),
             1 if row.get("pinned") else 0,
             1 if row.get("local_only") else 0,
             int(row.get("created_at") or _now()), _now(),
             int(row.get("expires_at") or 0), ""))
    return memory_get(row["id"])  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------
def session_state_get(session_id: str) -> dict[str, Any]:
    ensure()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM atlas_session_state WHERE session_id = ?",
            (session_id,)).fetchone()
    return dict(row) if row else {"session_id": session_id, "summary": "",
                                  "last_provider": "", "last_model": "",
                                  "updated_at": 0}


def session_state_set(session_id: str, *, summary: str | None = None,
                      provider: str = "", model: str = "") -> None:
    ensure()
    cur = session_state_get(session_id)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO atlas_session_state (session_id, summary, "
            "last_provider, last_model, updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(session_id) DO UPDATE SET summary = excluded.summary, "
            "last_provider = excluded.last_provider, "
            "last_model = excluded.last_model, "
            "updated_at = excluded.updated_at",
            (session_id,
             cur["summary"] if summary is None else summary[:4000],
             provider or cur["last_provider"], model or cur["last_model"],
             _now()))


# ---------------------------------------------------------------------------
# Operator audit
# ---------------------------------------------------------------------------
def redact_args(args: dict[str, Any]) -> str:
    """JSON args with secret-shaped values masked, bounded for storage."""
    try:
        from ..log_service import redact
    except Exception:  # noqa: BLE001
        redact = lambda s: s  # noqa: E731
    cleaned: dict[str, Any] = {}
    for key, value in (args or {}).items():
        if re.search(r"(?i)key|token|secret|password|auth", str(key)):
            cleaned[key] = "«redacted»"
        elif isinstance(value, str):
            cleaned[key] = redact(value)[:2000]
        else:
            cleaned[key] = value
    return json.dumps(cleaned, default=str)[:8000]


def audit_begin(*, session_id: str, tool: str, tier: int,
                args: dict[str, Any], brain_provider: str = "",
                brain_model: str = "", before_hash: str = "") -> str:
    """Intent row BEFORE execution: a crash leaves a visible
    'pending/unknown' row instead of a silent gap."""
    ensure()
    aid = _uid("op_")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO operator_action (id, ts, session_id, "
            "brain_provider, brain_model, tool, args_redacted, tier, "
            "decision, before_hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (aid, _now(), session_id, brain_provider, brain_model, tool,
             redact_args(args), int(tier), "pending", before_hash))
    return aid


def audit_finish(aid: str, *, decision: str, approver: str = "",
                 result: str = "", after_hash: str = "",
                 undo_id: str = "") -> None:
    ensure()
    with db.connect() as conn:
        conn.execute(
            "UPDATE operator_action SET decision = ?, approver = ?, "
            "result = ?, after_hash = ?, undo_id = ? WHERE id = ?",
            (decision, approver, (result or "")[:4000], after_hash,
             undo_id, aid))


def audit_list(limit: int = 50) -> list[dict[str, Any]]:
    ensure()
    limit = max(1, min(int(limit or 50), 500))
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM operator_action ORDER BY ts DESC, rowid DESC "
            "LIMIT ?", (limit,))]


# ---------------------------------------------------------------------------
# Undo stack
# ---------------------------------------------------------------------------
def undo_push(*, kind: str, label: str, payload: dict[str, Any],
              session_id: str = "") -> str:
    ensure()
    uid = _uid("undo_")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO atlas_undo (id, ts, session_id, kind, label, "
            "payload) VALUES (?,?,?,?,?,?)",
            (uid, _now(), session_id, kind, label[:300],
             json.dumps(payload, default=str)[:200_000]))
        # Bounded stack: keep the newest 100 unapplied entries.
        conn.execute(
            "DELETE FROM atlas_undo WHERE applied_at = 0 AND id NOT IN "
            "(SELECT id FROM atlas_undo WHERE applied_at = 0 "
            " ORDER BY ts DESC, rowid DESC LIMIT 100)")
    return uid


def undo_list(limit: int = 20) -> list[dict[str, Any]]:
    ensure()
    limit = max(1, min(int(limit or 20), 100))
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, ts, session_id, kind, label, applied_at "
            "FROM atlas_undo ORDER BY ts DESC, rowid DESC LIMIT ?",
            (limit,))]
    return rows


def undo_peek(undo_id: str = "") -> dict[str, Any] | None:
    """Newest unapplied entry (or a specific one), payload parsed."""
    ensure()
    with db.connect() as conn:
        if undo_id:
            row = conn.execute(
                "SELECT * FROM atlas_undo WHERE id = ? AND applied_at = 0",
                (undo_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM atlas_undo WHERE applied_at = 0 "
                "ORDER BY ts DESC, rowid DESC LIMIT 1").fetchone()
    if row is None:
        return None
    out = dict(row)
    try:
        out["payload"] = json.loads(out["payload"] or "{}")
    except ValueError:
        out["payload"] = {}
    return out


def undo_mark_applied(undo_id: str) -> None:
    ensure()
    with db.connect() as conn:
        conn.execute("UPDATE atlas_undo SET applied_at = ? WHERE id = ?",
                     (_now(), undo_id))


# ---------------------------------------------------------------------------
# Brain route telemetry / cooldown / probe / usage / consent
# ---------------------------------------------------------------------------
def route_state(provider: str, model: str) -> dict[str, Any]:
    ensure()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM atlas_brain_route WHERE provider = ? AND model = ?",
            (provider, model)).fetchone()
    if row:
        return dict(row)
    return {"provider": provider, "model": model, "successes": 0,
            "failures": 0, "tool_failures": 0, "empty": 0,
            "rate_limited": 0, "ewma_latency_ms": 0.0, "cooldown_until": 0,
            "probe_ok": -1, "probe_at": 0, "last_error": "", "updated_at": 0}


def route_record(provider: str, model: str, *, outcome: str,
                 latency_ms: float = 0.0, error: str = "",
                 cooldown_s: float = 0.0) -> None:
    """outcome: success | failure | tool_failure | empty | rate_limited"""
    ensure()
    cur = route_state(provider, model)
    ewma = float(cur["ewma_latency_ms"] or 0)
    if latency_ms > 0:
        ewma = latency_ms if ewma <= 0 else 0.7 * ewma + 0.3 * latency_ms
    cols = {
        "successes": int(cur["successes"]) + (outcome == "success"),
        "failures": int(cur["failures"]) + (outcome == "failure"),
        "tool_failures": int(cur["tool_failures"]) + (outcome == "tool_failure"),
        "empty": int(cur["empty"]) + (outcome == "empty"),
        "rate_limited": int(cur["rate_limited"]) + (outcome == "rate_limited"),
    }
    cooldown_until = int(cur["cooldown_until"] or 0)
    if cooldown_s > 0:
        cooldown_until = max(cooldown_until, _now() + int(cooldown_s))
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO atlas_brain_route (provider, model, successes, "
            "failures, tool_failures, empty, rate_limited, ewma_latency_ms, "
            "cooldown_until, probe_ok, probe_at, last_error, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(provider, model) DO UPDATE SET "
            "successes = excluded.successes, failures = excluded.failures, "
            "tool_failures = excluded.tool_failures, empty = excluded.empty, "
            "rate_limited = excluded.rate_limited, "
            "ewma_latency_ms = excluded.ewma_latency_ms, "
            "cooldown_until = excluded.cooldown_until, "
            "last_error = excluded.last_error, "
            "updated_at = excluded.updated_at",
            (provider, model, cols["successes"], cols["failures"],
             cols["tool_failures"], cols["empty"], cols["rate_limited"],
             ewma, cooldown_until, int(cur["probe_ok"]), int(cur["probe_at"]),
             (error or "")[:500], _now()))


def route_probe_record(provider: str, model: str, ok: bool) -> None:
    ensure()
    cur = route_state(provider, model)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO atlas_brain_route (provider, model, probe_ok, "
            "probe_at, updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(provider, model) DO UPDATE SET "
            "probe_ok = excluded.probe_ok, probe_at = excluded.probe_at, "
            "updated_at = excluded.updated_at",
            (provider, model, 1 if ok else 0, _now(), _now()))
    _ = cur


def usage_record(provider: str, model: str, tokens: int,
                 cost_usd: float | None) -> None:
    ensure()
    day = time.strftime("%Y-%m-%d", time.localtime())
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO atlas_brain_usage (day, provider, model, tokens, "
            "cost_usd, turns) VALUES (?,?,?,?,?,1) "
            "ON CONFLICT(day, provider, model) DO UPDATE SET "
            "tokens = tokens + excluded.tokens, "
            "cost_usd = cost_usd + excluded.cost_usd, turns = turns + 1",
            (day, provider, model, int(tokens or 0), float(cost_usd or 0.0)))


def usage_today() -> dict[str, Any]:
    ensure()
    day = time.strftime("%Y-%m-%d", time.localtime())
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(tokens),0) AS tokens, "
            "COALESCE(SUM(cost_usd),0) AS cost_usd, "
            "COALESCE(SUM(turns),0) AS turns FROM atlas_brain_usage "
            "WHERE day = ?", (day,)).fetchone()
    return {"day": day, "tokens": int(row["tokens"]),
            "cost_usd": float(row["cost_usd"]), "turns": int(row["turns"])}


def consent_add(provider: str, cap_usd: float, ttl_s: int = 86400) -> dict[str, Any]:
    ensure()
    cid = _uid("consent_")
    ts = _now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO atlas_paid_consent (id, provider, cap_usd, "
            "created_at, expires_at) VALUES (?,?,?,?,?)",
            (cid, provider, float(cap_usd), ts, ts + int(ttl_s)))
    return {"id": cid, "provider": provider, "cap_usd": float(cap_usd),
            "created_at": ts, "expires_at": ts + int(ttl_s)}


def consent_list() -> list[dict[str, Any]]:
    ensure()
    with db.connect() as conn:
        conn.execute("DELETE FROM atlas_paid_consent WHERE expires_at <= ?",
                     (_now(),))
        return [dict(r) for r in conn.execute(
            "SELECT * FROM atlas_paid_consent ORDER BY created_at DESC")]


def consent_for(provider: str) -> dict[str, Any] | None:
    for row in consent_list():
        if row["provider"] == provider:
            return row
    return None


def consent_revoke(cid: str) -> bool:
    ensure()
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM atlas_paid_consent WHERE id = ?",
                           (cid,))
        return cur.rowcount > 0
