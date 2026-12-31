"""System service — lifecycle, systemd, updates, diagnostics.

Only allow-listed actions exist. No user string ever reaches a shell.
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ..config import ATLAS_ROOT, BACKUP_DIR, ENV_FILE, VERSION


def _harness_dir() -> Path:
    """Where the CLI's own modules live (atlas/bin) — updater, harness, runtime."""
    return ATLAS_ROOT / "atlas" / "bin"

PROXY_SERVICE = "atlas-proxy.service"
DASHBOARD_SERVICE = "atlas-dashboard.service"
ALLOWED = {"start", "stop", "restart"}


def _run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
    """Run a fixed argv (never a shell string)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, "command not found"
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def _scope(unit: str) -> list[str]:
    """--user when a per-user unit exists (user installs; no sudo/polkit),
    system manager only as root."""
    rc, _ = _run(["systemctl", "--user", "cat", unit], timeout=15)
    if rc == 0:
        return ["--user"]
    return []


def _systemctl(unit: str, action: str) -> dict[str, Any]:
    if action not in ALLOWED:
        return {"ok": False, "message": f"action not allowed: {action}"}
    rc, out = _run(["systemctl", *_scope(unit), action, unit])
    return {"ok": rc == 0, "message": out or f"{action} {unit}", "code": rc}


def proxy_action(action: str) -> dict[str, Any]:
    """Drive the proxy through the EXISTING runtime layer.

    The installation may run under systemd, tmux, or a bare process — the
    runtime layer (atlas/bin/runtime.py) already knows which and owns the
    correct start/stop/restart for it. Calling systemctl here would break any
    install that is not systemd-managed.
    """
    from . import runtime_service
    return runtime_service.action(action)


def proxy_unit_status() -> dict[str, Any]:
    """Status of the proxy under whatever supervisor actually owns it."""
    from . import runtime_service
    rt = runtime_service.status()
    unit = unit_status(PROXY_SERVICE)
    mode = (rt.get("mode") or "unknown").replace(" (tmux)", "").strip()
    # The systemd unit is authoritative only when it is the live supervisor.
    if unit.get("active") == "active":
        return {**unit, "supervisor": "systemd", "mode": rt.get("mode", "")}
    return {
        "unit": mode,
        "active": "active" if rt.get("running") else "inactive",
        "sub": rt.get("session", ""),
        "pid": 0,
        "since": rt.get("message", ""),
        "loaded": True,
        "supervisor": mode,
        "mode": rt.get("mode", ""),
    }


def dashboard_action(action: str) -> dict[str, Any]:
    return _systemctl(DASHBOARD_SERVICE, action)


def dashboard_unit_status() -> dict[str, Any]:
    """Status of the dashboard serving this very request.

    The systemd unit is authoritative only when active. Otherwise the
    truth is "running, just not under systemd" (tmux/bare/dev) — the
    page must never call itself inactive/dead while serving itself.
    """
    unit = unit_status(DASHBOARD_SERVICE)
    if unit.get("active") == "active":
        return {**unit, "supervisor": "systemd"}
    return {
        "unit": DASHBOARD_SERVICE,
        "active": "active",
        "sub": "running (not under systemd)",
        "pid": os.getpid(),
        "since": "",
        "loaded": unit.get("loaded", False),
        "supervisor": "direct",
    }


def unit_status(unit: str) -> dict[str, Any]:
    rc, out = _run(["systemctl", *_scope(unit), "show", unit,
                    "--property=ActiveState,SubState,MainPID,ExecMainStartTimestamp",
                    "--no-pager"])
    fields = dict(
        line.split("=", 1) for line in out.splitlines() if "=" in line
    )
    return {
        "unit": unit,
        "active": fields.get("ActiveState", "unknown") if rc == 0 else "unknown",
        "sub": fields.get("SubState", ""),
        "pid": _int_or_zero(fields.get("MainPID")),
        "since": fields.get("ExecMainStartTimestamp", ""),
        "loaded": rc == 0,
    }


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def process_info(pid: int) -> dict[str, Any]:
    if not pid:
        return {}
    try:
        stat = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return {}
    info: dict[str, Any] = {}
    for line in stat.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            info[k.strip()] = v.strip()
    try:
        info["cmdline"] = Path(f"/proc/{pid}/cmdline").read_text().replace("\0", " ").strip()
    except OSError:
        pass
    return {
        "pid": pid,
        "state": info.get("State", ""),
        "vms": info.get("VmRSS", ""),
        "threads": info.get("Threads", ""),
        "cmdline": info.get("cmdline", ""),
    }


def health_checks() -> dict[str, Any]:
    from . import proxy_client
    checks = []
    h = proxy_client.health()
    checks.append({"name": "proxy reachable", "ok": isinstance(h, dict),
                   "detail": h.get("status", "unreachable") if isinstance(h, dict)
                   else "unreachable"})
    kh = proxy_client.key_health() or {}
    summary = kh.get("summary", {}) if isinstance(kh, dict) else {}
    if not isinstance(summary, dict):
        summary = {}
    healthy = _int_or_zero(summary.get("healthy"))
    total = _int_or_zero(summary.get("total"))
    if not isinstance(h, dict):
        # Proxy down: key health is UNKNOWN, not 0/0 failed (swarm4) —
        # Overview already says "health unknown, not zero".
        checks.append({
            "name": "keypool has healthy keys",
            "ok": None,
            "state": "unknown",
            "detail": "unknown — proxy down, not zero",
        })
    else:
        checks.append({
            "name": "keypool has healthy keys",
            "ok": healthy > 0,
            "detail": f"{healthy}/{total} healthy",
        })
    checks.append({"name": "dashboard database", "ok": _db_ok(),
                   "detail": "write/read ok" if _db_ok() else "unavailable"})
    checks.append({"name": "file permissions", "ok": _perms_ok(),
                   "detail": _perms_detail()})
    known = [c for c in checks if c.get("ok") is not None]
    return {"checks": checks, "ok": all(c["ok"] for c in known),
            "unknown": len(known) != len(checks)}


def _perms_ok() -> bool:
    """Verify critical files have owner-only permissions."""
    import stat

    from ..config import DB_PATH, ENV_FILE
    critical = [DB_PATH, ENV_FILE, _key_file()]
    for p in critical:
        try:
            st = p.stat()
            mode = stat.S_IMODE(st.st_mode)
            if mode & 0o077:  # group or other has any access
                return False
        except OSError:
            continue
    return True


def _perms_detail() -> str:
    import stat

    from ..config import DB_PATH, ENV_FILE
    issues = []
    for p in [DB_PATH, ENV_FILE, _key_file()]:
        try:
            mode = stat.S_IMODE(p.stat().st_mode)
            if mode & 0o077:
                issues.append(f"{p.name}={oct(mode)}")
        except OSError:
            pass
    return ", ".join(issues) if issues else "all 0600"


def _db_ok() -> bool:
    try:
        from .. import db
        with db.connect() as conn:
            conn.execute("SELECT 1").fetchone()
        return True
    except Exception:  # noqa: BLE001
        return False


# version_info shells out to git three times (~31ms) and the System page
# polls it; commit/branch/dirty cannot change faster than a human can
# edit, so a 10s TTL is invisible in practice. apply_update() invalidates
# explicitly so a just-applied update never shows the old commit.
_VERSION_CACHE: dict[str, Any] = {"at": 0.0, "value": None}
_VERSION_TTL_SECONDS = 10.0


def _reset_version_cache() -> None:
    _VERSION_CACHE.update({"at": 0.0, "value": None})


def version_info() -> dict[str, Any]:
    now = time.monotonic()
    cached = _VERSION_CACHE.get("value")
    if cached is not None and now - _VERSION_CACHE["at"] < _VERSION_TTL_SECONDS:
        return dict(cached)
    rc, out = _run(["git", "-C", str(ATLAS_ROOT), "log", "-1", "--format=%h %s"])
    branch = _run(["git", "-C", str(ATLAS_ROOT), "rev-parse", "--abbrev-ref", "HEAD"])[1]
    value = {
        "dashboard": VERSION,
        "commit": out if rc == 0 else "unknown",
        "branch": branch,
        "dirty": bool(_run(["git", "-C", str(ATLAS_ROOT), "status", "--porcelain"])[1]),
    }
    _VERSION_CACHE.update({"at": now, "value": value})
    return dict(value)


_UPDATES_CACHE: dict[str, Any] = {"at": 0.0, "value": None}


def check_updates() -> dict[str, Any]:
    # 60s server-side cache: the System page polls this, and each uncached
    # call shells out to `git fetch`. Failures are cached too (ok:false is
    # preserved verbatim - never upgraded to "up to date" by the cache).
    import time as _time
    now = _time.monotonic()
    cached = _UPDATES_CACHE.get("value")
    if cached is not None and now - _UPDATES_CACHE["at"] < 60:
        return dict(cached)
    value = _check_updates_uncached()
    _UPDATES_CACHE.update({"at": now, "value": value})
    return dict(value)


def _check_updates_uncached() -> dict[str, Any]:
    # A REAL fetch: --dry-run never updates remote-tracking refs, so the
    # rev-list below compared against a stale @{u} and always said
    # "up to date". Fetch only moves remote-tracking refs, never the
    # working tree or current branch.
    rc, out = _run(["git", "-C", str(ATLAS_ROOT), "fetch", "--quiet"], timeout=30)
    if rc != 0:
        # A failed fetch must never masquerade as "up to date".
        return {"available": False, "behind": 0, "ok": False,
                "detail": f"update check failed (git fetch exit {rc})"}
    behind = _run(["git", "-C", str(ATLAS_ROOT), "rev-list", "--count", "HEAD..@{u}"])
    if behind[0] != 0:
        return {"available": False, "behind": 0, "ok": False,
                "detail": "update check failed (no upstream comparison)"}
    try:
        n = int(behind[1].strip() or 0)
    except ValueError:
        return {"available": False, "behind": 0, "ok": False,
                "detail": "update check failed (unparseable git output)"}
    return {"available": n > 0, "behind": n, "ok": True,
            "detail": "update available" if n > 0 else "up to date"}


def backup_config(label: str = "") -> dict[str, Any]:
    """Copy the credential/config surface into an owner-only backup dir.

    ``label`` is reduced to a safe slug: it lands in a filesystem path, so any
    separator or dot sequence could escape BACKUP_DIR.
    """
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(BACKUP_DIR, 0o700)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    slug = re.sub(r"[^A-Za-z0-9_-]", "", label or "")[:32]
    # Unique suffix + exist_ok=False: two backups in the same second (or
    # a pre-planted dir/symlink at the predictable name) must never merge
    # into, or be followed into, an existing directory.
    for _ in range(10):
        name = f"{stamp}{'_' + slug if slug else ''}_{secrets.token_hex(3)}"
        dest = BACKUP_DIR / name
        try:
            dest.mkdir(parents=False, exist_ok=False)
            break
        except FileExistsError:
            continue
    else:
        return {"ok": False, "backup": "", "copied": [],
                "error": "could not allocate a unique backup directory"}
    os.chmod(dest, 0o700)
    copied = []
    for src in (ENV_FILE, ATLAS_ROOT / "data" / "proxy_data"):
        if src.is_symlink() and not src.exists():
            continue
        if src.exists():
            tgt = dest / src.name
            if src.is_dir() and not src.is_symlink():
                # symlinks=True: preserve links as links instead of
                # following them and copying whatever they point at
                # (outside files) into the backup.
                shutil.copytree(src, tgt, symlinks=True)
            else:
                shutil.copy2(src, tgt, follow_symlinks=False)
                if not tgt.is_symlink():
                    os.chmod(tgt, 0o600)
            copied.append(str(src))
    keyfile = _key_file()
    if keyfile.exists() or keyfile.is_symlink():
        tgt = dest / keyfile.name
        if not tgt.exists() and not tgt.is_symlink():
            shutil.copy2(keyfile, tgt, follow_symlinks=False)
            if not tgt.is_symlink():
                os.chmod(tgt, 0o600)
            copied.append(str(keyfile))
    return {"ok": True, "backup": str(dest), "copied": copied}


def _key_file() -> Path:
    from .config_service import _proxy_config
    return Path(_proxy_config().KEY_FILE)


def list_backups() -> list[dict[str, Any]]:
    if not BACKUP_DIR.exists():
        return []
    out = []
    try:
        entries = list(BACKUP_DIR.iterdir())
    except OSError:
        return []
    for d in entries:
        # One stat per entry, race-tolerant: an entry deleted between
        # iterdir and stat (concurrent cleanup) must not 500 the list,
        # and a symlinked "backup" pointing elsewhere is not listed.
        try:
            if d.is_symlink():
                continue
            st = d.stat()
        except OSError:
            continue
        import stat as _stat
        if _stat.S_ISDIR(st.st_mode):
            out.append({"name": d.name, "ts": int(st.st_mtime),
                        "path": str(d), "_mtime": st.st_mtime})
    out.sort(key=lambda e: e.pop("_mtime"), reverse=True)
    return out[:20]


def diagnostics() -> dict[str, Any]:
    from ..config import APP_PORT
    from . import proxy_client
    return {
        "version": version_info(),
        "proxy_unit": proxy_unit_status(),
        "dashboard_unit": dashboard_unit_status(),
        "proxy": proxy_client.health(),
        "health": health_checks(),
        "env_file": str(ENV_FILE),
        "env_present": ENV_FILE.exists(),
        "log": str(_log_path()),
        "disk_free_gb": round(shutil.disk_usage(str(ATLAS_ROOT)).free / 1e9, 2),
        # The dashboard's own resolved port, so the change-port control shows
        # the real current value instead of a placeholder.
        "port": APP_PORT,
    }


def _log_path() -> Path:
    from ..config import PROXY_LOG
    return PROXY_LOG


# ---------------------------------------------------------------------------
# CLI surfaces the dashboard did not expose
# ---------------------------------------------------------------------------
def _venv_py() -> Path:
    return ATLAS_ROOT / ".venv" / ("Scripts" if os.name == "nt" else "bin") / \
        ("python.exe" if os.name == "nt" else "python")


def run_cli(*args: str, timeout: float = 300.0) -> dict[str, Any]:
    """Run an atlas CLI subcommand and hand back its transcript.

    Fixed argv, never a shell string. Used for the read-only diagnostics the
    dashboard shows verbatim (doctor), so there is no second implementation of
    the checks to drift out of sync with the CLI.
    """
    script = ATLAS_ROOT / "atlas" / "bin" / "atlas"
    py = _venv_py()
    cmd = [str(py) if py.exists() else sys.executable, str(script), *args]
    rc, out = _run(cmd, timeout=timeout)
    return {"ok": rc == 0, "code": rc, "output": out, "argv": args}


def doctor() -> dict[str, Any]:
    """`atlas doctor` — the CLI's own checks, verbatim."""
    return run_cli("doctor", timeout=60)


def update_available() -> dict[str, Any]:
    """What `atlas update` would do, without doing it.

    Reads the same updater module the CLI calls, so npm vs github detection and
    the version comparison have one implementation.
    """
    d = str(_harness_dir())
    if d not in sys.path:
        sys.path.insert(0, d)
    try:
        from updater import current_version, detect_method  # noqa: WPS433
        method = detect_method(ATLAS_ROOT)
        current = current_version(ATLAS_ROOT)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    res = check_updates()
    return {"ok": True, "method": method, "current": current,
            "available": res.get("available", False),
            "behind": res.get("behind", 0), "detail": res.get("detail", "")}


def apply_update() -> dict[str, Any]:
    """Run `atlas update`. Data-preserving by the updater's own contract.

    Never restarts the proxy — the updater deliberately leaves that to the
    operator, and so does this.
    """
    result = run_cli("update", timeout=900)
    _reset_version_cache()
    return result


def change_port(new_port: int) -> dict[str, Any]:
    """Set DASHBOARD_PORT in .env, exactly as the CLI's change-port does.

    Writes only that one key; every other line in .env is preserved verbatim.
    Takes effect on the next dashboard restart, which the caller can then issue
    through the existing unit action.
    """
    from ..config import ENV_FILE
    if not (1 <= int(new_port) <= 65535):
        return {"ok": False, "error": "port must be between 1 and 65535"}
    if not ENV_FILE.exists():
        return {"ok": False, "error": f"{ENV_FILE} does not exist"}
    lines = ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    out, seen = [], False
    for line in lines:
        m = re.match(r"^\s*DASHBOARD_PORT\s*=", line)
        if m:
            out.append(f"DASHBOARD_PORT={int(new_port)}")
            seen = True
        else:
            out.append(line)
    if not seen:
        out.append(f"DASHBOARD_PORT={int(new_port)}")
    # Atomic tmp+replace with 0600 from the start (same rule as
    # config_service.write_env): no truncated .env, no chmod-after window.
    fd, tmp = tempfile.mkstemp(dir=str(ENV_FILE.parent),
                               prefix=f".{ENV_FILE.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, ENV_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # Keep ports_state.json in lockstep with .env (the CLI change-port
    # path already did; this one silently desynced).
    try:
        from ..ports_state import sync_ports_state
        sync_ports_state(dashboard=int(new_port))
    except Exception:
        pass  # .env remains authoritative; state is a mirror
    return {"ok": True, "port": int(new_port),
            "note": "Applied on next dashboard restart."}
