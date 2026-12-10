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
import threading as _threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from _console import make_console as _make_console  # shared factory (atlas/bin/_console.py)
from rich.markup import escape as _esc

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
    original_content: str | None  # None => file did not exist (new file)
    new_content: str
    mode: int | None = None  # preserve/force file mode (e.g. 0o600)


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

    def config_state(self) -> dict[str, Any]:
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

    def inspect_and_plan(self) -> AdapterResult:
        """Read current config, decide the minimal change set. Never writes."""
        raise NotImplementedError

    # -- shared scaffolding (Stage 6.6) ----------------------------------
    # The three adapters re-implemented the same detect/install/verify
    # scaffolding around genuinely divergent cores (config path/format +
    # patch function; codex's clobber guard + auth.json second change).
    # Defaults live here; adapters override the hooks (_binary_names via
    # executables(), _install_methods(), _verify_static(), _probe_verify()).

    def _version_probe(self, binary: str, timeout: float = 10.0) -> str:
        """Best-effort ``<binary> --version`` first line; never raises."""
        try:
            import subprocess
            r = subprocess.run([binary, "--version"], capture_output=True,
                               text=True, timeout=timeout)
            first = (r.stdout or r.stderr or "").strip().splitlines()
            return first[0] if first else ""
        except Exception:
            return "(version unknown)"

    def _which(self) -> str | None:
        """First executable found on PATH (executables() order)."""
        import shutil as _sh
        for name in self.executables():
            found = _sh.which(name)
            if found:
                return found
        return None

    def detect(self) -> tuple[bool, str]:  # noqa: F811 — default impl
        """Default detection: binary on PATH. Adapters with config-dir
        fallbacks (claude) override."""
        found = self._which()
        if found:
            ver = self._version_probe(found)
            return True, f"found {found} {ver}".strip()
        return False, (
            f"{self.executables()[0]} binary not found on PATH. "
            f"Install {self.display}, then re-run 'atlas setup {self.name}'."
        )

    def _install_methods(self) -> list[tuple[str, list[str]]]:
        """Ordered (label, argv) install candidates. Adapters override."""
        return []

    def install(self) -> tuple[bool, str]:  # noqa: F811 — default impl
        """Default install: run the first available _install_methods()
        candidate, then confirm the binary resolves."""
        import subprocess
        if self._which():
            return True, f"{self.name} already present on PATH"
        method = None
        for label, cmd in self._install_methods():
            # Availability was encoded by the adapter when building the
            # list (which() probes); first entry wins.
            method = (label, cmd)
            break
        if method is None:
            return False, (
                "no supported installer found. Install manually, then "
                f"re-run 'atlas setup {self.name}'."
            )
        label, cmd = method
        CONSOLE.print(f"  [dim]installing via {label}: {' '.join(cmd)}[/dim]")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        except FileNotFoundError:
            return False, f"{label} not found after selection"
        except subprocess.TimeoutExpired:
            return False, f"{label} timed out"
        except Exception as e:
            return False, f"{label} failed to run: {e}"
        if r.returncode != 0:
            lines = (r.stderr or r.stdout or "").strip().splitlines()
            tail = lines[-1] if lines else f"exit {r.returncode}"
            return False, f"{label} exited {r.returncode}: {tail}"
        if self._which():
            return True, "installed"
        native = Path.home() / ".local" / "bin" / self.name
        if native.exists():
            return True, "installed (in ~/.local/bin — open a new shell if not on PATH)"
        return False, (
            f"{label} reported success but '{self.name}' is not on PATH. "
            "Open a new shell or add the install dir to PATH."
        )

    def check_proxy(self) -> tuple[bool, str]:
        """Probe the Atlas proxy /health endpoint. Never raises.

        (Codex lacked this; dispatch compensated with getattr. It is on
        the base now — one implementation for all three harnesses.)
        """
        import urllib.request
        url = f"{get_atlas_base_url()}/health"
        try:
            with urllib.request.build_opener(
                urllib.request.ProxyHandler({})
            ).open(url, timeout=3) as resp:
                return True, f"{resp.status} {resp.reason}"
        except Exception as e:
            return False, str(e)

    def _verify_static(self) -> tuple[bool, str]:
        """Static config-file check. Adapters override."""
        return False, "no static verification available"

    def _probe_verify(self) -> tuple[bool, str] | None:
        """Optional live probe (e.g. `claude auth status`). None = skip."""
        return None

    def verify(self) -> tuple[bool, str]:
        """Probe if the adapter offers one, else static check. Never raises."""
        try:
            probed = self._probe_verify()
            if probed is not None:
                ok, msg = probed
                if ok:
                    return True, msg
            return self._verify_static()
        except Exception as e:
            return False, f"verification error: {e}"

    # -- status ------------------------------------------------------------
    _detect_cache: dict = {}

    def _detect_cached(self, ttl: float = 30.0) -> tuple[bool, str]:
        """detect() with a short TTL cache.

        Status is polled every few seconds (Overview 5s) but detection
        shells out to `<agent> --version` — Hermes takes ~40s to answer
        (plugin/skill loading), so uncached probes stack unboundedly in
        the dashboard threadpool and pin every poll. Install state does
        not change at poll frequency; 30s staleness is honest. The CLI
        setup path calls detect() directly (never cached).
        """
        import time as _time
        key = self.name
        ent = HarnessAdapter._detect_cache.get(key)
        if ent is not None and _time.monotonic() - ent[2] < ttl:
            return ent[0], ent[1]
        result = self.detect()
        # Stamp AFTER the probe: a slow hermes probe (~42s) must not make
        # its own result instantly stale against a 30s TTL.
        HarnessAdapter._detect_cache[key] = (result[0], result[1], _time.monotonic())
        return result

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
            installed, msg = self._detect_cached()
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

    def record(self, change: FileChange) -> None:
        self.applied.append(change)


# Per-thread dispatch context (Stage 6.5): the wizard's "All" path runs
# dispatches concurrently; module globals let one dispatch overwrite
# another's journal mid-flight. A thread-local keeps each dispatch's
# rollback state private. Persistence: the journal is ALSO written to
# disk (see _persist_journal) so `atlas setup --rollback <harness>`
# can recover after SIGKILL, where only the .atlas-bak-* backups remain.

_ctx = _threading.local()


def _ctx_journal() -> _RollbackJournal | None:
    return getattr(_ctx, "journal", None)


def _set_ctx_journal(journal: _RollbackJournal | None, harness: str = "") -> None:
    _ctx.journal = journal
    _ctx.harness = harness
    _ctx.approved = journal is not None


def _in_approved() -> bool:
    return bool(getattr(_ctx, "approved", False))


def _journal_file(harness: str) -> Path:
    repo = _harness_repo_root()
    return repo / "data" / f"rollback-{harness}.json"


def _persist_journal(harness: str, journal: _RollbackJournal | None) -> None:
    """Persist (or clear) the rollback manifest for crash recovery."""
    import json as _json
    path = _journal_file(harness)
    try:
        if journal is None or not journal.applied:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"harness": harness, "changes": [
            {"path": str(c.path)} for c in journal.applied]}
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(_json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # recovery aid only; never fail setup on journal I/O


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


def _rollback(reason: str, journal: _RollbackJournal | None = None) -> None:
    """Restore every applied change in reverse order, then verify presence.

    ``journal`` may be passed explicitly (ports_cli owns a local journal
    it never registered in the thread-local ctx). The old signature read
    ONLY the thread-local, so that caller's rollback silently no-opped
    while printing "(rolled back)" — the mechanism lied. An explicit
    journal wins; the ctx journal is the fallback; if neither has
    applied changes we say so loudly instead of claiming success.
    """
    ctx_journal = _ctx_journal()
    active = journal if journal is not None else ctx_journal
    harness = getattr(_ctx, "harness", "") or ""
    if active is None or not active.applied:
        if journal is not None or ctx_journal is not None:
            CONSOLE.print(
                f"[yellow]↩ rollback requested ({_esc(reason)}) but no "
                "changes were recorded — nothing to restore[/yellow]")
        return
    CONSOLE.print(f"\n[yellow]↩ rolling back: {_esc(reason)}[/yellow]")
    for change in reversed(active.applied):
        _restore_file(change)
    CONSOLE.print("[green]  original configuration restored[/green]")
    if active is ctx_journal:
        _set_ctx_journal(None)
    if harness:
        _persist_journal(harness, None)


def _signal_handler(signum, frame):
    # Signal context: do the MINIMUM here — snapshot the journal under
    # the GIL (a list copy is atomic-enough) and exit. The previous
    # handler ran the full rollback inline (console I/O, file writes,
    # chmod) inside the handler, where re-entrancy/deadlock against the
    # interrupted frame's own CONSOLE/lock state was possible. The
    # rollback is recorded durably (persisted manifest + .atlas-bak-*
    # backups already on disk) so `atlas setup --rollback <harness>`
    # can restore exactly; no half-applied state is left unmarked.
    signame = {
        signal.SIGINT: "SIGINT (Ctrl+C)",
        signal.SIGTERM: "SIGTERM",
        getattr(signal, "SIGTSTP", None): "SIGTSTP (Ctrl+Z)",
    }.get(signum, f"signal {signum}")
    journal = _ctx_journal()
    harness = getattr(_ctx, "harness", "") or ""
    pending = list(journal.applied) if journal is not None else []
    if _in_approved() and pending:
        # Best-effort synchronous restore of the snapshot ONLY (plain
        # file writes were already the pre-existing behaviour and are
        # safe here because _restore_file takes no locks); skip the
        # rich console rendering in signal context.
        for change in reversed(pending):
            _restore_file(change)
        _set_ctx_journal(None)
        if harness:
            _persist_journal(harness, None)
    sys.stderr.write(f"\naborted ({signame})\n")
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
def _atomic_write(path: Path, content: str, mode: int | None) -> None:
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
    journal = _RollbackJournal()
    _set_ctx_journal(journal, harness)

    try:
        # 4. Backup
        _backup(result.changes)
        # 5. Apply atomically
        for change in result.changes:
            _atomic_write(change.path, change.new_content, change.mode)
            journal.record(change)
            _persist_journal(harness, journal)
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

    _set_ctx_journal(None)
    _persist_journal(harness, None)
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
    state: dict[str, Any] = {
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
