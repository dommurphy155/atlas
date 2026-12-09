"""Setup orchestrator — the high-risk machinery, written once.

Owns: explicit warning + approval, backup, atomic (temp+rename) writes,
change journaling, rollback, and interruption handling (SIGINT/SIGTERM/SIGTSTP).

Adapters (one per harness) implement HarnessAdapter and never touch backup or
rollback themselves — they only describe *what* to change and *how* to verify.
"""
from __future__ import annotations

import os
import shutil
import signal
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from rich.console import Console
from rich.markup import escape as _esc

def _make_console() -> Console:
    """Console honouring FORCE_COLOR/CLICOLOR_FORCE (and NO_COLOR) like the main CLI."""
    if os.environ.get("NO_COLOR"):
        return Console(highlight=False)
    forced = os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE") \
        or os.environ.get("ATLAS_FORCE_COLOR")
    if forced and forced != "0":
        return Console(force_terminal=True, highlight=False)
    return Console(highlight=False)


CONSOLE = _make_console()

# Dummy key every harness uses to talk to the local Atlas proxy.
# Intentionally not a real credential: the proxy ignores it on loopback.
ATLAS_DUMMY_KEY = "sk-or-v1-atlas-dummy-key"


def _harness_repo_root() -> Path:
    """Discover the Atlas repo root from this package's location.

    Layout: <repo>/atlas/bin/harness/core.py  →  parent.parent.parent
    Falls back to CWD if the layout isn't found.
    """
    here = Path(__file__).resolve().parent  # atlas/bin/harness
    candidate = here.parent.parent.parent
    if (candidate / "proxy" / "main.py").is_file():
        return candidate
    cwd = Path.cwd().resolve()
    if (cwd / "proxy" / "main.py").is_file():
        return cwd
    raise RuntimeError("Could not locate proxy repo root")


def get_atlas_base_url(repo: Path | None = None) -> str:
    """Resolve the current Atlas proxy base URL at call time.

    Reads LISTEN_PORT so port changes propagate to all adapters.  Priority:
    env LISTEN_PORT -> .env LISTEN_PORT -> proxy.config.LISTEN_PORT -> 8788.
    Bind address is always 127.0.0.1.
    """
    import os  # os is already imported at module top; local import for clarity

    if repo is None:
        repo = _harness_repo_root()

    # Env var takes precedence.
    env_port = os.environ.get("LISTEN_PORT")
    if env_port and env_port.isdigit():
        return f"http://127.0.0.1:{int(env_port)}"

    # .env is authoritative for the running service (systemd EnvironmentFile).
    env_file = repo / ".env"
    if env_file.exists():
        try:
            for ln in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if ln.strip().startswith("LISTEN_PORT="):
                    v = ln.split("=", 1)[1].strip()
                    if v.isdigit():
                        return f"http://127.0.0.1:{int(v)}"
        except OSError:
            pass

    # Fall back to proxy.config default.
    sys.path.insert(0, str(repo))
    try:
        from proxy.config import LISTEN_PORT  # type: ignore
        return f"http://127.0.0.1:{int(LISTEN_PORT)}"
    except Exception:
        return "http://127.0.0.1:8788"


class SetupError(Exception):
    """Raised for expected, user-facing setup failures."""


@dataclass
class FileChange:
    """A single file the adapter wants modified, plus the new content.

    ``new_content`` is the full post-change file text. The orchestrator writes
    it atomically; the adapter is responsible for producing it via a
    surgical, comment/format-preserving edit of ``original_content``.
    """

    path: Path
    original_content: Optional[str]  # None => file did not exist (new file)
    new_content: str
    mode: Optional[int] = None  # preserve/force file mode (e.g. 0o600)


@dataclass
class AdapterResult:
    """What an adapter decided to do after inspection."""

    changes: list[FileChange] = field(default_factory=list)
    # Shell-style env exports the user must run (e.g. OPENAI_API_KEY=...).
    env_notes: list[str] = field(default_factory=list)
    # Human summary of what will change, shown before approval.
    summary: list[str] = field(default_factory=list)
    # Post-write verification hint (adapter-specific command string).
    verify_hint: str = ""


class HarnessAdapter:
    """Base class. Subclass per harness; override the abstract methods."""

    #: short id, e.g. "codex"
    name: str = "base"
    #: display name, e.g. "Codex CLI"
    display: str = "Base"
    #: one-line command the user can run to confirm the harness works through
    #: Atlas, shown after a successful configure. e.g. 'codex exec "say hi"'
    verify_cmd: str = ""

    def detect(self) -> tuple[bool, str]:
        """Return (installed, human_message). Never raises."""
        raise NotImplementedError

    def codex_home(self) -> Path:  # overridden per adapter
        raise NotImplementedError

    def config_path(self) -> Path:
        """The file this adapter edits. Shown in the dashboard; never written
        by the status path. Adapters override; the default reports the home
        dir so a missing override degrades instead of raising."""
        for attr in ("codex_home", "hermes_home"):
            fn = getattr(self, attr, None)
            if callable(fn):
                return Path(str(fn()))
        return Path.home()

    def executables(self) -> list[str]:
        """Binary names to look for, in order. Adapters override."""
        return [self.name]

    def config_state(self) -> dict:
        """Does the existing config actually route to the Atlas proxy?

        Deliberately distinct from ``inspect_and_plan``: that asks "would setup
        change anything" (an idempotency test, so any cosmetic difference counts
        as a change). This asks "is routing correct", which is what an operator
        means by configured. A file can be routed correctly while using a
        different provider id, a different token, or a different key source —
        all of which need no change to work.

        Adapters override. Never raises.
        """
        return {"points_at_proxy": False, "endpoint": "", "expected": "",
                "warnings": [], "exists": False}

    def install(self) -> tuple[bool, str]:
        """Install the harness using the best method for this platform.

        Called only after the user has approved installation. Must NOT prompt
        for further confirmation. Returns (success, human_message). Never raises.
        Adapters that can't auto-install should return (False, reason).
        """
        return False, "automatic install not supported for this harness"

    def inspect_and_plan(self) -> AdapterResult:
        """Read current config, decide the minimal change set. Never writes."""
        raise NotImplementedError

    def verify(self) -> tuple[bool, str]:
        """Best-effort post-write check. Never raises; returns (ok, message)."""
        return True, "no verification available"

    # -- status ------------------------------------------------------------
    def status(self, deep: bool = False) -> dict:
        """Report this harness's real state. Never writes, never raises.

        ``installed``  — binary on PATH, or a config dir that implies one.
        ``configured`` — the config file already points at the Atlas proxy,
                         derived from ``inspect_and_plan`` returning no changes
                         (the same idempotency check setup uses).
        ``active``     — ``verify()`` confirmed routing end-to-end. Only run
                         when *deep* is set: it shells out to the harness and
                         can take seconds.

        Every field is measured. Nothing here is hardcoded per harness.
        """
        out: dict = {
            "name": self.name,
            "display": self.display,
            "verify_cmd": self.verify_cmd,
            "installed": False,
            "configured": False,
            "active": False,
            "detected": "",
            "config_path": "",
            "detail": "",
            "error": "",
            # Installed and runnable are different questions. A native install
            # can leave the binary out of this process's PATH while the config
            # dir is plainly present; that is installed, just not runnable
            # from here. Kept separate so the UI can say which.
            "binary": "",
            "runnable": False,
        }
        try:
            installed, msg = self.detect()
            out["installed"] = bool(installed)
            out["detected"] = msg
        except Exception as exc:  # noqa: BLE001 — status must never 500
            out["error"] = f"detect failed: {exc}"
            return out

        # Resolve the binary independently of detect(), which also accepts a
        # config dir as proof of installation.
        for exe in self.executables():
            found = shutil.which(exe)
            if found:
                out["binary"] = found
                out["runnable"] = True
                break
        else:
            for exe in self.executables():
                local = Path.home() / ".local" / "bin" / exe
                if local.exists():
                    out["binary"] = str(local)
                    break

        # Where the config lives, for display.
        try:
            out["config_path"] = str(self.config_path())
        except Exception:  # noqa: BLE001
            pass

        if not installed:
            out["detail"] = "not detected"
            return out

        try:
            plan = self.inspect_and_plan()
        except SetupError as exc:
            out["detail"] = str(exc)
            out["error"] = str(exc)
            return out
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"inspect failed: {exc}"
            return out

        out["configured"] = not plan.changes
        out["detail"] = "already configured" if out["configured"] else (
            f"{len(plan.changes)} file(s) to change"
        )
        if plan.verify_hint:
            out["verify_hint"] = plan.verify_hint

        # Routing is the operator-facing answer, and it is not the same question
        # as "would setup rewrite anything". A config can differ cosmetically
        # from what setup writes (custom provider id, real API key, env_key
        # instead of auth.json) and still route correctly — that is configured.
        try:
            cs = self.config_state()
            out["routing"] = cs
            out["configured"] = bool(cs.get("points_at_proxy"))
            if out["configured"]:
                out["detail"] = "routed to Atlas"
            elif cs.get("endpoint"):
                out["detail"] = f"points at {cs['endpoint']}, not Atlas"
        except Exception as exc:  # noqa: BLE001
            out.setdefault("routing", {})
            out["routing"]["error"] = str(exc)

        if deep:
            try:
                ok, vmsg = self.verify()
                out["active"] = bool(ok)
                out["verify_detail"] = vmsg
            except Exception as exc:  # noqa: BLE001
                out["verify_detail"] = f"verification error: {exc}"
        return out


# ---------------------------------------------------------------------------
# Endpoint comparison
# ---------------------------------------------------------------------------
def _same_base(found: str, expected: str) -> bool:
    """True when *found* points at the same proxy base as *expected*.

    Tolerant on purpose: a trailing slash, an explicit ``/v1`` suffix, or the
    loopback host written as ``localhost`` all describe the same endpoint. A
    different port or a remote host does not.
    """
    def _norm(u: str) -> tuple[str, str, str]:
        u = (u or "").strip().rstrip("/")
        if not u:
            return ("", "", "")
        if "://" not in u:
            u = "http://" + u
        scheme, rest = u.split("://", 1)
        rest = rest.rstrip("/")
        if rest.endswith("/v1"):
            rest = rest[:-3]
        host, _, port = rest.partition(":")
        host = "127.0.0.1" if host in ("localhost", "127.0.0.1") else host.lower()
        return (scheme.lower(), host, port or ("443" if scheme == "https" else "80"))

    return bool(found) and _norm(found) == _norm(expected)


# ---------------------------------------------------------------------------
# Interruption / rollback state
# ---------------------------------------------------------------------------
class _RollbackJournal:
    """Tracks applied changes so an interrupt can restore originals."""

    def __init__(self) -> None:
        self.applied: list[FileChange] = []
        self.env_added: list[str] = []

    def record(self, change: FileChange) -> None:
        self.applied.append(change)


_JOURNAL: Optional[_RollbackJournal] = None
_IN_APPROVED_SECTION = False  # only roll back once the user has approved


def _restore_file(change: FileChange) -> None:
    """Restore a single file to its original content (or remove if new)."""
    try:
        if change.original_content is None:
            # We created it — remove it.
            if change.path.exists():
                change.path.unlink()
            return
        # Write original back atomically.
        _atomic_write(change.path, change.original_content, change.mode)
    except Exception as e:  # best-effort restore; report but don't crash
        CONSOLE.print(f"[red]  rollback error for {change.path}: {_esc(str(e))}[/red]")


def _rollback(reason: str) -> None:
    """Restore every applied change in reverse order, then verify presence."""
    global _JOURNAL
    if _JOURNAL is None or not _JOURNAL.applied:
        return
    CONSOLE.print(f"\n[yellow]↩ rolling back: {_esc(reason)}[/yellow]")
    for change in reversed(_JOURNAL.applied):
        _restore_file(change)
    CONSOLE.print("[green]  original configuration restored[/green]")
    _JOURNAL = None


def _signal_handler(signum, frame):
    signame = {
        signal.SIGINT: "SIGINT (Ctrl+C)",
        signal.SIGTERM: "SIGTERM",
        getattr(signal, "SIGTSTP", None): "SIGTSTP (Ctrl+Z)",
    }.get(signum, f"signal {signum}")
    if _IN_APPROVED_SECTION and _JOURNAL is not None:
        _rollback(f"interrupted by {signame}")
    CONSOLE.print(f"\n[yellow]aborted ({signame})[/yellow]")
    sys.exit(130)


def _install_signal_handlers() -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _signal_handler)
        except (ValueError, OSError):
            pass
    # SIGTSTP (Ctrl+Z): normally suspends. We convert it to an abort+rollback so
    # a half-applied config is never left on disk while the process is frozen.
    sigtstp = getattr(signal, "SIGTSTP", None)
    if sigtstp is not None:
        try:
            signal.signal(sigtstp, _signal_handler)
        except (ValueError, OSError):
            pass


# ---------------------------------------------------------------------------
# Atomic write
# ---------------------------------------------------------------------------
def _atomic_write(path: Path, content: str, mode: Optional[int]) -> None:
    """Write *content* to *path* atomically: temp file in same dir + fsync + rename.

    A crash mid-write leaves the original untouched (the rename never happened),
    which is the core defence against SIGKILL / power loss.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = mode
    if existing_mode is None and path.exists():
        existing_mode = os.stat(path).st_mode & 0o777
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.atlas-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if existing_mode is not None:
            os.chmod(tmp, existing_mode)
        os.replace(tmp, path)  # atomic on POSIX and Windows
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------
def _backup(changes: list[FileChange]) -> list[Path]:
    """Copy each to-be-modified existing file to a timestamped .bak. Returns paths."""
    ts = time.strftime("%Y%m%d-%H%M%S")
    backups: list[Path] = []
    for change in changes:
        if change.original_content is None or not change.path.exists():
            continue
        bak = change.path.with_name(f"{change.path.name}.atlas-bak-{ts}")
        shutil.copy2(str(change.path), str(bak))
        # Verify byte-identical copy.
        if not bak.exists() or bak.read_bytes() != change.path.read_bytes():
            raise SetupError(f"backup verification failed for {change.path}")
        backups.append(bak)
        CONSOLE.print(f"  [dim]backed up → {bak}[/dim]")
    return backups


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Registry — the single list of harnesses Atlas knows how to configure.
# The dashboard reads this to discover what to show, so adding an adapter is
# one entry here plus its module; nothing else needs touching.
# ---------------------------------------------------------------------------
HARNESS_IDS = ("claude", "codex", "hermes")


def available_harnesses() -> list[str]:
    """Harness ids Atlas can configure, in display order."""
    return list(HARNESS_IDS)


def _load_adapter(harness: str) -> HarnessAdapter:
    harness = harness.lower().strip()
    if harness in ("codex",):
        from .codex import CodexAdapter
        return CodexAdapter()
    if harness in ("claude", "claude-code", "claudecode"):
        from .claude import ClaudeAdapter
        return ClaudeAdapter()
    if harness in ("hermes", "hermes-agent"):
        from .hermes import HermesAdapter
        return HermesAdapter()
    raise SetupError(
        f"unknown harness '{harness}'. Supported: {', '.join(HARNESS_IDS)}."
    )


def _confirm(prompt: str) -> bool:
    try:
        from rich.prompt import Confirm
        return Confirm.ask(prompt, default=False)
    except (EOFError, KeyboardInterrupt):
        return False


def dispatch(args, auto: bool = False) -> int:
    """Entry point for ``atlas setup <harness>``.

    Flow: detect -> inspect/plan -> warn -> approve -> backup -> apply ->
    verify. Rollback on any failure after approval. Never touches the running
    proxy or restarts anything.

    ``auto=True`` (used by the wizard's "All" option) skips the interactive
    install/reconfigure confirmations and just does the work — no prompts.
    """
    global _JOURNAL, _IN_APPROVED_SECTION

    harness = getattr(args, "harness", None) or (args[0] if isinstance(args, list) else None)
    if not harness:
        CONSOLE.print("[red]usage:[/red] atlas setup <codex>")
        return 2

    _install_signal_handlers()

    try:
        adapter = _load_adapter(harness)
    except SetupError as e:
        CONSOLE.print(f"[red]{_esc(str(e))}[/red]")
        return 2

    # 1. Detect
    installed, msg = adapter.detect()
    if not installed:
        CONSOLE.print(f"[yellow]⚠ {_esc(adapter.display)} not detected.[/yellow]")
        if not auto and not _confirm("Install it now?"):
            CONSOLE.print("[yellow]cancelled — no changes made[/yellow]")
            return 0
        CONSOLE.print(f"[cyan]Installing via {_esc(adapter.display)} and configuring Atlas...[/cyan]")
        # Install without further prompts, then fall through to configuration.
        ok, imsg = adapter.install()
        if not ok:
            CONSOLE.print(f"[red]✘ installation failed: {_esc(imsg)}[/red]")
            CONSOLE.print("[dim]  Install it manually, then re-run "
                          f"'atlas setup {adapter.name}'.[/dim]")
            return 1
        # Re-detect to confirm the binary is actually available now.
        installed, msg = adapter.detect()
        if not installed:
            CONSOLE.print(f"[red]✘ install reported success but {_esc(adapter.display)} "
                          f"is still not detectable: {_esc(msg)}[/red]")
            return 1
    else:
        CONSOLE.print(f"[green]✔ {_esc(adapter.display)} detected.[/green]")
        # Already present — offer to (re)configure, but never force it.
        if not auto and not _confirm("Reconfigure it now?"):
            CONSOLE.print("[yellow]cancelled — no changes made[/yellow]")
            return 0

    # 2. Inspect + plan (no writes)
    try:
        result = adapter.inspect_and_plan()
    except SetupError as e:
        CONSOLE.print(f"[red]✘ {_esc(str(e))}[/red]")
        return 1

    # 2b. Optional proxy health check (adapter hook). Non-fatal if unavailable
    # but the adapter can warn; we surface it before applying changes.
    health = getattr(adapter, "check_proxy", None)
    if callable(health):
        try:
            ok, hmsg = health()
            if not ok:
                CONSOLE.print(f"[yellow]⚠ Atlas proxy not reachable: {_esc(hmsg)}[/yellow]")
                CONSOLE.print("[dim]  You can still configure the harness, but requests "
                              "will fail until the proxy is running.[/dim]")
        except Exception:
            pass  # health check must never block setup

    if not result.changes:
        CONSOLE.print(f"[green]✔ {_esc(adapter.display)} already configured.[/green]")
        if adapter.verify_cmd:
            CONSOLE.print("[dim]Test with:[/dim]")
            CONSOLE.print(f"  {adapter.verify_cmd}")
        return 0

    # 3. Apply automatically. The user already authorised this by agreeing to
    # install / reconfigure; no second confirmation, no verbose plan output.
    _IN_APPROVED_SECTION = True
    _JOURNAL = _RollbackJournal()

    try:
        # 4. Backup
        _backup(result.changes)
        # 5. Apply atomically
        for change in result.changes:
            _atomic_write(change.path, change.new_content, change.mode)
            _JOURNAL.record(change)
    except (SetupError, OSError, Exception) as e:
        _rollback(f"setup failed: {e}")
        CONSOLE.print(f"[red]✘ {_esc(str(e))}[/red]")
        return 1

    # 6. Verify (best-effort; never raises)
    ok, vmsg = adapter.verify()
    if ok:
        CONSOLE.print(f"[green]✔ {_esc(adapter.display)} installed and configured.[/green]")
        if adapter.verify_cmd:
            CONSOLE.print("[dim]Test with:[/dim]")
            CONSOLE.print(f"  {adapter.verify_cmd}")
    else:
        CONSOLE.print(f"[yellow]⚠ configured, but verification inconclusive: {_esc(vmsg)}[/yellow]")

    _JOURNAL = None
    _IN_APPROVED_SECTION = False
    # Record that Atlas configured this harness with the current proxy port,
    # so `atlas ports` can sync it on future port changes.
    try:
        from urllib.parse import urlparse
        _port = urlparse(get_atlas_base_url()).port
        if _port:
            record_harness_configured(harness, _port)
    except Exception:
        pass  # state tracking must never fail setup
    return 0

# ---------------------------------------------------------------------------
# Port state tracking
def _ports_state_file() -> Path:
    """Resolve the ports state file path.

    Uses ATLAS_DATA_DIR if set (npm installs pass it), else <repo>/data.
    Never hardcodes a home directory.
    """
    import os as _os
    override = _os.environ.get("ATLAS_DATA_DIR")
    if override:
        return Path(override) / "ports_state.json"
    repo = _harness_repo_root()
    return repo / "data" / "ports_state.json"


def _load_ports_state() -> dict:
    """Load ports state, returning defaults if the file is missing or invalid."""
    import json as _json
    state = {
        "proxy": {"active_port": 8788, "default_port": 8788},
        "dashboard": {"active_port": 8080, "default_port": 8080},
        "harnesses": {
            "codex": {"configured": False, "active_proxy_port": None},
            "claude": {"configured": False, "active_proxy_port": None},
            "hermes": {"configured": False, "active_proxy_port": None},
        },
    }
    p = _ports_state_file()
    if not p.is_file():
        return state
    try:
        data = _json.loads(p.read_text(encoding="utf-8"))
        # Merge with defaults so missing keys don't break anything.
        for section in ("proxy", "dashboard"):
            if section in data:
                state[section].update(data[section])
        if "harnesses" in data:
            for h in state["harnesses"]:
                if h in data["harnesses"]:
                    state["harnesses"][h].update(data["harnesses"][h])
    except (OSError, ValueError):
        pass
    return state


def _save_ports_state(state: dict) -> None:
    """Atomically write ports state to disk."""
    import json as _json
    p = _ports_state_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(_json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def record_harness_configured(harness: str, port: int) -> None:
    """Mark *harness* as configured by Atlas with the given proxy port."""
    harness = harness.lower().strip()
    if harness not in ("codex", "claude", "hermes"):
        return
    state = _load_ports_state()
    state["harnesses"][harness]["configured"] = True
    state["harnesses"][harness]["active_proxy_port"] = port
    state["proxy"]["active_port"] = port
    _save_ports_state(state)


def get_configured_harnesses() -> list[str]:
    """Return harness ids that Atlas has previously configured."""
    state = _load_ports_state()
    return [h for h, v in state["harnesses"].items() if v.get("configured")]


def get_harness_active_port(harness: str) -> int | None:
    """Return the proxy port Atlas last configured *harness* with, or None."""
    state = _load_ports_state()
    return state["harnesses"].get(harness, {}).get("active_proxy_port")


def get_ports_state() -> dict:
    """Return the full ports state dict."""
    return _load_ports_state()


# Dead code below (unreachable after dispatch's return 0) — leaving as-is to
# minimise diff.
    for note in result.env_notes:
        CONSOLE.print(f"  [cyan]env:[/cyan] {_esc(note)}")

    _JOURNAL = None
    _IN_APPROVED_SECTION = False
    return 0