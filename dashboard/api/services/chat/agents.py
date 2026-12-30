"""Canonical chat-agent registry (single source of truth).

Historically every chat router carried its own copy of ``RUNNABLE_AGENTS``
and they drifted. This module is the one list:

* ``HARNESS_AGENTS`` — external CLIs with a provider adapter + on-disk
  history discovery (Claude Code, Codex, Hermes, OpenCode, Pi).
* ``RUNNABLE_AGENTS`` — everything a chat session may run as, including
  ``atlas``: the in-process Atlas Operator. Atlas is deliberately NOT a
  harness (no fake CLI adapter, no history discovery, no setup entry);
  its transport is the async agent loop in ``services/atlas/loop.py``
  plugged into the normal session runtime.
"""
from __future__ import annotations

import re

HARNESS_AGENTS = ("claude", "codex", "hermes", "opencode", "pi")

# Atlas first: it is the operator pill, the other agents are its tools.
RUNNABLE_AGENTS = ("atlas",) + HARNESS_AGENTS

OPERATOR_AGENT = "atlas"


def is_runnable(agent: str) -> bool:
    return (agent or "").strip().lower() in RUNNABLE_AGENTS


def is_harness(agent: str) -> bool:
    return (agent or "").strip().lower() in HARNESS_AGENTS


# Atlas session model lane: "" = smart/auto brain routing, or a pinned
# "provider/model-id" (the model id itself may contain further slashes,
# e.g. "openrouter/meta/muse-ember-1.1:free"). The value lands in a
# proxy request body, never argv, but keep a conservative charset so a
# stored pin can never smuggle whitespace/control characters downstream.
_PIN_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_PIN_MODEL_RE = re.compile(r"^[~A-Za-z0-9][A-Za-z0-9._:/@+~\[\]-]{0,199}$")


def parse_atlas_pin(model: str) -> tuple[str, str] | None:
    """Split a pinned Atlas brain ``provider/model-id``.

    Returns ``(provider, model_id)`` or ``None`` when the value is not a
    well-formed pin (including "" — auto is not a pin).
    """
    raw = (model or "").strip()
    if not raw or "/" not in raw:
        return None
    provider, _, model_id = raw.partition("/")
    provider = provider.strip().lower()
    model_id = model_id.strip()
    if not _PIN_PROVIDER_RE.match(provider):
        return None
    if not _PIN_MODEL_RE.match(model_id):
        return None
    return provider, model_id


def valid_atlas_model(model: str) -> bool:
    """True for the Atlas model lane: "" (auto) or a well-formed pin."""
    raw = (model or "").strip()
    return raw == "" or parse_atlas_pin(raw) is not None
