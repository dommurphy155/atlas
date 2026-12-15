"""Key management routes — masked only, CSRF-protected mutations."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import security
from ..deps import client_ip, rate_limit, require_csrf, require_reauth_strict, require_session
from ..services import analytics_service, key_service, proxy_client

router = APIRouter(prefix="/api", tags=["keys"])

# Import-file size cap: a key file is ~60 bytes/key, so 5 MiB is ~80k keys
# — far beyond any real pool, small enough that reading it cannot spike
# memory. Checked by stat AND by a bounded read (file could grow between).
MAX_IMPORT_FILE_BYTES = 5 * 1024 * 1024


@router.get("/keys")
def list_keys(request: Request, limit: int = 400, offset: int = 0) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    live = proxy_client.key_health()
    if not isinstance(live, dict):
        live = {}
    keys = key_service.list_keys()
    total = len(keys)
    # Bounded page. limit=0 historically meant "everything" (an unbounded
    # export on every poll); it now means the default page. Negative values
    # clamp to a sane page instead of producing nonsense slices.
    limit = int(limit)
    if limit <= 0:
        limit = 400
    limit = min(limit, 2000)
    offset = max(0, int(offset))
    window = keys[offset:offset + limit]
    return {
        "keys": window,
        "summary": live.get("summary") if isinstance(live.get("summary"), dict) else {},
        "pool": {
            "total": total,
            "enabled": sum(1 for k in keys if k["enabled"]),
            "disabled": sum(1 for k in keys if not k["enabled"]),
        },
        "page": {"limit": limit, "offset": int(offset), "returned": len(window)},
    }


@router.get("/keys/utilisation")
def key_utilisation(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"keys": analytics_service.key_utilisation(15)}


class ImportBody(BaseModel):
    keys: list[str]
    password: str


@router.post("/keys/import")
def import_keys(body: ImportBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 10, window=60)  # max 10 imports/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    result = key_service.import_keys(body.keys)
    if result.get("error"):
        security.audit("keys_import_rejected", "", client_ip(request),
                       str(result["error"])[:120])
        raise HTTPException(409, result["error"])
    security.audit("keys_imported", "", client_ip(request),
                   f"added={result['added']} dup={result['duplicates']}")
    return {"ok": True, **result}


class ImportFileBody(BaseModel):
    path: str
    password: str


@router.post("/keys/import-file")
def import_key_file(body: ImportFileBody, request: Request) -> dict:
    """Append keys from a server-side file (`atlas import-key-file`).

    The path is read on the server, so it must be constrained: only files under
    the repo and the operator's home are accepted, and the content is parsed
    with the same append+dedupe semantics as the CLI. Nothing is echoed back
    but counts.
    """
    require_session(request)
    require_csrf(request)
    rate_limit(request, 5, window=60)
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")

    from ..config import REPO_ROOT
    raw = body.path.strip()
    if not raw:
        raise HTTPException(400, "No path given")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = REPO_ROOT / p
    try:
        p = p.resolve()
    except OSError:
        raise HTTPException(400, "Invalid path") from None
    allowed = [REPO_ROOT.resolve(), Path.home().resolve()]
    if not any(a == p or a in p.parents for a in allowed):
        raise HTTPException(403, "Path is outside the allowed roots")
    if not p.is_file():
        raise HTTPException(404, "File not found")

    try:
        if p.stat().st_size > MAX_IMPORT_FILE_BYTES:
            raise HTTPException(413, "Key file is too large to import")
        with p.open("rb") as fh:
            raw_bytes = fh.read(MAX_IMPORT_FILE_BYTES + 1)
    except OSError:
        raise HTTPException(400, "Could not read key file") from None
    if len(raw_bytes) > MAX_IMPORT_FILE_BYTES:
        raise HTTPException(413, "Key file is too large to import")
    lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    result = key_service.import_keys(lines)
    if result.get("error"):
        security.audit("keys_import_rejected", "", client_ip(request),
                       str(result["error"])[:120])
        raise HTTPException(409, result["error"])
    security.audit("keys_imported_file", "", client_ip(request),
                   f"file={p.name} added={result['added']} dup={result['duplicates']}")
    return {"ok": True, "file": p.name, **result}


class RemoveBody(BaseModel):
    fingerprint: str
    password: str


@router.post("/keys/remove")
def remove_key(body: RemoveBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)  # max 20 removals/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    ok = key_service.remove_key(body.fingerprint)
    if not ok:
        raise HTTPException(404, "Key not found")
    security.audit("key_removed", "", client_ip(request), f"fp={body.fingerprint}")
    return {"ok": True}


class ToggleBody(BaseModel):
    fingerprint: str
    enabled: bool
    password: str


@router.post("/keys/toggle")
def toggle_key(body: ToggleBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)  # max 30 toggles/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    ok = key_service.set_enabled(body.fingerprint, body.enabled)
    if not ok:
        raise HTTPException(404, "Key not found or already in that state")
    security.audit("key_enabled" if body.enabled else "key_disabled", "",
                   client_ip(request), f"fp={body.fingerprint}")
    return {"ok": True, "enabled": body.enabled,
            "note": "Keypool reloads on next proxy restart."}


class BulkBody(BaseModel):
    fingerprints: list[str]
    enabled: bool
    password: str


@router.post("/keys/bulk-toggle")
def bulk_toggle(body: BulkBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 5, window=60)  # max 5 bulk ops/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    changed = sum(1 for fp in body.fingerprints
                  if key_service.set_enabled(fp, body.enabled))
    security.audit("keys_bulk_toggled", "", client_ip(request),
                   f"n={changed} enabled={body.enabled}")
    return {"ok": True, "changed": changed}
