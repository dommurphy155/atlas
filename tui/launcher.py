"""Native harness launcher for the Atlas TUI Chat pane.

Dominic's call: no home-built chat. The Chat pane is a launcher —
pick Claude/Codex/Hermes, pick a session (or New), and Atlas TUI
suspends itself and hands the terminal to the harness's own TUI:

    claude            / claude --resume   (native session picker)
    codex             / codex resume      (native session picker)
    hermes --tui      / hermes sessions browse  (native picker)

Even session scroll/preview is theirs — Atlas builds none of it.
Only Multi-Chat is home-built (no native equivalent).

Exiting the harness returns to Atlas TUI exactly where you left it.
Thinking, tool calls, diffs, skills, approvals — all native, because
it IS the native app.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Callable

HARNESSES = ("claude", "codex", "hermes")


def find_binary(harness: str,
                which: Callable[[str], str | None] = shutil.which,
                home: Path | None = None) -> str | None:
    """Binary on PATH, else ~/.local/bin (where atlas setup installs
    them; a non-login SSH shell often lacks it on PATH)."""
    found = which(harness)
    if found:
        return found
    candidate = (home or Path.home()) / ".local" / "bin" / harness
    return str(candidate) if candidate.exists() else None


def build_command(harness: str, mode: str = "new",
                  which: Callable[[str], str | None] = shutil.which,
                  home: Path | None = None) -> list[str]:
    """argv for a new session or the harness's native resume picker."""
    if harness not in HARNESSES:
        raise ValueError(f"unknown harness {harness!r}")
    if mode not in ("new", "resume"):
        raise ValueError(f"unknown mode {mode!r}")
    binary = find_binary(harness, which, home) or harness
    if mode == "new":
        return [binary, "--tui"] if harness == "hermes" else [binary]
    return {"claude": [binary, "--resume"],
            "codex": [binary, "resume"],
            "hermes": [binary, "sessions", "browse"]}[harness]


def launch_env(harness: str) -> dict[str, str]:
    """Environment for the native harness: same sanitised child env
    the dashboard gives agent turns (Atlas proxy wiring preserved,
    Atlas secrets stripped), with ~/.local/bin guaranteed on PATH."""
    try:
        from dashboard.api.services.chat.providers import child_env
        env = child_env(harness)
    except Exception:
        env = dict(os.environ)
    local_bin = str(Path.home() / ".local" / "bin")
    path = env.get("PATH", "")
    if local_bin not in path.split(os.pathsep):
        env["PATH"] = local_bin + (os.pathsep + path if path else "")
    return env


def launch_spec(harness: str, mode: str = "new") -> dict[str, Any]:
    """Everything needed to exec: argv, cwd, env."""
    return {"argv": build_command(harness, mode),
            "cwd": str(Path.home()),
            "env": launch_env(harness),
            "mode": mode}
