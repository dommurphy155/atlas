"""Remote catalogue update: checksummed, fail-closed on tamper,
fail-open to the shipped catalogue on network error.

Plan refs: §4.2 remote update (HTTPS, schema/catalogue version, ETag/TTL
24h, checksum/signature required — a tampered catalogue pointing at a
malicious GGUF is a real supply-chain path), Phase 3. Staleness badge
>90 days (§4.2). Privacy (§10): pull-only, no hardware data is ever sent;
the only headers are Accept / User-Agent / If-None-Match.

Cache lives under ``<data_dir>/local_data/`` (override with ``cache_dir``):
``catalogue_cache.json`` (last verified remote copy) +
``catalogue_cache_meta.json`` ({etag, fetched_at, sha256, ...}).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

SUPPORTED_SCHEMA_VERSIONS = frozenset({1})
DEFAULT_TTL_S = 24 * 3600
STALE_AFTER_DAYS = 90

# transport(method, url, headers, timeout) -> (status, body_bytes, headers)
Transport = Callable[[str, str, dict, float], tuple]


class CatalogueUpdateError(Exception):
    """Raised only in strict mode; default mode returns a fallback dict."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def verify_signature(data: bytes, signature: Optional[bytes],
                     public_key: Optional[bytes] = None) -> bool:
    """STUB — signature verification is not implemented yet.

    Interface reserved for a future minisign/ed25519 check. Until then:
    no signature supplied -> True (the sha256 sidecar is the gate);
    a signature supplied that we cannot verify -> False (fail-closed:
    never claim a signature checked out when it was not checked).
    """
    if not signature:
        return True
    return False


def validate_catalogue(obj: Any, full: bool = False) -> tuple[bool, str]:
    """Schema gate: full shipped-catalogue validation, fail-closed.

    A remote catalogue steers downloads, so the shallow id-only check
    this replaced was not enough: every entry must pass
    catalogue.validate_catalogue (licence thresholds, pinned revisions,
    sha256/size on verified files, min_runtime vs the runtime pin) and
    every quant file must carry sha256+size+revision — no unverified
    bytes, ever. The checksum sidecar proves integrity against
    corruption; it is same-origin, so it is NOT publisher authenticity
    (signature verification remains a stub and fails closed)."""
    if not isinstance(obj, dict):
        return False, "catalogue is not a JSON object"
    schema = obj.get("schema_version")
    if schema not in SUPPORTED_SCHEMA_VERSIONS:
        return False, f"unsupported schema_version {schema!r}"
    if obj.get("catalogue_version") in (None, ""):
        return False, "missing catalogue_version"
    if _parse_iso(obj.get("generated_at")) is None:
        return False, "missing/unparseable generated_at"
    models = obj.get("models") or obj.get("entries")
    if not isinstance(models, list) or not models:
        return False, "models must be a non-empty list"
    for m in models:
        if not isinstance(m, dict) or not m.get("id"):
            return False, "every model entry needs an id"
        for q in m.get("quants") or []:
            files = list((q or {}).get("files") or [])
            if isinstance((q or {}).get("mmproj"), dict):
                files.append(q["mmproj"])
            for f in files:
                if not (isinstance(f, dict) and f.get("sha256")
                        and f.get("size_bytes") and f.get("revision")):
                    return False, (f"{m.get('id')}: quant file without "
                                   "sha256/size_bytes/revision refused")
    if not full:
        return True, "ok"
    try:
        try:
            from .catalogue import validate_catalogue as _full
        except ImportError:
            from catalogue import validate_catalogue as _full  # type: ignore
        probe = dict(obj)
        if "entries" not in probe:
            probe["entries"] = models
        errors = _full(probe)
    except Exception as exc:  # validator unavailable = fail closed
        return False, f"full catalogue validation unavailable: {exc}"
    if errors:
        return False, "; ".join(errors[:5])
    return True, "ok"


def staleness(catalogue: Optional[dict], *, now: Optional[datetime] = None) -> dict:
    generated = _parse_iso((catalogue or {}).get("generated_at"))
    if generated is None:
        return {"stale": True, "age_days": None,
                "warning": "catalogue generated_at unknown; treat as stale"}
    age = ((now or _now()) - generated).days
    stale = age > STALE_AFTER_DAYS
    return {"stale": stale, "age_days": age,
            "warning": (f"catalogue is {age} days old (>{STALE_AFTER_DAYS}); "
                        "model families churn quarterly, refresh advised")
            if stale else None}


def _url_allowed(url: str) -> bool:
    """HTTPS only; plain HTTP solely for loopback (local test/dev mirrors)."""
    p = urlparse(url)
    if p.scheme == "https":
        return bool(p.netloc)
    return p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost", "::1")


def default_transport(method: str, url: str, headers: dict, timeout: float) -> tuple:
    req = urllib.request.Request(url, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    # Public HTTPS catalogue (loopback HTTP allowed for dev mirrors);
    # honour env proxy for egress-restricted hosts.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers.items()) if e.headers else {}


def load_shipped_catalogue(path: Optional[str | Path] = None) -> Optional[dict]:
    """Shipped catalogue beside this package (catalogue.json, builder B)."""
    p = Path(path) if path else Path(__file__).with_name("catalogue.json")
    try:
        obj = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    ok, _ = validate_catalogue(obj)
    return obj if ok else None


def _version_key(value: Any) -> tuple:
    """Comparable catalogue_version: ints, dotted, or ISO-ish strings."""
    parts = str(value).replace("-", ".").split(".")
    return tuple(int(p) if p.isdigit() else p for p in parts)


def _result(catalogue: Optional[dict], source: str, status: str, *,
            error: Optional[str] = None, etag: Optional[str] = None,
            now: Optional[datetime] = None, extra_warnings: tuple = ()) -> dict:
    stale = staleness(catalogue, now=now)
    warnings = [w for w in (stale["warning"], *extra_warnings) if w]
    return {"catalogue": catalogue, "source": source, "status": status,
            "catalogue_version": (catalogue or {}).get("catalogue_version"),
            "generated_at": (catalogue or {}).get("generated_at"),
            "stale": stale["stale"], "age_days": stale["age_days"],
            "warnings": warnings, "etag": etag, "error": error}


def fetch_catalogue_update(url: str, data_dir: str | Path, *,
                           shipped_path: Optional[str | Path] = None,
                           checksum_url: Optional[str] = None,
                           signature: Optional[bytes] = None,
                           cache_dir: Optional[str | Path] = None,
                           ttl_s: float = DEFAULT_TTL_S, force: bool = False,
                           timeout: float = 20.0, strict: bool = False,
                           now: Optional[datetime] = None,
                           transport: Optional[Transport] = None) -> dict:
    """Fetch/refresh the remote catalogue; always returns a usable dict.

    Statuses: ``updated`` | ``not_modified`` | ``cache_fresh`` |
    ``kept_shipped_newer`` | ``rejected_checksum`` | ``rejected_schema`` |
    ``rejected_signature`` | ``network_error`` | ``unavailable``.
    Checksum/schema/signature rejection is fail-closed (remote bytes are
    discarded, cache not overwritten, shipped catalogue served); network
    failure is fail-open (verified cache if present, else shipped).
    ``strict=True`` raises CatalogueUpdateError instead of falling back.
    """
    now = now or _now()
    send = transport or default_transport
    cache_root = Path(cache_dir) if cache_dir else Path(data_dir) / "local_data"
    cache_file = cache_root / "catalogue_cache.json"
    meta_file = cache_root / "catalogue_cache_meta.json"
    shipped = load_shipped_catalogue(shipped_path)

    cached: Optional[dict] = None
    meta: dict = {}
    try:
        cached = json.loads(cache_file.read_text())
        if not validate_catalogue(cached, full=True)[0]:
            cached = None
    except (OSError, ValueError):
        cached = None
    try:
        meta = json.loads(meta_file.read_text())
    except (OSError, ValueError):
        meta = {}

    def fallback(status: str, error: str) -> dict:
        if strict:
            raise CatalogueUpdateError(f"{status}: {error}")
        if status == "network_error" and cached is not None:
            return _result(cached, "cache", status, error=error,
                           etag=meta.get("etag"), now=now)
        if shipped is not None:
            return _result(shipped, "shipped", status, error=error, now=now)
        if cached is not None and status == "network_error":
            return _result(cached, "cache", status, error=error, now=now)
        return _result(None, "none", "unavailable", error=error, now=now)

    if not _url_allowed(url):
        return fallback("rejected_schema",
                        f"catalogue URL must be HTTPS (loopback HTTP only): {url}")
    checksum_url = checksum_url or (url + ".sha256")
    if not _url_allowed(checksum_url):
        return fallback("rejected_checksum",
                        f"checksum URL must be HTTPS (loopback HTTP only): {checksum_url}")

    fetched_at = meta.get("fetched_at_epoch")
    if cached is not None and not force and isinstance(fetched_at, (int, float)) \
            and (now.timestamp() - fetched_at) < ttl_s:
        return _result(cached, "cache", "cache_fresh",
                       etag=meta.get("etag"), now=now)

    headers = {"Accept": "application/json", "User-Agent": "atlas-catalogue"}
    if meta.get("etag") and cached is not None:
        headers["If-None-Match"] = meta["etag"]
    try:
        status, raw, resp_headers = send("GET", url, headers, timeout)
        if raw is not None and len(raw) > 16 * 1024 * 1024:
            return fallback("rejected_schema",
                            "remote catalogue exceeds 16MiB cap")
    except Exception as e:
        return fallback("network_error", f"{type(e).__name__}: {e}")
    resp_headers = {str(k).lower(): v for k, v in (resp_headers or {}).items()}

    if status == 304 and cached is not None:
        meta["fetched_at_epoch"] = now.timestamp()
        _write_json(meta_file, meta)
        return _result(cached, "cache", "not_modified",
                       etag=meta.get("etag"), now=now)
    if status != 200:
        return fallback("network_error", f"catalogue fetch HTTP {status}")

    # Checksum sidecar is mandatory: unverifiable bytes are never accepted.
    try:
        c_status, c_raw, _ = send("GET", checksum_url,
                                  {"Accept": "text/plain",
                                   "User-Agent": "atlas-catalogue"}, timeout)
    except Exception as e:
        return fallback("rejected_checksum",
                        f"checksum sidecar unreachable: {type(e).__name__}: {e}")
    if c_status != 200:
        return fallback("rejected_checksum",
                        f"checksum sidecar HTTP {c_status}; refusing unverified catalogue")
    expected = c_raw.decode("utf-8", "replace").strip().split()[0].lower() \
        if c_raw.strip() else ""
    actual = hashlib.sha256(raw).hexdigest()
    if len(expected) != 64 or expected != actual:
        return fallback("rejected_checksum",
                        "sha256 mismatch: remote catalogue discarded (fail-closed)")
    if not verify_signature(raw, signature):
        return fallback("rejected_signature",
                        "signature present but unverifiable (stub); refusing catalogue")
    try:
        remote = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        return fallback("rejected_schema", f"remote catalogue not JSON: {e}")
    ok, why = validate_catalogue(remote, full=True)
    if not ok:
        return fallback("rejected_schema", f"remote catalogue invalid: {why}")

    if shipped is not None and _version_key(remote["catalogue_version"]) \
            < _version_key(shipped["catalogue_version"]):
        return _result(shipped, "shipped", "kept_shipped_newer", now=now,
                       extra_warnings=("remote catalogue older than shipped; "
                                       "keeping shipped",))

    etag = resp_headers.get("etag")
    cache_root.mkdir(parents=True, exist_ok=True)
    tmp = cache_file.with_suffix(".json.tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, cache_file)
    _write_json(meta_file, {"etag": etag, "fetched_at_epoch": now.timestamp(),
                            "fetched_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "sha256": actual, "url": url,
                            "catalogue_version": remote["catalogue_version"]})
    return _result(remote, "remote", "updated", etag=etag, now=now)


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n")
    os.replace(tmp, path)


def catalogue_age_warning(catalogue: Optional[dict], **kw: Any) -> Optional[str]:
    """Convenience for UI: staleness warning string or None (>90d)."""
    return staleness(catalogue, **kw)["warning"]


__all__ = ["fetch_catalogue_update", "load_shipped_catalogue",
           "validate_catalogue", "verify_signature", "staleness",
           "catalogue_age_warning", "CatalogueUpdateError",
           "SUPPORTED_SCHEMA_VERSIONS", "DEFAULT_TTL_S", "STALE_AFTER_DAYS"]
