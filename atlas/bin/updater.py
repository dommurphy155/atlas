"""Atlas self-update — lightweight, incremental, data-preserving.

Detects how Atlas was installed and updates accordingly:

  * npm    — refresh the global package from npm (`npm i -g atlas-proxy@latest`)
             then apply it locally via the shim (`atlas update`, which extracts
             the new bundled version and flips the active-version pointer).
             User data in ~/.atlas/data is never touched.
  * github — a git checkout. `git pull --ff-only` of the tracked source tree.
             User data (data/, .env, keys, prompt_override.txt, runtime state)
             is gitignored and untouched. The proxy is NOT restarted — the user
             is told to run `atlas restart` manually.

Design rules (enforced by tests):
  - Incremental only: never uninstall/reinstall, never delete the install dir.
  - Preserve data, config, keys, services, runtime settings.
  - Verify the result; on failure leave the tree exactly as it was.
  - Never bounce the running proxy mid-update.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from _console import make_console as _make_console  # shared factory (atlas/bin/_console.py)

CONSOLE = _make_console()

NPM_MARKER_ENV = "ATLAS_NPM_INSTALL"


class UpdateError(Exception):
    """Expected, user-facing update failure."""


@dataclass
class UpdateResult:
    method: str            # "npm" | "github"
    current: str
    latest: str
    updated: bool          # True if an update was applied
    message: str


# ---------------------------------------------------------------------------
# Method detection
# ---------------------------------------------------------------------------
def detect_method(repo_root: Path) -> str:
    """Return "npm" or "github" for the current installation.

    npm installs set ATLAS_NPM_INSTALL=1 (via the shim) and keep an
    ~/.atlas/runtime.json pointer. Everything else is treated as a git checkout.
    """
    if os.environ.get(NPM_MARKER_ENV) == "1":
        return "npm"
    # The npm data layout lives outside the repo; its presence is a strong hint
    # even if the env marker is missing (e.g. invoked via the venv python).
    atlas_home = Path.home() / ".atlas"
    if (atlas_home / "runtime.json").is_file() and (repo_root / ".git").exists() is False:
        return "npm"
    return "github"


# ---------------------------------------------------------------------------
# Version helpers
# ---------------------------------------------------------------------------
def _run(cmd: list[str], cwd: Path | None = None, timeout: float = 60.0):
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, timeout=timeout)


def current_version(repo_root: Path) -> str:
    """Best-effort current version: git describe, else "unknown".

    (The CLI VERSION constant in atlas/bin/atlas is NOT read here — it
    drifted independently. Version truth for releases is npm/package.json,
    stamped/checkable via tests; see Stage 8.4 of the cleanup.)"""
    try:
        r = _run(["git", "describe", "--tags", "--always"], cwd=repo_root, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return "unknown"


def _git(*args: str, cwd: Path, timeout: float = 60.0):
    return _run(["git", *args], cwd=cwd, timeout=timeout)


# ---------------------------------------------------------------------------
# GitHub update
# ---------------------------------------------------------------------------
def _local_sha(repo_root: Path) -> str:
    r = _git("rev-parse", "HEAD", cwd=repo_root, timeout=10)
    if r.returncode != 0:
        raise UpdateError("could not resolve local HEAD")
    return r.stdout.strip()


def _rollback_github(repo_root: Path, previous_sha: str) -> tuple[bool, str]:
    """Restore the pre-update HEAD. Returns (ok, message); never raises.

    Only tracked files move: ``git reset --hard <sha>`` discards the
    fast-forward but leaves gitignored user data (data/, .env, keys)
    untouched — the same preservation property the pull itself relies on.
    """
    try:
        r = _git("reset", "--hard", previous_sha, cwd=repo_root, timeout=120)
        if r.returncode != 0:
            return False, (r.stderr.strip() or r.stdout.strip() or
                           "git reset --hard failed")
        return True, f"rolled back to {previous_sha[:12]}"
    except Exception as e:  # noqa: BLE001 — report, never mask the cause
        return False, f"rollback error: {e}"


def update_github(repo_root: Path) -> UpdateResult:
    """`git pull --ff-only` on the checkout. Preserves all gitignored user data.

    Records the pre-update SHA and VERIFIES the result here (imports +
    CLI); on verification failure the tree is rolled back to that SHA
    before raising, so a bad update cannot strand a broken checkout.
    Does NOT restart the proxy — the user is told to restart manually.
    """
    if not (repo_root / ".git").exists():
        raise UpdateError("not a git checkout — cannot update via git")

    current = current_version(repo_root)
    local = _local_sha(repo_root)

    # git pull --ff-only: fetch + fast-forward in one step. Refuses (safely) if
    # the local tree has diverged or has conflicting local commits.
    pull = _git("pull", "--ff-only", cwd=repo_root, timeout=180)
    if pull.returncode != 0:
        raise UpdateError(
            "git pull --ff-only failed (local changes or divergence). "
            "Commit or stash local changes, then retry. "
            f"git: {pull.stderr.strip() or pull.stdout.strip()}"
        )

    new_local = _local_sha(repo_root)
    if new_local == local:
        return UpdateResult("github", current, current, False,
                            "already up to date")

    # Verify NOW, while rollback is still possible. The previous code
    # verified only in run_update() AFTER reporting success, and never
    # rolled back — a broken pull stayed broken.
    ok, vmsg = verify(repo_root)
    if not ok:
        rolled, rmsg = _rollback_github(repo_root, local)
        if rolled:
            raise UpdateError(
                f"post-update verification failed ({vmsg}); {rmsg}. "
                "The previous version has been restored.")
        raise UpdateError(
            f"post-update verification failed ({vmsg}); rollback ALSO "
            f"failed ({rmsg}). Restore manually: git reset --hard {local}")

    return UpdateResult("github", current, current_version(repo_root), True,
                        "updated via git pull")


# ---------------------------------------------------------------------------
# npm update
# ---------------------------------------------------------------------------
def update_npm(repo_root: Path) -> UpdateResult:
    """Update an npm install: refresh the global package from npm, then apply
    the new version locally (extract + flip the active-version pointer).

    Two steps, both data-preserving:
      1. `npm i -g atlas-proxy@latest` — pulls the new package (with its
         bundled source archive) onto the machine.
      2. `atlas update` via the npm shim — extracts the new bundled version
         alongside the old and atomically flips the pointer. The shim owns
         this step (lib/update.js); it never touches ~/.atlas/data.
    """
    npm = shutil.which("npm")
    if not npm:
        raise UpdateError("npm not found on PATH — cannot update an npm install")

    current = "unknown"
    active = _npm_active_version()
    if active:
        current = active

    # Step 1 — refresh the global package from the registry.
    CONSOLE.print("[cyan]  npm i -g atlas-proxy@latest[/cyan]")
    r = _run([npm, "install", "-g", "atlas-proxy@latest"], timeout=600)
    if r.returncode != 0:
        raise UpdateError(
            f"npm install failed: {(r.stderr or r.stdout).strip().splitlines()[-1:] or 'unknown'}"
        )

    latest = _npm_registry_version(npm) or "latest"

    # Step 2 — apply locally via the shim (extract new version + flip pointer).
    # `atlas` on PATH is the npm shim, which intercepts `update` and runs the
    # local extraction — it does not recurse back into this Python path.
    atlas = shutil.which("atlas")
    if atlas:
        CONSOLE.print("[cyan]  applying update locally...[/cyan]")
        lr = _run([atlas, "update"], timeout=600)
        if lr.returncode != 0:
            raise UpdateError(
                f"local update step failed: {(lr.stderr or lr.stdout).strip() or 'unknown'}"
            )

    new_active = _npm_active_version() or latest
    updated = new_active != current or current == "unknown"
    return UpdateResult("npm", current, new_active, updated,
                        "updated via npm + local apply" if updated else "already up to date")


def _npm_active_version() -> str:
    """Read the active version from ~/.atlas/runtime.json (npm layout)."""
    try:
        import json
        rt = Path.home() / ".atlas" / "runtime.json"
        if rt.is_file():
            return json.loads(rt.read_text()).get("version", "")
    except Exception:
        pass
    return ""


def _npm_registry_version(npm: str) -> str:
    """Best-effort: the latest published version from the npm registry."""
    try:
        r = _run([npm, "view", "atlas-proxy", "version"], timeout=60)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------
def verify(repo_root: Path) -> tuple[bool, str]:
    """Confirm the tree imports, the CLI answers --version, AND every
    lazy-imported subcommand module resolves.

    ``atlas --version`` alone does not exercise the lazy imports in
    ``atlas/bin/atlas`` (ports_cli, tokens_cli, dashboard_cli, harness,
    updater) — a stale/partial tarball missing one of them passes a
    version check and crashes on first use. Probe them all here.
    """
    venv_py = repo_root / ".venv" / ("Scripts" if os.name == "nt" else "bin") / \
              ("python.exe" if os.name == "nt" else "python")
    # NEVER vacuous-pass: the old code returned (True, "ok") whenever the
    # venv python was missing — i.e. exactly when the tree was least
    # trustworthy. Fall back to the interpreter running THIS code (the
    # updater is always invoked through a working python), and fail
    # loudly if even that is unavailable.
    import sys as _sys
    if venv_py.exists():
        py = str(venv_py)
    elif _sys.executable:
        py = _sys.executable
    else:
        return False, "verification error: no python interpreter available"
    try:
        r = _run([py, "-c", "import proxy.main"], cwd=repo_root, timeout=30)
        if r.returncode != 0:
            return False, f"import check failed: {r.stderr.strip()[:200]}"
        probe = (
            "import sys; sys.path.insert(0, 'atlas/bin'); "
            "import ports_cli, tokens_cli, dashboard_cli, harness, updater, switch"
        )
        r = _run([py, "-c", probe], cwd=repo_root, timeout=30)
        if r.returncode != 0:
            return False, f"lazy-import check failed: {r.stderr.strip()[:300]}"
        cli = repo_root / "atlas" / "bin" / "atlas"
        r = _run([py, str(cli), "--version"], cwd=repo_root, timeout=30)
        if r.returncode != 0:
            return False, f"CLI --version check failed: {r.stderr.strip()[:200]}"
        return True, "ok"
    except Exception as e:
        return False, f"verification error: {e}"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def run_update(repo_root: Path) -> int:
    method = detect_method(repo_root)
    CONSOLE.print("[bold]Atlas Update[/bold]")
    CONSOLE.print(f"  Installation: {method}")

    try:
        if method == "npm":
            # The shim intercepts `atlas update` before this runs in normal use.
            result = update_npm(repo_root)
        else:
            result = update_github(repo_root)
    except UpdateError as e:
        CONSOLE.print(f"[red]✘ update failed: {e}[/red]")
        return 1
    except subprocess.TimeoutExpired:
        CONSOLE.print("[red]✘ update timed out[/red]")
        return 1
    except Exception as e:
        CONSOLE.print(f"[red]✘ unexpected error: {e}[/red]")
        return 1

    CONSOLE.print(f"  Current version: {result.current}")
    if not result.updated:
        CONSOLE.print(f"[green]✔ {result.message}[/green]")
        return 0

    CONSOLE.print(f"  Latest version:  {result.latest}")
    # GitHub path already verified + rolled back inside update_github();
    # this second verify is the npm-path gate (and a cheap re-confirm
    # for github). Never report success on a failed verify. Honest
    # messaging: on the npm path the new version IS already activated
    # by the shim pointer flip — claiming otherwise misdirects recovery.
    ok, vmsg = verify(repo_root)
    CONSOLE.print("[cyan]  Verifying installation...[/cyan]")
    if not ok:
        CONSOLE.print(f"[red]✘ verification failed: {vmsg}[/red]")
        if result.method == "npm":
            CONSOLE.print(
                "[yellow]  The npm update WAS activated (pointer flipped) "
                "but failed verification. Roll back with: "
                "atlas update --rollback[/yellow]")
        else:
            CONSOLE.print("[yellow]  Check the tree before restarting.[/yellow]")
        return 1

    CONSOLE.print(f"[green]✔ Atlas successfully updated to {result.latest}.[/green]")
    CONSOLE.print("[dim]  Your existing configuration and data have been preserved.[/dim]")
    # The update never restarts the running proxy — that's the user's call.
    if result.method == "github":
        CONSOLE.print("[yellow]  Restart to apply: atlas restart[/yellow]")
    else:
        CONSOLE.print("[yellow]  Restart to apply: atlas restart[/yellow]")
    return 0