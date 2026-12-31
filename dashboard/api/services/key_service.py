"""Key service — reads/mutates the SAME key files the proxy + CLI use.

Every provider in the registry owns its own key file; all functions take an
optional ``provider`` (allowlisted against the registry, ``local`` excluded —
its optional key lives in the local-model config, not a key pool). Omitting
it keeps the historical behaviour: the active runtime provider's pool.
Raw keys never leave this module un-masked. Mutations mirror `atlas import-key`
(append + dedupe, never overwrite).
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ..config import REPO_ROOT
from .config_service import _proxy_config


# Tier order for the API Keys page: FREE, then NO KEY, then PAID.
_TIER_ORDER = {"free": 0, "no_api_key": 1, "paid": 2}


def allowed_providers() -> list[str]:
    """Provider names the keypool may address, in display order.

    The allowlist IS the registry minus ``local``: a caller-supplied name
    can never reach a path outside the registered per-provider key files.
    """
    cfg = _proxy_config()
    names = [n for n in cfg.PROVIDERS if n != "local"]
    return sorted(names, key=lambda n: (_TIER_ORDER.get(cfg.PROVIDERS[n].tier, 3),
                                        list(cfg.PROVIDERS).index(n)))


def resolve_provider(provider: str | None = None) -> str:
    """Canonical provider name, or ValueError for anything off-allowlist.

    ``None``/empty means the active runtime provider (historical default;
    may be ``local``/``kilo``, which simply have no pool). An explicit
    ``local`` is rejected: its key is managed with the local-model
    settings, and writing the registry's placeholder file would orphan it.
    """
    cfg = _proxy_config()
    if provider is None or not str(provider).strip():
        return cfg.PROVIDER
    name = cfg.normalize_provider(str(provider))
    if name not in allowed_providers():
        raise ValueError(f"Unknown provider: {provider!r}")
    return name


def active_provider() -> str:
    return _proxy_config().PROVIDER


def _provider_cfg(name: str):
    return _proxy_config().PROVIDERS[name]


def _key_file(provider: str | None = None) -> Path:
    name = resolve_provider(provider)
    cfg = _proxy_config()
    registry_path = _provider_cfg(name).key_file
    if name == "openrouter":
        # KEY_FILE is OpenRouter's file; honour a monkeypatched/operator
        # override of the module global (tests patch it directly).
        global_path = getattr(cfg, "KEY_FILE", registry_path)
        if global_path != registry_path:
            return Path(global_path)
    return Path(registry_path)


def keyless_active(provider: str | None = None) -> bool:
    """True when the provider needs no key (Kilo anonymous tier, local).

    Key management must refuse cleanly under a keyless provider — there is
    no key file to read or write, and silently falling through to the
    OpenRouter file was the old bug this replaces.
    """
    try:
        return not _provider_cfg(resolve_provider(provider)).requires_key
    except Exception:  # noqa: BLE001 — dashboard must stay up
        return False


def _dead_file() -> Path:
    cfg = _proxy_config()
    try:
        return Path(cfg.get_dead_keys_file())
    except Exception:
        return REPO_ROOT / "data" / "dead_keys.txt"


@contextmanager
def _key_file_lock(provider: str | None = None):
    """Exclusive advisory lock serializing key-file read-modify-write cycles.

    Append (import) and atomic-replace (toggle/remove) run under the same
    lock, re-reading under it, so an appended key can never be overwritten
    by a concurrent replace built from a stale read.
    """
    p = _key_file(provider)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.with_name(p.name + ".lock")
    fh = open(lock_path, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def mask(key: str) -> str:
    if len(key) <= 12:
        return "••••"
    return f"{key[:6]}…{key[-4:]}"


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def _read_lines(provider: str | None = None) -> list[str]:
    p = _key_file(provider)
    if not p.exists():
        return []
    return p.read_text(encoding="utf-8", errors="replace").splitlines()


def list_keys(masked: bool = True, provider: str | None = None) -> list[dict]:
    """Return key metadata. Masked by default — never raw.

    ``index`` is the raw file-line number (stable identity for mutations);
    live proxy state joins on the *pool* index — the running count of
    enabled, valid, deduped keys in file order, mirroring the proxy's own
    loader — exposed as ``pool_index``. Joining on the raw line number put
    every following key's state on the wrong row after any comment, blank,
    duplicate, or disabled line.
    """
    if not masked:
        raise ValueError("list_keys only returns masked metadata")
    name = resolve_provider(provider)
    if keyless_active(name):
        return []
    prefix = _provider_cfg(name).key_prefix
    # Live health belongs to the ACTIVE provider's pool only; joining it
    # onto another provider's rows would badge them with foreign state.
    live = _live_by_index() if name == active_provider() else {}
    out: list[dict] = []
    pool_index = -1
    seen_enabled: set[str] = set()
    lines = _read_lines(name)
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s or s.startswith("#") or (prefix and not s.startswith(prefix)):
            continue
        if s in seen_enabled:
            # Proxy dedupes; a duplicate line has no pool slot of its own.
            d = {}
            this_pool = None
        else:
            seen_enabled.add(s)
            pool_index += 1
            this_pool = pool_index
            d = live.get(this_pool, {})
        out.append({
            "provider": name,
            "last4": s[-4:] if len(s) > 4 else "",
            "index": i,
            "pool_index": this_pool,
            "masked": mask(s),
            "fingerprint": fingerprint(s),
            "enabled": True,
            "state": d.get("state", "UNKNOWN"),
            "in_flight": d.get("in_flight", 0),
            "consecutive_errors": d.get("consecutive_errors", 0),
            "total_requests": d.get("total_requests", 0),
            "total_errors": d.get("total_errors", 0),
            "last_status": d.get("last_status"),
            "last_latency_ms": d.get("last_latency_ms"),
            "cooldown_remaining_s": d.get("cooldown_remaining_s", 0),
        })
    for j, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("#") and s[1:].strip() and (not prefix or s[1:].strip().startswith(prefix)):
            out.append({
                "provider": name,
                "last4": s[1:].strip()[-4:],
                "index": j, "pool_index": None, "masked": mask(s[1:].strip()),
                "fingerprint": fingerprint(s[1:].strip()), "enabled": False,
                "state": "DISABLED", "in_flight": 0, "consecutive_errors": 0,
                "total_requests": 0, "total_errors": 0, "last_status": None,
                "last_latency_ms": None, "cooldown_remaining_s": 0,
            })
    return out


def _live_by_index() -> dict:
    try:
        from . import proxy_client
        keys = (proxy_client.key_health() or {}).get("keys", [])
        if not isinstance(keys, list):
            return {}
        return {d["index"]: d for d in keys
                if isinstance(d, dict) and "index" in d}
    except Exception:  # noqa: BLE001
        return {}


def server_side_key(provider: str) -> str:
    """First enabled key for ``provider``, for dashboard-internal use ONLY.

    This is the one deliberate exception to "raw keys never leave this
    module": server-side voice (STT/TTS) must present the user's own
    OpenAI key to OpenAI from the dashboard process. Callers must never
    serialise, log, or return the value to a client — it exists only to
    build an Authorization header inside this process. Returns "" when
    no enabled key is configured.
    """
    try:
        name = resolve_provider(provider)
    except Exception:  # noqa: BLE001 — unknown provider = no key
        return ""
    if keyless_active(name):
        return ""
    prefix = _provider_cfg(name).key_prefix
    seen: set[str] = set()
    for ln in _read_lines(name):
        s = ln.strip()
        if not s or s.startswith("#") or (prefix and not s.startswith(prefix)):
            continue
        if s in seen:
            continue
        seen.add(s)
        return s
    return ""


def pool_summary(provider: str | None = None) -> dict:
    name = resolve_provider(provider)
    if keyless_active(name):
        return {"total": 0, "enabled": 0, "disabled": 0, "live": {},
                "keyless": True}
    keys = list_keys(provider=name)
    live = _live_by_index() if name == active_provider() else {}
    enabled = [k for k in keys if k["enabled"]]
    return {
        "total": len(keys),
        "enabled": len(enabled),
        "disabled": len(keys) - len(enabled),
        "live": live,
    }


def configured_counts(provider: str | None = None) -> dict:
    """Key counts from the file on disk, no live proxy state.

    Mirrors list_keys() row semantics exactly (enabled rows including
    duplicates, disabled commented rows) so Overview and API Keys can
    never disagree about how many keys are configured — the critic
    swarm saw "0/0 keys" on Overview while API Keys showed 1,175,
    because Overview only read the (down) proxy. Cheap: no live join,
    no fingerprinting, safe on the 5s overview poll.
    """
    name = resolve_provider(provider)
    if keyless_active(name):
        return {"total": 0, "enabled": 0, "disabled": 0, "keyless": True}
    prefix = _provider_cfg(name).key_prefix
    enabled = disabled = 0
    for ln in _read_lines(name):
        s = ln.strip()
        if s and not s.startswith("#") and (not prefix or s.startswith(prefix)):
            enabled += 1
        elif s.startswith("#") and s[1:].strip() and (not prefix or s[1:].strip().startswith(prefix)):
            disabled += 1
    return {"total": enabled + disabled, "enabled": enabled,
            "disabled": disabled, "keyless": False}


def provider_catalogue() -> list[dict]:
    """Every keypool provider with on-disk counts, grouped by tier.

    Counts come from each provider's own key file (configured_counts), so
    the API Keys page can show/add keys for providers that are not the
    active runtime provider. Kilo is listed with ``requires_key=False``.
    """
    active = active_provider()
    out = []
    for name in allowed_providers():
        pcfg = _provider_cfg(name)
        try:
            counts = configured_counts(name)
        except Exception:  # noqa: BLE001 — one bad file must not blank the page
            counts = {"total": 0, "enabled": 0, "disabled": 0,
                      "keyless": not pcfg.requires_key}
        out.append({
            "key": name,
            "label": pcfg.label,
            "description": pcfg.description,
            "tier": pcfg.tier,
            "category": pcfg.category,
            "requires_key": bool(pcfg.requires_key),
            "key_prefix": pcfg.key_prefix,
            "active": name == active,
            "total": counts["total"],
            "enabled": counts["enabled"],
            "disabled": counts["disabled"],
        })
    return out


def set_enabled(fingerprint_to_toggle: str, enabled: bool,
                provider: str | None = None) -> bool:
    """Comment a key out (disable) or uncomment it (enable), atomically.

    The proxy's loader skips `#`-prefixed lines, so commenting is the native
    disable mechanism — no second source of truth is introduced.
    Serialized under the key-file lock so a concurrent import cannot be
    lost to the atomic replace.
    """
    name = resolve_provider(provider)
    if keyless_active(name):
        return False
    p = _key_file(name)
    if not p.exists():
        return False
    with _key_file_lock(name):
        return _set_enabled_locked(p, fingerprint_to_toggle, enabled)


def _set_enabled_locked(p: Path, fingerprint_to_toggle: str, enabled: bool) -> bool:
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    changed = False
    out = []
    for ln in lines:
        stripped = ln.strip()
        body = stripped[1:].strip() if stripped.startswith("#") else stripped
        if body and fingerprint(body) == fingerprint_to_toggle:
            if enabled and stripped.startswith("#"):
                out.append(body + "\n")
                changed = True
                continue
            if not enabled and not stripped.startswith("#"):
                out.append("#" + ln)
                changed = True
                continue
        out.append(ln)
    if not changed:
        return False
    _atomic_write(p, "".join(out))
    return True


def _atomic_write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(str(p.parent), 0o700)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".atlas_keys_", suffix=".tmp")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(str(p), 0o600)


def import_keys(raw_keys: list[str], provider: str | None = None) -> dict:
    """Append+dedupe new keys — identical semantics to the CLI."""
    name = resolve_provider(provider)
    if keyless_active(name):
        return {"added": 0, "duplicates": 0, "rejected": 0, "keyless": True,
                "error": f"{_provider_cfg(name).label} needs no API key; "
                         "there is no key pool to import into."}
    with _key_file_lock(name):
        return _import_keys_locked(raw_keys, name)


def _import_keys_locked(raw_keys: list[str], provider: str) -> dict:
    prefix = _provider_cfg(provider).key_prefix
    p = _key_file(provider)
    existing = set()
    for ln in _read_lines(provider):
        s = ln.strip()
        if s.startswith("#"):
            # A disabled (#-commented) key is still present: importing it
            # must count as a duplicate, not append an enabled copy that
            # silently re-enables a key the operator turned off.
            s = s[1:].strip()
        if s:
            existing.add(s)

    candidates: list[str] = []
    seen: set[str] = set()
    for raw in raw_keys:
        for piece in raw.replace(",", "\n").splitlines():
            s = piece.strip()
            if s and not s.startswith("#") and s not in seen:
                seen.add(s)
                candidates.append(s)
    valid = [k for k in candidates if not prefix or k.startswith(prefix)]
    new = [k for k in valid if k not in existing]

    if not new:
        return {"added": 0, "duplicates": len(valid), "rejected": len(candidates) - len(valid)}

    p.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only permissions on credential file (security: restrict key material)
    os.chmod(str(p.parent), 0o700)
    # If the file does not end with a newline, the first appended key
    # would fuse onto the last existing line, corrupting both keys.
    prefix = ""
    try:
        if p.stat().st_size > 0:
            with p.open("rb") as fh:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    prefix = "\n"
    except OSError:
        prefix = ""
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(prefix + "\n".join(new) + "\n")
    # Tighten permissions on every write — an existing file keeps its old
    # mode unless we reset it (the file predating this code is a real case).
    os.chmod(str(p), 0o600)
    return {"added": len(new), "duplicates": len(valid) - len(new), "rejected": len(candidates) - len(valid)}


def remove_key(fingerprint_to_remove: str,
               provider: str | None = None) -> bool:
    """Remove a key by fingerprint (we never accept raw key removal).

    The line is dropped from the key file under the key-file lock. (No
    dead-key side file is written: earlier docs claimed one; the proxy's
    own retirement path handles provider dead-key bookkeeping.)
    """
    name = resolve_provider(provider)
    if keyless_active(name):
        return False
    p = _key_file(name)
    if not p.exists():
        return False
    with _key_file_lock(name):
        return _remove_key_locked(p, fingerprint_to_remove)


def _remove_key_locked(p: Path, fingerprint_to_remove: str) -> bool:
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    kept, removed_key = [], None
    for ln in lines:
        s = ln.strip()
        body = s[1:].strip() if s.startswith("#") else s
        if body and fingerprint(body) == fingerprint_to_remove:
            # Enabled or disabled (#-commented) line alike — the UI lists
            # both with a Remove action, so both must be removable.
            removed_key = body
            continue
        kept.append(ln)
    if removed_key is None:
        return False
    # Write to an owner-only temp file, then atomically replace (security: keep
    # credential material 0o600 throughout).
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(str(p.parent), 0o700)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".atlas_keys_", suffix=".tmp")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(kept))
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(str(p), 0o600)
    return True
