"""Model catalogue service — the dashboard's view of `atlas switch`.

Reuses atlas/bin/models.py verbatim (same public catalogue fetchers, same
6-hour cache, same ranking) and atlas/bin/switch.py's save path. No second
model list, no duplicated parsing: the dashboard and the CLI read the same
cache file and write the same runtime_provider.json.

The one thing this adds is a non-interactive switch: pick provider + model in
the browser and the service writes the file and restarts the proxy through the
runtime layer, exactly as `atlas switch` does.
"""
from __future__ import annotations

import asyncio
import sys
from typing import Any

from ..config import ATLAS_ROOT


def _models_mod():
    """Import atlas/bin/models.py — the CLI's own catalogue layer."""
    atlas_dir = str(ATLAS_ROOT / "atlas")
    if atlas_dir not in sys.path:
        sys.path.insert(0, atlas_dir)
    from bin import models as m  # noqa: WPS433
    return m


def providers() -> list[dict[str, str]]:
    m = _models_mod()
    return [{"key": p.key, "label": p.label, "description": p.description,
             "category": p.category, "tier": p.tier,
             "behavior_profile": p.behavior_profile,
             "requires_key": p.requires_key}
            for p in m.PROVIDER_MENU]


def _serialise(model) -> dict[str, Any]:
    return {
        "id": model.id,
        "name": model.name,
        "provider": model.provider,
        "context_length": model.context_length,
        "context": _ctx(model.context_length),
        "tasks": [t for t in model.tasks if t != "conversational"] or ["chat"],
        "prompt_price": model.prompt_price,
        "completion_price": model.completion_price,
        "is_free": model.is_free,
        "score_hint": round(model.score_hint, 3),
        "modalities": list(getattr(model, "modalities", []) or []),
    }


def _ctx(n: int) -> str:
    if n <= 0:
        return "—"
    if n >= 1_000_000:
        return f"{n // 1_000_000}M"
    if n >= 1000:
        return f"{n // 1000}k"
    return str(n)


def catalogue(provider: str, refresh: bool = False,
              free_only: bool = True) -> dict[str, Any]:
    """Models for a provider, from the CLI's cache (or refetched on request).

    Never raises: a catalogue outage must not take the page down, so the error
    travels back as data and the UI shows it.
    """
    m = _models_mod()
    slug = provider.lower()
    if slug not in {p.key for p in m.PROVIDER_MENU}:
        return {"ok": False, "error": f"Unknown provider: {provider}",
                "models": [], "provider": slug}

    ttl = 0 if refresh else m.CACHE_TTL_SECONDS
    try:
        if slug == "openrouter":
            models = asyncio.run(m.openrouter_models(ATLAS_ROOT, ttl=ttl,
                                                     free_only=free_only))
        elif slug == "nvidia":
            models = asyncio.run(m.nvidia_models(ATLAS_ROOT, ttl=ttl))
        elif slug == "kilo":
            models = asyncio.run(m.kilo_models(ATLAS_ROOT, ttl=ttl,
                                               free_only=free_only))
        elif slug == "inferaft":
            models = asyncio.run(m.inferaft_models(ATLAS_ROOT, ttl=ttl,
                                                   free_only=free_only))
        elif slug in m.PAID_PROVIDER_KEYS:
            # Paid catalogues are never free-filtered.
            models = asyncio.run(m.paid_models(ATLAS_ROOT, slug, ttl=ttl))
        elif slug == "dahl":
            models = asyncio.run(m.dahl_models(ATLAS_ROOT, ttl=ttl,
                                               free_only=free_only))
        elif slug == "local":
            try:
                models = asyncio.run(m.local_models(ATLAS_ROOT))
            except Exception as exc:  # noqa: BLE001
                s = m.local_settings(ATLAS_ROOT)
                return {"ok": False,
                        "error": (f"Local endpoint unreachable at "
                                  f"{s['base_url']} — is your local model "
                                  f"server running? ({exc})"),
                        "models": [], "provider": slug}
        else:
            models = []
    except Exception as exc:  # noqa: BLE001 — surface, never crash
        return {"ok": False, "error": f"Fetch failed: {exc}",
                "models": [], "provider": slug}

    # Same ordering the CLI shows: ranked for coding/reasoning/agentic work.
    try:
        models = m.rank(models)
    except Exception:  # noqa: BLE001
        pass

    if slug == "local":
        # Phantom router `default` preset (llama.cpp --models-preset,
        # plan §4.5): no model path behind it, never offer in selector.
        models = [x for x in models if x.id != "default"]
    items = [_serialise(x) for x in models]
    menu = next((p for p in m.PROVIDER_MENU if p.key == slug), None)
    return {
        "ok": True,
        "provider": slug,
        "tier": getattr(menu, "tier", "") if menu else "",
        "category": getattr(menu, "category", "") if menu else "",
        "count": len(items),
        "models": items,
        "free_only": free_only,
        "source": "cache" if ttl else "live",
    }


def test_local(base_url: str, api_key: str | None = None) -> dict[str, Any]:
    """Probe a local endpoint (GET /v1/models) without saving anything."""
    m = _models_mod()
    # Never send the stored key to a caller-supplied URL: omitting
    # api_key must mean "no key", not "use the saved one" (that would
    # let a session holder exfiltrate a key the UI never displays).
    key = api_key or ""
    try:
        models = asyncio.run(m.local_models(ATLAS_ROOT, base_url, key))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False,
                "error": f"Local endpoint unreachable at {base_url} ({exc})",
                "models": []}
    return {"ok": True, "models": [_serialise(x) for x in models],
            "count": len(models)}


def switch(provider: str, model: str) -> dict[str, Any]:
    """Write runtime_provider.json and restart, as `atlas switch` does.

    The write goes through config_service (the same file, same shape the CLI
    writes) and the restart goes through the runtime layer, so a tmux install
    restarts correctly instead of being systemctl'd.
    """
    from . import config_service, runtime_service
    if provider not in {p["key"] for p in providers()}:
        return {"ok": False, "error": f"Unknown provider: {provider}"}
    payload = config_service.write_runtime_provider(provider, model)
    restart = runtime_service.action("restart")
    return {
        "ok": bool(restart.get("ok")),
        "provider": provider,
        "model": model,
        "written": payload,
        "restart": restart.get("message", ""),
        "note": ("PAID TIER: usage billed to your provider account; "
                 "runtime_provider.json written; proxy restarted"
                 if provider in _models_mod().PAID_PROVIDER_KEYS else
                 "runtime_provider.json written; proxy restarted"),
    }


# Conservative known-capability patterns for models absent from the
# catalogue cache. Vision names are explicit; everything else unknown
# is allowed through (catalogue is the authority when it knows).
_VISION_HINTS = ("-vl", "vision", "omni", "gpt-4o", "claude", "gemini",
                 "llava", "pixtral", "qwen2-vl", "qwen2.5-vl", "internvl")
_AUDIO_HINTS = ("omni", "audio", "whisper", "gpt-4o-audio")


def model_modalities(provider: str, model_id: str) -> list[str] | None:
    """Input modalities for a model from the catalogue cache, or None
    when unknown. Never raises, never fetches live on the send path
    beyond the shared 6h cache."""
    try:
        cat = catalogue(provider, free_only=False)
        for item in cat.get("models", []):
            if item.get("id") == model_id:
                mods = item.get("modalities") or []
                return [str(x).lower() for x in mods] or None
    except Exception:  # noqa: BLE001
        pass
    return None


def capability_block(provider: str, model_id: str,
                     kinds: list[str]) -> str | None:
    """Return a user-facing block message when an attachment kind is
    not supported by the current model, else None. Image/video need
    image input (video travels as frames); voice/audio needs audio
    input. Unknown modality = allowed (no false blocks)."""
    if not kinds:
        return None
    mods = model_modalities(provider, model_id)
    low = model_id.lower()
    for kind in kinds:
        if kind in ("image", "video"):
            if mods is not None:
                ok = "image" in mods
            else:
                ok = any(h in low for h in _VISION_HINTS)
                # Unknown + no vision hint: only block when the
                # catalogue simply has no entry AND name gives no
                # vision signal? No — false blocks are worse; allow.
                ok = True
            if not ok:
                noun = "images" if kind == "image" else "videos"
                return (f"Your model ({model_id}) does not allow {noun}. "
                        f"Switch to a vision model or remove the attachment.")
        elif kind in ("audio", "voice"):
            if mods is not None:
                ok = "audio" in mods
            else:
                ok = any(h in low for h in _AUDIO_HINTS)
            if not ok:
                return (f"Your model ({model_id}) does not allow voice notes. "
                        f"Switch to an audio model or remove the attachment.")
    return None
