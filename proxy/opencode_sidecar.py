"""Supervise the OpenCode Zen Bun relay as a child of the proxy process.

Why a sidecar instead of a separate service: the Zen free-tier gate
accepts Bun's fetch transport (the OpenCode CLI is a Bun binary) and
rejects Python httpx, so Atlas (Python) cannot speak to Zen directly.
The relay therefore has to remain a Bun process — but it no longer
needs to be a separately managed systemd unit. When the active
provider is opencode, the proxy spawns `bun run relay/opencode_relay.ts`
itself, restarts it if it dies, and terminates it on shutdown: one
service (`atlas-proxy`) is the only thing an operator starts. The
systemd unit needs no change — its main process (the proxy) is the
supervisor that launches Bun.

Packaging: a recipient needs no separate Bun install. The sidecar
prefers a bundled binary at `relay/bin/bun`, then `$ATLAS_BUN_BIN`,
then PATH / `~/.bun/bin/bun`; if none exists it downloads the
official Bun release for the platform/arch into `relay/bin/` on
first use (install.sh fetches it eagerly at install time). The
bundled binary is platform-specific and gitignored.

If a relay is already listening on the configured port (e.g. the old
standalone `atlas-opencode-relay.service` during migration), it is
adopted — not spawned, and never terminated by us. If the adopted
relay later disappears, the monitor spawns our own.

The relay can still be run standalone for debugging:
    bun run relay/opencode_relay.ts
"""

from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from .logger import get_logger

log = get_logger(__name__)


def _relay_endpoint() -> tuple[str, int] | None:
    """(host, port) of the configured opencode upstream, loopback only."""
    try:
        from .config import get_provider_config

        base = get_provider_config().base_url or ""
        parsed = urlparse(base)
        host = parsed.hostname or ""
        port = parsed.port or 8790
    except Exception:
        host, port = "127.0.0.1", 8790
    if host not in ("127.0.0.1", "localhost", "::1"):
        return None
    return host, port


def _bundled_bun() -> Path:
    name = "bun.exe" if sys.platform == "win32" else "bun"
    return Path(__file__).resolve().parent.parent / "relay" / "bin" / name


def _find_bun() -> str | None:
    """Existing bun binary, in preference order: $ATLAS_BUN_BIN, bundled, PATH, ~/.bun."""
    env_bun = os.environ.get("ATLAS_BUN_BIN", "").strip()
    if env_bun and Path(env_bun).exists():
        return env_bun
    bundled = _bundled_bun()
    if bundled.exists():
        return str(bundled)
    found = shutil.which("bun")
    if found:
        return found
    candidate = Path.home() / ".bun" / "bin" / ("bun.exe" if sys.platform == "win32" else "bun")
    return str(candidate) if candidate.exists() else None


_BUN_LOCK = threading.Lock()


def _download_bundled_bun() -> Path | None:
    """Download the official Bun release for this platform/arch into relay/bin/."""
    os_name = {"linux": "linux", "darwin": "darwin", "win32": "windows"}.get(sys.platform)
    arch = {
        "x86_64": "x64",
        "amd64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(platform.machine().lower())
    if not os_name or not arch:
        log.error(
            "cannot auto-download Bun for platform %s/%s — install Bun manually (https://bun.sh) or set ATLAS_BUN_BIN",
            sys.platform,
            platform.machine(),
        )
        return None
    asset = f"bun-{os_name}-{arch}.zip"
    url = f"https://github.com/oven-sh/bun/releases/latest/download/{asset}"
    dest = _bundled_bun()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest.parent / f".bun-download-{os.getpid()}.zip"
    tmp_bin = dest.parent / f".bun-{os.getpid()}.tmp"
    log.info("no Bun found — downloading %s from %s (one-time)", asset, url)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=180) as resp, open(tmp_zip, "wb") as f:
            shutil.copyfileobj(resp, f, length=1 << 20)
        with zipfile.ZipFile(tmp_zip) as zf:
            entry = next(
                (
                    n
                    for n in zf.namelist()
                    if n.rstrip("/").split("/")[-1] in ("bun", "bun.exe")
                    and not n.endswith(".sig")
                ),
                None,
            )
            if entry is None:
                raise RuntimeError(f"{asset} contains no bun executable")
            with zf.open(entry) as src, open(tmp_bin, "wb") as out:
                shutil.copyfileobj(src, out, length=1 << 20)
        if sys.platform != "win32":
            os.chmod(tmp_bin, 0o755)
        tmp_bin.replace(dest)
    except (urllib.error.URLError, OSError, zipfile.BadZipFile, RuntimeError) as e:
        log.error(
            "Bun download failed (%s) — install Bun manually (https://bun.sh) or set ATLAS_BUN_BIN",
            e,
        )
        return None
    finally:
        for p in (tmp_zip, tmp_bin):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    log.info("bundled Bun installed at %s", dest)
    return dest


def ensure_bun() -> str | None:
    """Return a usable bun path, downloading the bundled copy if none exists.

    Used by the sidecar at spawn time and by install.sh at install time.
    Never raises.
    """
    found = _find_bun()
    if found:
        return found
    with _BUN_LOCK:
        found = _find_bun()
        if found:
            return found
        try:
            downloaded = _download_bundled_bun()
        except Exception as e:  # noqa: BLE001
            log.error("bundled Bun download failed: %s", e)
            return None
        return str(downloaded) if downloaded else None


def _relay_script() -> Path:
    return Path(__file__).resolve().parent.parent / "relay" / "opencode_relay.ts"


class OpenCodeRelaySidecar:
    """Owns (or adopts) the local Bun relay for the opencode provider."""

    def __init__(self) -> None:
        endpoint = _relay_endpoint()
        self._host, self._port = endpoint if endpoint else ("127.0.0.1", 8790)
        self._enabled = endpoint is not None
        self._proc: subprocess.Popen | None = None
        self._drain_thread: threading.Thread | None = None
        self._monitor_thread: threading.Thread | None = None
        self._stopping = threading.Event()

    # -- port probe ------------------------------------------------------
    def _port_open(self) -> bool:
        try:
            with socket.create_connection((self._host, self._port), timeout=0.5):
                return True
        except OSError:
            return False

    # -- spawning ----------------------------------------------------------
    def _spawn(self) -> bool:
        bun = ensure_bun()
        script = _relay_script()
        if not bun or not script.exists():
            log.error(
                "opencode relay unavailable: bun=%s script=%s (exists=%s) — "
                "install Bun (https://bun.sh) or set ATLAS_BUN_BIN",
                bun,
                script,
                script.exists(),
            )
            return False
        env = dict(os.environ)
        env["OPENCODE_RELAY_PORT"] = str(self._port)
        # Point the relay's persisted project-id dir at the proxy's
        # canonical data dir (unless the operator overrode it), so the
        # relay never falls back to a machine-specific default path.
        if not env.get("OPENCODE_RELAY_DATA"):
            try:
                from .config import DATA_DIR

                env["OPENCODE_RELAY_DATA"] = str(Path(DATA_DIR) / "opencode_data")
            except Exception:  # noqa: BLE001 — relay derives <repo>/data itself
                pass
        try:
            self._proc = subprocess.Popen(
                [bun, "run", str(script)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                cwd=str(script.parent.parent),
            )
        except Exception as e:  # noqa: BLE001 — sidecar must never crash the proxy
            log.error("failed to spawn opencode relay: %s", e)
            return False
        self._drain_thread = threading.Thread(
            target=self._drain_output, name="oc-relay-output", daemon=True
        )
        self._drain_thread.start()
        # Wait briefly for it to bind; bail out cleanly if it died (e.g.
        # port taken) — the drain thread logs the relay's own error.
        for _ in range(50):
            if self._port_open():
                log.info(
                    "opencode relay sidecar running (pid=%s, bun=%s) on %s:%d",
                    self._proc.pid,
                    bun,
                    self._host,
                    self._port,
                )
                return True
            if self._proc.poll() is not None:
                log.error(
                    "opencode relay sidecar exited early (rc=%s)",
                    self._proc.returncode,
                )
                self._proc = None
                return False
            self._stopping.wait(0.1)
        log.warning("opencode relay sidecar spawned but port %d not open yet", self._port)
        return True

    def _drain_output(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                # The relay logs one line per request; embedded in the
                # proxy journal that duplicates the proxy's own
                # SUCCESS/WARN request lines. Keep only failures
                # visible (as warnings); routine 200s and the startup
                # banner (already covered by the "sidecar running"
                # line) are debug-only.
                if "upstream=200" in line or "listening on http" in line:
                    log.debug("[oc-relay] %s", line)
                elif "upstream=4" in line or "upstream=5" in line:
                    log.warning("[oc-relay] %s", line)
                else:
                    log.info("[oc-relay] %s", line)
        except (OSError, ValueError):
            pass

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        """Spawn (or adopt) the relay and start the restart monitor."""
        if not self._enabled:
            log.info("opencode upstream is not the local relay — sidecar disabled")
            return
        if self._port_open():
            log.info(
                "opencode relay already listening on %s:%d (external) — adopting, not spawning",
                self._host,
                self._port,
            )
        else:
            self._spawn()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop, name="oc-relay-monitor", daemon=True
        )
        self._monitor_thread.start()

    def _monitor_loop(self) -> None:
        while not self._stopping.wait(2.0):
            try:
                if self._proc is not None and self._proc.poll() is None:
                    continue
                if self._port_open():
                    continue  # adopted external relay is serving
                if self._stopping.is_set():
                    break  # shutting down — don't respawn (or warn) on the way out
                self._proc = None
                log.warning("opencode relay not serving on %s:%d — (re)spawning sidecar", self._host, self._port)
                self._spawn()
            except Exception as e:  # noqa: BLE001
                log.error("opencode relay monitor error: %s", e)

    def stop(self) -> None:
        """Terminate the sidecar we spawned. An adopted external relay is left running."""
        self._stopping.set()
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            except Exception as e:  # noqa: BLE001
                log.warning("error stopping opencode relay sidecar: %s", e)
        log.info("opencode relay sidecar stopped")
