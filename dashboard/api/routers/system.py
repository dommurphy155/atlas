"""Overview + system management routes (live proxy state)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import security
from ..deps import (
    client_ip,
    rate_limit,
    require_csrf,
    require_reauth,
    require_reauth_strict,
    require_session,
)
from ..services import (
    analytics_service,
    config_service,
    key_service,
    log_service,
    proxy_client,
    runtime_service,
    system_service,
)

router = APIRouter(prefix="/api", tags=["system"])


@router.get("/overview")
def overview(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    log_service.poll()
    live = proxy_client.live_summary()
    cfg = config_service.resolved()
    rt = runtime_service.status()
    rp = config_service.read_runtime_provider()

    detail = (proxy_client.key_health() or {}).get("keys", []) or []
    if not isinstance(detail, list):
        detail = []
    detail = [d for d in detail if isinstance(d, dict)]
    latencies = [d.get("last_latency_ms") for d in detail if d.get("last_latency_ms")]
    avg_latency = round(sum(latencies) / len(latencies), 1) if latencies else None

    total_req = sum(d.get("total_requests", 0) for d in detail)
    total_err = sum(d.get("total_errors", 0) for d in detail)
    error_rate = round((total_err / total_req) * 100, 2) if total_req else 0.0
    tail = log_service.TAIL.summary()

    reachable = bool(live.get("reachable"))
    return {
        "live": live,
        # Configured-on-disk counts: the truth when the proxy is down
        # (live keys are then all zero, which read as "no keys").
        "keypool": key_service.configured_counts(),
        "runtime": rt,
        "config": cfg,
        "runtime_provider": rp,
        "metrics": {
            # Unknown (null), not zero, when the proxy cannot be asked.
            "active_requests": live["keys"]["in_flight"] if reachable else None,
            "total_requests": total_req if reachable else None,
            "avg_latency_ms": avg_latency if reachable else None,
            "error_rate_pct": error_rate if reachable else None,
            "session_requests": tail["total"],
            "session_failed": tail["failed"],
        },
        "series": analytics_service.series(hours=3, bucket=300),
        "models": analytics_service.model_usage(6),
        "errors": log_service.TAIL.recent_errors(5),
        "audit": security.recent_audit(8),
        "has_latency_history": bool(latencies),
    }


@router.get("/system/status")
def system_status(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    unit = system_service.proxy_unit_status()
    return {
        "runtime": runtime_service.status(),
        "proxy": proxy_client.health() or {"status": "unreachable"},
        "proxy_unit": unit,
        "dashboard_unit": system_service.dashboard_unit_status(),
        "process": system_service.process_info(unit.get("pid", 0)),
        "version": system_service.version_info(),
        "health": system_service.health_checks(),
        "provider": config_service.read_runtime_provider(),
    }


@router.get("/system/diagnostics")
def diagnostics(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 30, window=60)
    return system_service.diagnostics()


@router.get("/system/updates")
def updates(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 6, window=60)
    return system_service.check_updates()


@router.get("/system/backups")
def backups(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"backups": system_service.list_backups()}


@router.get("/system/doctor")
def doctor(request: Request) -> dict:
    """`atlas doctor` output, verbatim. Read-only."""
    require_session(request)
    rate_limit(request, 6, window=60)
    return system_service.doctor()


@router.get("/system/update")
def update_info(request: Request) -> dict:
    """Update availability via the CLI's own updater detection. Read-only."""
    require_session(request)
    rate_limit(request, 30, window=60)
    return system_service.update_available()


class UpdateBody(BaseModel):
    password: str


@router.post("/system/update")
def apply_update(body: UpdateBody, request: Request) -> dict:
    """Run `atlas update`. Backs up nothing itself — the updater is
    incremental and preserves data by contract, and never restarts the proxy."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 2, window=300)  # updates are slow and rare
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    res = system_service.apply_update()
    _lines = (res.get("output") or "").strip().splitlines()
    if not res.get("ok"):
        security.audit("atlas_update_failed", "", client_ip(request),
                       _lines[-1] if _lines else "")
        raise HTTPException(502, "Update failed. See the dashboard log for details.")
    security.audit("atlas_updated", "", client_ip(request), _lines[-1] if _lines else "")
    return res


class PortBody(BaseModel):
    port: int
    password: str


@router.post("/system/port")
def set_port(body: PortBody, request: Request) -> dict:
    """Change DASHBOARD_PORT in .env (the CLI's change-port)."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 3, window=60)
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    res = system_service.change_port(body.port)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "invalid port"))
    security.audit("dashboard_port_changed", "", client_ip(request),
                   str(res.get("port")))
    return res


class ActionBody(BaseModel):
    password: str


@router.post("/system/{unit}/{action}")
def unit_action(unit: str, action: str, body: ActionBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 5, window=60)  # max 5 system actions/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    if unit not in ("proxy", "dashboard"):
        raise HTTPException(400, "Unknown unit")
    if action not in system_service.ALLOWED:
        raise HTTPException(400, "Action not allowed")
    res = (system_service.proxy_action(action) if unit == "proxy"
           else system_service.dashboard_action(action))
    if not res.get("ok"):
        security.audit(f"{unit}_{action}_failed", "", client_ip(request),
                       res.get("message", ""))
        raise HTTPException(502, res.get("message", "action failed"))
    security.audit(f"{unit}_{action}", "", client_ip(request), res.get("message", ""))
    return res


class BackupBody(BaseModel):
    # Optional: a backup is reversible, so the step-up window may satisfy it.
    password: str = ""
    label: str = ""


@router.post("/system/backup")
def make_backup(body: BackupBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 3, window=60)  # max 3 backups/min
    # A backup is reversible and writes nothing destructive: the step-up
    # window is enough, so an admin who just signed in is not re-prompted.
    if not require_reauth(request, body.password, allow_window=True):
        raise HTTPException(403, "Reauthentication failed")
    res = system_service.backup_config(body.label.strip()[:32])
    security.audit("config_backed_up" if res.get("ok") else "config_backup_failed",
                   "", client_ip(request), res.get("backup", ""))
    return res
