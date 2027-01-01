"""Model catalogue service — the dashboard's view of `atlas switch`.

Reuses atlas/bin/models.py verbatim (same public catalogue fetchers, same
6-hour cache, same ranking) and atlas/bin/switch.py's save path. No second
model list, no duplicated parsing: the dashboard and the CLI read the same
cache file and write the same runtime_provider.json.

The one thing this adds is a non-interactive switch: pick provider + model in
the browser and the service writes the file; the proxy hot-applies it live
(no restart, in-flight streams survive), with a runtime-layer restart only
as fallback, exactly as `atlas switch` does.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import sys
import threading
import time
from typing import Any
from collections.abc import Iterable
from urllib.parse import urlparse

from ..config import ATLAS_ROOT


def _models_mod():
    """Import atlas/bin/models.py — the CLI's own catalogue layer."""
    atlas_dir = str(ATLAS_ROOT / "atlas")
    if atlas_dir not in sys.path:
        sys.path.insert(0, atlas_dir)
    from bin import models as m  # noqa: WPS433
    return m


def providers() -> list[dict[str, Any]]:
    m = _models_mod()
    # has_key lets model pickers label no-key providers honestly
    # instead of offering models that cannot run. Counts only —
    # key values never leave key_service.
    try:
        from . import key_service
    except Exception:  # noqa: BLE001 — picker degrades, page stays up
        key_service = None  # type: ignore[assignment]
    out = []
    for p in m.PROVIDER_MENU:
        has_key = not p.requires_key
        if p.requires_key and key_service is not None:
            try:
                has_key = key_service.configured_counts(p.key)["enabled"] > 0
            except Exception:  # noqa: BLE001
                has_key = False
        out.append({"key": p.key, "label": p.label,
                    "description": p.description,
                    "category": p.category, "tier": p.tier,
                    "behavior_profile": p.behavior_profile,
                    "requires_key": p.requires_key,
                    "has_key": has_key})
    return out


def _serialise(model) -> dict[str, Any]:
    # Pricing presence is load-bearing for the Atlas brain router:
    # Model.prompt_price defaults a MISSING price to 0.0, so is_free
    # alone cannot distinguish "verified $0" from "price unknown"
    # (NVIDIA's catalogue publishes no pricing at all). Unknown pricing
    # must never be treated as free, so surface whether both prices
    # were actually published, plus the tool-calling evidence and the
    # paid flag the catalogue parsers recorded.
    pricing = getattr(model, "pricing", None)
    pricing_known = (
        isinstance(pricing, dict)
        and pricing.get("prompt") not in (None, "")
        and pricing.get("completion") not in (None, ""))
    raw = getattr(model, "raw", None)
    raw = raw if isinstance(raw, dict) else {}
    supported = raw.get("supported_parameters")
    supported = ([str(p).lower() for p in supported]
                 if isinstance(supported, (list, tuple)) else [])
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
        "pricing_known": pricing_known,
        "paid": bool(raw.get("paid")),
        "supported_parameters": supported,
        # True = catalogue advertises tools; False = advertises a
        # parameter surface without tools; None = no evidence either way.
        "tool_calling": (True if "tools" in supported
                         else False if supported else None),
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


# Memoised catalogue() results, keyed by the on-disk cache files'
# identity (mtime_ns + size of data and meta) and expiring with the
# cache TTL. Without this every operator turn, picker open and
# attachment check re-parsed the multi-MB catalogue JSON and
# re-serialised every model (tens of ms each). A rewrite of either
# cache file (refresh, CLI switch, another process) changes the stamp
# and forces a recompute; refresh=True always recomputes. Providers
# with no cache file (local, inferaft, groq) are never memoised. Returned
# dicts are copies with a fresh models list; the per-model dicts are
# shared with the memo and must be treated as read-only.
_CATALOGUE_MEMO: dict[tuple, tuple[tuple, float, dict[str, Any]]] = {}
_CATALOGUE_MEMO_LOCK = threading.Lock()


def _reset_catalogue_memo() -> None:
    with _CATALOGUE_MEMO_LOCK:
        _CATALOGUE_MEMO.clear()


def _catalogue_stamp(m, slug: str) -> tuple[tuple, float] | None:
    """(stamp, expires_at) for a provider's cache files, or None."""
    cache_path = getattr(m, "_cache_path", None)
    meta_path_fn = getattr(m, "_cache_meta_path", None)
    if cache_path is None or meta_path_fn is None:
        return None
    try:
        path, meta_path = cache_path(ATLAS_ROOT, slug), meta_path_fn(ATLAS_ROOT, slug)
        a, b = path.stat(), meta_path.stat()
        meta = json.loads(meta_path.read_text())
        expires = float(meta.get("fetched_at", 0)) + m.CACHE_TTL_SECONDS
    except Exception:  # noqa: BLE001 — no usable cache files, no memo
        return None
    return (a.st_mtime_ns, a.st_size, b.st_mtime_ns, b.st_size), expires


def _catalogue_copy(result: dict[str, Any]) -> dict[str, Any]:
    return {**result, "models": list(result.get("models") or [])}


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

    memo_key = (str(ATLAS_ROOT), slug, free_only)
    if not refresh:
        stamped = _catalogue_stamp(m, slug)
        if stamped is not None:
            stamp, expires = stamped
            with _CATALOGUE_MEMO_LOCK:
                hit = _CATALOGUE_MEMO.get(memo_key)
            if hit is not None and hit[0] == stamp and time.time() < expires:
                # Served from cache, whatever the storing call fetched.
                return {**_catalogue_copy(hit[2]), "source": "cache"}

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
        elif slug == "groq":
            models = asyncio.run(m.groq_models(ATLAS_ROOT, ttl=ttl,
                                               free_only=free_only))
        elif slug == "inferaft":
            # Credits/plan required (paid): never free-filtered, and
            # never labelled free. Auto-Free stops at the paid
            # boundary in the brain router.
            models = asyncio.run(m.inferaft_models(ATLAS_ROOT, ttl=ttl,
                                                   free_only=False))
        elif slug == "dahl":
            # Trial/prepaid credits (paid): never free-filtered.
            models = asyncio.run(m.dahl_models(ATLAS_ROOT, ttl=ttl,
                                               free_only=False))
        elif slug in m.PAID_PROVIDER_KEYS:
            # Paid catalogues are never free-filtered.
            models = asyncio.run(m.paid_models(ATLAS_ROOT, slug, ttl=ttl))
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
    result = {
        "ok": True,
        "provider": slug,
        "tier": getattr(menu, "tier", "") if menu else "",
        "category": getattr(menu, "category", "") if menu else "",
        "count": len(items),
        "models": items,
        "free_only": free_only,
        "source": "cache" if ttl else "live",
    }
    # Memoise against the cache files as they stand after any refetch
    # above (save_cache rewrote them), so the next call can hit.
    stamped = _catalogue_stamp(m, slug)
    if stamped is not None:
        stamp, expires = stamped
        if time.time() < expires:
            with _CATALOGUE_MEMO_LOCK:
                if len(_CATALOGUE_MEMO) > 64:
                    _CATALOGUE_MEMO.clear()
                _CATALOGUE_MEMO[memo_key] = (stamp, expires, result)
    return _catalogue_copy(result)


# ---------------------------------------------------------------------------
# Local-endpoint SSRF guard for the test probe.
#
# A session holder must not turn the dashboard into a port scanner / cloud
# metadata reader: the probe target has to be loopback, RFC1918/ULA/CGNAT
# (Tailscale) private, localhost, or the already-configured local endpoint
# (whose hostname must still resolve only to such addresses). Link-local
# and well-known metadata addresses are blocked even if "configured".
# ---------------------------------------------------------------------------
_ALLOWED_LOCAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "::1/128", "fc00::/7",
))
_METADATA_IPS = {ipaddress.ip_address(a) for a in (
    "169.254.169.254", "169.254.170.2", "100.100.100.100",
    "fd00:ec2::254",
)}
_METADATA_HOSTS = {"metadata.google.internal", "metadata", "instance-data"}


def _ip_allowed(ip) -> bool:
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    # NB: no is_reserved check — ::1 counts as reserved in ipaddress.
    if ip in _METADATA_IPS or ip.is_link_local or ip.is_multicast \
            or ip.is_unspecified:
        return False
    return any(ip in net for net in _ALLOWED_LOCAL_NETS
               if ip.version == net.version)


def _parse_local_url(base_url: str):
    raw = (base_url or "").strip()
    if not raw or any(c.isspace() or ord(c) < 0x20 for c in raw):
        raise ValueError("Local URL is required")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Local URL must be http(s)://host[:port]")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Local URL must not carry credentials, query or fragment")
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("Local URL has an invalid port") from None
    return raw, parsed


def validate_local_base_url(base_url: str,
                            configured: Iterable[str] = ()) -> str:
    """Return the URL if it is a permissible local probe target.

    Raises ValueError otherwise. Hostnames other than localhost are only
    allowed when scheme/host/port exactly match a configured local
    endpoint AND every resolved address is loopback/private (never
    link-local/metadata/public) — a configured name must not become a
    DNS-rebinding route to the metadata service.
    """
    raw, parsed = _parse_local_url(base_url)
    host = parsed.hostname.lower().rstrip(".")
    if host in _METADATA_HOSTS:
        raise ValueError("Local URL host is blocked (metadata endpoint)")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _ip_allowed(ip):
            return raw
        raise ValueError(
            "Local URL must be a loopback/private address "
            "(link-local, metadata and public addresses are blocked)")
    if host == "localhost" or host.endswith(".localhost"):
        return raw
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    configured_match = False
    for candidate in configured or ():
        try:
            _, other = _parse_local_url(candidate)
        except ValueError:
            continue
        other_port = other.port or (443 if other.scheme == "https" else 80)
        if (other.scheme == parsed.scheme
                and (other.hostname or "").lower().rstrip(".") == host
                and other_port == port):
            configured_match = True
            break
    if not configured_match:
        raise ValueError(
            "Local URL host must be localhost, a loopback/private IP, "
            "or the configured local endpoint")
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError:
        raise ValueError("Configured local endpoint does not resolve") from None
    resolved = []
    for info in infos:
        try:
            resolved.append(ipaddress.ip_address(info[4][0]))
        except ValueError:
            raise ValueError("Configured local endpoint resolves oddly") from None
    if not resolved or not all(_ip_allowed(a) for a in resolved):
        raise ValueError(
            "Configured local endpoint must resolve only to "
            "loopback/private addresses")
    return raw


def test_local(base_url: str, api_key: str | None = None,
               configured: Iterable[str] = ()) -> dict[str, Any]:
    """Probe a local endpoint (GET /v1/models) without saving anything."""
    try:
        base_url = validate_local_base_url(base_url, configured)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "models": []}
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


# Proxy reload loop ticks every 5s; give a hot-switch two ticks to land
# before falling back to a restart (old proxy build / wedged loop).
_HOT_SWITCH_TIMEOUT = 12.0
_HOT_SWITCH_POLL = 0.4


def _await_hot_switch(provider: str, model: str) -> bool:
    """True when the running proxy reports the new provider/model live.

    The proxy hot-applies runtime_provider.json within one 5s reload
    tick, so a switch normally needs no restart (in-flight streams
    survive). Unreachable proxy → False immediately; reachable but
    never matching (pre-hot-switch build) → False after the timeout.
    Either way the caller falls back to the old restart path.
    """
    import time

    from . import proxy_client
    deadline = time.monotonic() + _HOT_SWITCH_TIMEOUT
    while True:
        info = proxy_client.root_info()
        if info is None:
            return False
        if info.get("provider") == provider and (
                not model or info.get("default_model") == model):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_HOT_SWITCH_POLL)


def switch(provider: str, model: str) -> dict[str, Any]:
    """Write runtime_provider.json; hot-apply, restart only as fallback.

    The write goes through config_service (the same file, same shape the CLI
    writes). The running proxy picks it up within ~5s and switches live;
    we poll its root endpoint to confirm before reporting success. Only
    if that never lands (proxy down / old build) do we restart through
    the runtime layer, so a tmux install restarts correctly instead of
    being systemctl'd.
    """
    from . import config_service, runtime_service
    if provider not in {p["key"] for p in providers()}:
        return {"ok": False, "error": f"Unknown provider: {provider}"}
    payload = config_service.write_runtime_provider(provider, model)
    paid = provider in _models_mod().PAID_PROVIDER_KEYS
    if _await_hot_switch(provider, model):
        return {
            "ok": True,
            "provider": provider,
            "model": model,
            "written": payload,
            "hot_switched": True,
            "restart": "",
            "note": ("PAID TIER: usage billed to your provider account; "
                     "switched live, no proxy restart"
                     if paid else "switched live, no proxy restart"),
        }
    restart = runtime_service.action("restart")
    return {
        "ok": bool(restart.get("ok")),
        "provider": provider,
        "model": model,
        "written": payload,
        "hot_switched": False,
        "restart": restart.get("message", ""),
        "note": ("PAID TIER: usage billed to your provider account; "
                 "runtime_provider.json written; proxy restarted"
                 if paid else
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
