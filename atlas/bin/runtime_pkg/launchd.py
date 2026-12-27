"""Launchd runtime (macOS LaunchAgent)."""

from .base import *
from .base import ServiceSpec, TailLogsMixin, _run_quiet, data_dir_override, env_file_path, proxy_service_spec


# ---- launchd (macOS) ------------------------------------------------------
# Native supervisor: a per-user LaunchAgent plist in ~/Library/LaunchAgents.
# RunAtLoad + KeepAlive means the proxy starts at login and is restarted by the
# OS if it dies — "survives reboot" for free. No admin required.
class LaunchdRuntime(TailLogsMixin):
    DOMAIN = "gui"  # per-user GUI domain
    LABEL = "com.atlas.proxy"

    def __init__(self, env: RuntimeEnv, repo_root: Path, service_name: str,
                 venv_py: Path, log_file: Path,
                 spec: ServiceSpec | None = None) -> None:
        self.env = env
        self.repo_root = repo_root
        self.service_name = service_name
        self.venv_py = venv_py
        self.spec = spec or proxy_service_spec(repo_root, venv_py, service_name, log_file=log_file)
        self.log_file = self.spec.log_file or log_file
        self.label = self.spec.launchd_label
        self.info = RuntimeInfo(
            mode="launchd", label="launchd (LaunchAgent)",
            session=self.label, pid=None,
        )

    # _agent_domain returns "gui/<uid>" used by bootstrap/bootout on macOS 10.10+
    def _domain(self) -> str:
        try:
            uid = str(os.getuid())
        except AttributeError:
            uid = "0"
        return f"gui/{uid}"

    def _plist_path(self) -> Path:
        return Path.home() / "Library" / "LaunchAgents" / f"{self.label}.plist"

    def _plist(self) -> str:
        # XML-escape EVERY interpolated value: plist is XML, and a path
        # containing &, < or > (e.g. "Tom & Jerry" in a home dir) used to
        # produce a malformed plist that launchd silently refused.
        from xml.sax.saxutils import escape as _xml_escape
        esc = lambda v: _xml_escape(str(v))  # noqa: E731
        env_vars = dict(self.spec.env)
        if self.spec.env_file is not None:  # proxy spec
            env_vars = {"PYTHONDONTWRITEBYTECODE": "1", **env_vars}
        override = data_dir_override()
        if override and self.spec.env_file is not None:
            # npm: launchd does not inherit the shim environment either.
            env_vars["ATLAS_DATA_DIR"] = override
            env_vars["ATLAS_ENV_FILE"] = str(env_file_path(self.repo_root))
        # launchd cannot read EnvironmentFile — inject the selected port
        # explicitly or a custom `atlas ports` choice binds 8788.
        if self.spec.env_file_port_key:
            from .base import env_file_port
            _lp = env_file_port(self.repo_root, self.spec.env_file_port_key)
            if _lp is not None:
                env_vars[self.spec.env_file_port_key] = str(_lp)
        env_block = "".join(
            f"    <key>{esc(k)}</key>\n    <string>{esc(v)}</string>\n"
            for k, v in env_vars.items()
        )
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f'  <key>Label</key>\n  <string>{esc(self.label)}</string>\n'
            f'  <key>ProgramArguments</key>\n  <array>\n'
            "".join(f'    <string>{esc(a)}</string>\n' for a in self.spec.argv)
            + '  </array>\n'
            f'  <key>WorkingDirectory</key>\n  <string>{esc(self.spec.cwd)}</string>\n'
            '  <key>EnvironmentVariables</key>\n  <dict>\n'
            f'{env_block}'
            '  </dict>\n'
            '  <key>RunAtLoad</key>\n  <true/>\n'
            '  <key>KeepAlive</key>\n  <true/>\n'
            f'  <key>StandardOutPath</key>\n  <string>{esc(self.log_file)}</string>\n'
            f'  <key>StandardErrorPath</key>\n  <string>{esc(self.log_file)}</string>\n'
            '</dict></plist>\n'
        )

    def install(self) -> tuple[bool, str]:
        # Idempotent: install_runtime can call install() more than once across
        # the wizard + verify passes. macOS treats a re-bootstrap as an error
        # ("already loaded"), so guard it here.
        r = _run_quiet(["launchctl", "print", f"{self._domain()}/{self.label}"], timeout=5.0)
        if r is not None and r.returncode == 0:
            return True, f"already loaded ({self.label})"
        plist = self._plist_path()
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(self._plist())
        # (Re)load. macOS 10.15+: bootstrap gui/<uid> <plist>; older: launchctl
        # load -w. Try bootstrap first, fall back to load.
        r = _run_quiet(["launchctl", "bootstrap", self._domain(), str(plist)], timeout=10.0)
        if r is None or r.returncode != 0:
            r = _run_quiet(["launchctl", "load", "-w", str(plist)], timeout=10.0)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else "launchctl bootstrap/load failed")
        return True, f"LaunchAgent installed ({plist.name})"

    def start(self) -> tuple[bool, str]:
        # kickstart -k forces a (re)start of the job.
        r = _run_quiet(["launchctl", "kickstart", "-k", f"{self._domain()}/{self.label}"], timeout=10.0)
        if r is None or r.returncode != 0:
            # Fallback: unload+load (effectively a restart)
            _run_quiet(["launchctl", "unload", str(self._plist_path())], timeout=5.0)
            r = _run_quiet(["launchctl", "load", str(self._plist_path())], timeout=10.0)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else "launchctl start failed")
        return True, f"started via launchd ({self.label})"

    def stop(self) -> tuple[bool, str]:
        r = _run_quiet(["launchctl", "bootout", f"{self._domain()}/{self.label}"], timeout=10.0)
        if r is None or r.returncode != 0:
            # Older invocation
            r = _run_quiet(["launchctl", "unload", str(self._plist_path())], timeout=10.0)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else "launchctl stop failed")
        return True, f"stopped via launchd ({self.label})"

    def status(self) -> tuple[bool, str]:
        r = _run_quiet(["launchctl", "print", f"{self._domain()}/{self.label}"], timeout=10.0)
        if r is None:
            return False, "launchctl unavailable"
        if r.returncode != 0:
            return False, "not loaded"
        return True, "loaded (at login + KeepAlive)"

    # logs(): TailLogsMixin (plain log-file tail)

    def cleanup(self) -> None:
        """Best-effort: unload + remove the plist. Never raises."""
        try:
            self.stop()
        except Exception:
            pass
        try:
            self._plist_path().unlink(missing_ok=True)
        except OSError:
            pass

    def env_summary(self) -> dict:
        return {"mode": "launchd", "label": self.label, "plist": str(self._plist_path())}


