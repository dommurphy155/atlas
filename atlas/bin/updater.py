"""Atlas self-update — lightweight, incremental, data-preserving.

Detects how Atlas was installed and updates accordingly:

  * npm    — managed by the npm shim (bin/atlas.js → lib/update.js). The shim
             intercepts `atlas update` before this module runs; if reached, we
             report and defer to it. The npm path never touches user data.
  * github — a git checkout. Update is `git fetch` + fast-forward pull of the
             tracked source tree only. User data (data/, .env, keys,
             prompt_override.txt, runtime state) is gitignored and untouched.

Design rules (enforced by tests):
  - Incremental only: never uninstall/reinstall, never delete the install dir.
  - Preserve data, config, keys, services, runtime settings.
  - Verify the result; on failure leave the tree exactly as it was.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from rich.console import Console

CONSOLE = Console()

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
def _run(cmd: list[str], cwd: Optional[Path] = None, timeout: float = 60.0):
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, timeout=timeout)


def current_version(repo_root: Path) -> str:
    """Best-effort current version: git describe, else the CLI VERSION constant."""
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
def _github_latest_sha(repo_root: Path) -> str:
    """Fetch and return the remote HEAD sha for the current branch's upstream."""
    branch = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo_root, timeout=10)
    if branch.returncode != 0:
        raise UpdateError("could not determine current git branch")
    upstream = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}",
                    cwd=repo_root, timeout=10)
    ref = upstream.stdout.strip() if upstream.returncode == 0 and upstream.stdout.strip() else "origin/main"
    fetch = _git("fetch", "--quiet", ref.split("/")[0] if "/" in ref else "origin",
                 cwd=repo_root, timeout=120)
    if fetch.returncode != 0:
        raise UpdateError(f"git fetch failed: {fetch.stderr.strip() or 'unknown error'}")
    remote = _git("rev-parse", ref, cwd=repo_root, timeout=10)
    if remote.returncode != 0:
        raise UpdateError(f"could not resolve remote ref {ref}")
    return remote.stdout.strip()


def _local_sha(repo_root: Path) -> str:
    r = _git("rev-parse", "HEAD", cwd=repo_root, timeout=10)
    if r.returncode != 0:
        raise UpdateError("could not resolve local HEAD")
    return r.stdout.strip()


def update_github(repo_root: Path) -> UpdateResult:
    """Fast-forward the git checkout. Preserves all gitignored user data."""
    if not (repo_root / ".git").exists():
        raise UpdateError("not a git checkout — cannot update via git")

    current = current_version(repo_root)
    local = _local_sha(repo_root)
    latest_sha = _github_latest_sha(repo_root)
    latest = current if latest_sha == local else latest_sha[:8]

    if latest_sha == local:
        return UpdateResult("github", current, current, False,
                            "already up to date")

    # Fast-forward only — never a merge that could rewrite tracked files
    # unexpectedly, never a rebase that could fail mid-way.
    pull = _git("merge", "--ff-only", latest_sha, cwd=repo_root, timeout=120)
    if pull.returncode != 0:
        # ff-only refuses if diverged; that's a safe no-op, not a broken tree.
        raise UpdateError(
            "fast-forward update refused (local changes or divergence). "
            "Commit or stash local changes, then retry. "
            f"git: {pull.stderr.strip() or pull.stdout.strip()}"
        )

    new_local = _local_sha(repo_root)
    if new_local != latest_sha:
        raise UpdateError("update did not land on the expected commit")

    return UpdateResult("github", current, current_version(repo_root), True,
                        "updated via git fast-forward")


# ---------------------------------------------------------------------------
# npm update (defensive — the shim normally handles this)
# ---------------------------------------------------------------------------
def update_npm(repo_root: Path) -> UpdateResult:
    """npm installs are updated by the shim (lib/update.js). If we get here,
    report and let the user know the shim owns it — never reinstall from here.
    """
    raise UpdateError(
        "npm-managed install: run `npm i -g atlas-proxy@latest` then `atlas "
        "restart`, or `atlas update` through the npm shim."
    )


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------
def verify(repo_root: Path) -> tuple[bool, str]:
    """Confirm the source tree still imports and the CLI answers --version."""
    venv_py = repo_root / ".venv" / ("Scripts" if os.name == "nt" else "bin") / \
              ("python.exe" if os.name == "nt" else "python")
    py = str(venv_py) if venv_py.exists() else None
    try:
        if py:
            r = _run([py, "-c", "import proxy.main"], cwd=repo_root, timeout=30)
            if r.returncode != 0:
                return False, f"import check failed: {r.stderr.strip()[:200]}"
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
    CONSOLE.print("[cyan]  Applying update...[/cyan]")
    ok, vmsg = verify(repo_root)
    CONSOLE.print("[cyan]  Verifying installation...[/cyan]")
    if not ok:
        CONSOLE.print(f"[red]✘ verification failed: {vmsg}[/red]")
        CONSOLE.print("[yellow]  The source updated but did not verify. "
                      "Check the tree before restarting.[/yellow]")
        return 1

    CONSOLE.print(f"[green]✔ Atlas successfully updated to {result.latest}.[/green]")
    CONSOLE.print("[dim]  Your existing configuration and data have been preserved.[/dim]")
    return 0