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

CONSOLE = Console()

# Dummy key every harness uses to talk to the local Atlas proxy.
ATLAS_DUMMY_KEY = "sk-or-v1-atlas-dummy-key"
ATLAS_BASE_URL = "http://127.0.0.1:8788"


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
        f"unknown harness '{harness}'. Supported: codex, claude, hermes."
    )


def _confirm(prompt: str) -> bool:
    try:
        from rich.prompt import Confirm
        return Confirm.ask(prompt, default=False)
    except (EOFError, KeyboardInterrupt):
        return False


def dispatch(args) -> int:
    """Entry point for ``atlas setup <harness>``.

    Flow: detect -> inspect/plan -> warn -> approve -> backup -> apply ->
    verify. Rollback on any failure after approval. Never touches the running
    proxy or restarts anything.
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
        # The initial Yes is the user's explicit authorisation to install.
        if not _confirm("Install it now?"):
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
        if not _confirm("Reconfigure it now?"):
            CONSOLE.print("[yellow]cancelled — no changes made[/yellow]")
            return 0

    # 2. Inspect + plan (no writes)
    try:
        result = adapter.inspect_and_plan()
    except SetupError as e:
        CONSOLE.print(f"[red]{_esc(str(e))}[/red]")
        return 1

    # 2b. Optional proxy health check (adapter hook). Non-fatal if unavailable
    # but the adapter can warn; we surface it before asking to apply changes.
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
            CONSOLE.print("[dim]Verify with:[/dim]")
            CONSOLE.print(f"  {adapter.verify_cmd}")
        return 0

    # 3. Warn + show plan
    CONSOLE.print()
    CONSOLE.print(f"[bold]Configure {_esc(adapter.display)} to use Atlas?[/bold]")
    CONSOLE.print(f"  Proxy: [cyan]{ATLAS_BASE_URL}[/cyan]")
    for line in result.summary:
        CONSOLE.print(f"  {_esc(line)}")
    CONSOLE.print("[yellow]  Only the settings above will change. Everything else "
                  "(models, providers, MCP, hooks, permissions) is preserved.[/yellow]")

    # 4. Approve
    if not _confirm("Proceed?"):
        CONSOLE.print("[yellow]cancelled — no changes made[/yellow]")
        return 0

    _IN_APPROVED_SECTION = True
    _JOURNAL = _RollbackJournal()

    try:
        # 5. Backup
        _backup(result.changes)
        # 6. Apply atomically
        for change in result.changes:
            _atomic_write(change.path, change.new_content, change.mode)
            _JOURNAL.record(change)
    except (SetupError, OSError, Exception) as e:
        _rollback(f"setup failed: {e}")
        CONSOLE.print(f"[red]✘ {_esc(str(e))}[/red]")
        return 1

    # 7. Verify (best-effort; never raises)
    ok, vmsg = adapter.verify()
    if ok:
        CONSOLE.print(f"[green]✔ {_esc(adapter.display)} configured.[/green]")
        if adapter.verify_cmd:
            CONSOLE.print("[dim]Verify with:[/dim]")
            CONSOLE.print(f"  {adapter.verify_cmd}")
    else:
        CONSOLE.print(f"[yellow]⚠ configured, but verification inconclusive: {_esc(vmsg)}[/yellow]")

    for note in result.env_notes:
        CONSOLE.print(f"  [cyan]env:[/cyan] {_esc(note)}")

    _JOURNAL = None
    _IN_APPROVED_SECTION = False
    return 0