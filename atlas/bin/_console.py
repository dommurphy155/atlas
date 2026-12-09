"""Shared rich-console factory for the atlas/bin CLI modules.

One implementation instead of seven byte-identical copies (tokens_cli,
dashboard_cli, updater, ports_cli, switch, harness/core, setup/wizard).
Colour policy: NO_COLOR wins; FORCE_COLOR / CLICOLOR_FORCE /
ATLAS_FORCE_COLOR force a terminal; highlight always off (CLI output is
markup we control, user data must never be highlighted as code).
"""
from __future__ import annotations

import os

from rich.console import Console


def make_console(*, stderr: bool = False) -> Console:
    if os.environ.get("NO_COLOR"):
        return Console(stderr=stderr, highlight=False)
    forced = os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE") \
        or os.environ.get("ATLAS_FORCE_COLOR")
    if forced and forced != "0":
        return Console(stderr=stderr, force_terminal=True, highlight=False)
    return Console(stderr=stderr, highlight=False)
