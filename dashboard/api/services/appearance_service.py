"""Appearance state — dashboard-owned, persisted in the dashboard DB.

One row (``appearance_state`` id=1): the single admin's UI appearance
preferences as a JSON object. There is one dashboard user, so this is
a single shared row, not per-session state.

``validate`` is the only way in: unknown fields, unknown enum values, a
malformed accent, or out-of-range numbers raise ``ValueError`` (the
router turns that into 422) rather than being silently swallowed or
clamped, so the UI can never believe a value was stored when it was not.
Reads re-validate field by field and fall back to the default for any
stored value that no longer passes, so a corrupt/legacy row can never
break the GET.
"""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from .. import db

DEFAULTS: dict[str, Any] = {
    "theme": "atlas",
    "accent": None,
    "font": "geist",
    "textSize": 1,
    "cursor": "default",
    "glow": 0.6,
    "density": "comfortable",
    "background": None,
    "surface": None,
    "text": None,
    "border": None,
    "diffAdd": None,
    "diffDel": None,
    "diffAddBg": None,
    "diffDelBg": None,
    "bubble": None,
    "codeBg": None,
    "success": None,
    "warning": None,
    "error": None,
    "info": None,
    "radius": 1,
    "sidebarWidth": 248,
    "motion": "full",
}

# Superset of the web UI's current ids (dashboard/web/src/lib/appearance.ts:
# themes atlas/classic/mono/terminal, cursors default/pointer/crosshair/block)
# so a frontend addition never 422s against an older backend.
THEMES = ("atlas", "classic", "mono", "terminal", "dark", "light",
          "midnight", "ocean", "forest", "sunset", "rose", "violet",
          "high-contrast")
FONTS = ("geist", "geist-mono", "inter", "system", "sans", "serif", "mono")
CURSORS = ("default", "pointer", "crosshair", "block", "text", "grab",
           "ring", "dot", "none")
DENSITIES = ("comfortable", "compact", "spacious", "cozy", "relaxed")

_ENUMS = {
    "theme": THEMES,
    "font": FONTS,
    "cursor": CURSORS,
    "density": DENSITIES,
    "motion": ("full", "reduced", "off"),
}
_RANGES = {
    "textSize": (0.85, 1.2),
    "glow": (0.0, 1.0),
    "radius": (0.0, 2.0),
    "sidebarWidth": (200, 340),
}
_COLOURS = ("accent", "background", "surface", "text", "border",
            "diffAdd", "diffDel", "diffAddBg", "diffDelBg",
            "bubble", "codeBg", "success", "warning", "error", "info")
_ACCENT_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS appearance_state (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    appearance  TEXT NOT NULL DEFAULT '{}',
    updated_at  INTEGER NOT NULL DEFAULT 0
);
"""


def _ensure_table(conn) -> None:
    # db.py is not edited for this additive table; ensuring here keeps
    # the service correct on a DB initialised before it existed.
    conn.executescript(_SCHEMA)


def _clean_field(key: str, value: Any) -> Any:
    """Validate/normalise one field; raise ValueError when invalid."""
    if key in _ENUMS:
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        cleaned = value.strip().lower()
        if cleaned not in _ENUMS[key]:
            raise ValueError(
                f"Unknown {key}: {value!r}. "
                f"Known: {', '.join(_ENUMS[key])}")
        return cleaned
    if key in _COLOURS:
        if value is None:
            return None
        if not isinstance(value, str) or not _ACCENT_RE.match(value.strip()):
            raise ValueError(f"{key} must be null or a #rrggbb hex colour")
        return value.strip().lower()
    if key in _RANGES:
        # bool is an int subclass — True is not a textSize of 1.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be a number")
        number = float(value)
        low, high = _RANGES[key]
        if not math.isfinite(number) or not low <= number <= high:
            raise ValueError(f"{key} must be between {low} and {high}")
        # Keep ints as ints (textSize 1 / glow 0 round-trip as sent).
        return value if isinstance(value, int) else number
    raise ValueError(f"Unknown appearance field: {key}")


def validate(payload: Any, current: dict[str, Any]) -> dict[str, Any]:
    """Merge a (possibly partial) appearance payload over ``current``.

    Raises ValueError on a non-object payload, unknown fields, or any
    invalid value; nothing is persisted by the caller in that case.
    """
    if not isinstance(payload, dict):
        raise ValueError("appearance must be an object")
    unknown = [k for k in payload if k not in DEFAULTS]
    if unknown:
        raise ValueError(
            f"Unknown appearance field(s): {', '.join(sorted(map(str, unknown)))}. "
            f"Known: {', '.join(DEFAULTS)}")
    merged = dict(current)
    for key, value in payload.items():
        merged[key] = _clean_field(key, value)
    return merged


def read_state() -> dict[str, Any]:
    """Persisted appearance; defaults pre-save, per-field fallback after."""
    with db.connect() as conn:
        _ensure_table(conn)
        row = conn.execute(
            "SELECT appearance FROM appearance_state WHERE id = 1").fetchone()
    if row is None:
        return dict(DEFAULTS)
    try:
        stored = json.loads(row["appearance"])
    except (ValueError, TypeError):
        return dict(DEFAULTS)
    if not isinstance(stored, dict):
        return dict(DEFAULTS)
    state = dict(DEFAULTS)
    for key, value in stored.items():
        if key not in DEFAULTS:
            continue
        try:
            state[key] = _clean_field(key, value)
        except ValueError:
            pass  # stored value no longer valid: keep the default
    return state


def write_state(appearance: dict[str, Any]) -> dict[str, Any]:
    """Persist an already-validated appearance; returns the saved state."""
    now = int(time.time())
    with db.write_lock() as conn:
        _ensure_table(conn)
        conn.execute(
            "INSERT INTO appearance_state (id, appearance, updated_at)"
            " VALUES (1, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET"
            " appearance = excluded.appearance,"
            " updated_at = excluded.updated_at",
            (json.dumps(appearance), now))
    return read_state()
