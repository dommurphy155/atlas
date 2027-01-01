"""Installer consistency + disappearing-output guards (Builder C).

Headings/separators/spacing match atlas/bin/theme.section across the
network / provider / hardware / discovery / agent / final screens,
and summaries/errors stay visible: menus collapse to a one-line
summary instead of being erased, nothing full-clears the screen,
there are no sleep timers, and a resize never clears info above a
menu. PTY tests drive the real selector and replay the byte stream
through a tiny terminal emulator to assert the final screen state.
"""
from __future__ import annotations

import io
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _p in (REPO, REPO / "atlas", REPO / "atlas" / "bin"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import selector as sel  # noqa: E402
from bin.models import PROVIDER_MENU  # noqa: E402


def options():
    return [sel.ProviderOption(p.key, p.label, p.description, p.tier,
                               number=i)
            for i, p in enumerate(PROVIDER_MENU, start=1)]


# ---------------------------------------------------------------------------
# Selector rendering: heading / rule / subtitle, width-safe
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("width", [80, 60, 40, 32])
@pytest.mark.parametrize("numbered", [False, True])
def test_selector_render_heading_rule_and_width(width, numbered):
    st = sel.SelectorState(options(), current_key="local",
                           default_key="kilo")
    text = sel.render(
        st, title="PROVIDER", width=width, numbered=numbered,
        subtitle="Choose how Atlas connects to AI models — change "
                 "anytime with atlas switch.")
    lines = text.split("\n")
    assert lines[0].startswith("PROVIDER")
    assert lines[1] == "─" * width          # theme.section rule
    assert all(len(line) <= width for line in lines)
    # Category groups keep the inline-rule section style.
    assert any(line.startswith("FREE — API KEY REQUIRED")
               for line in lines)


def test_selector_render_ansi_visible_width():
    st = sel.SelectorState(options(), default_key="kilo")
    text = sel.render(st, title="PROVIDER", width=80, ansi=True)
    plain = re.sub(r"\033\[[0-9;]*m", "", text)
    assert all(len(line) <= 80 for line in plain.split("\n"))
    assert "PROVIDER" in plain and "─" * 80 in plain


def test_selector_fallback_summary_and_error_remain():
    out = []
    answers = iter(["99", "4"])  # 4 = Kilo
    key = sel.select_provider(
        options(), default_key="kilo", title="PROVIDER",
        input_fn=lambda prompt="": next(answers), output=out.append,
        stdin=io.StringIO(), stdout=io.StringIO(), environ={})
    assert key == "kilo"
    joined = "\n".join(out)
    # Error line stays, summary is the last line, nothing erased.
    assert joined.index("no provider 99") < joined.index("✓ PROVIDER: Kilo")
    assert joined.rstrip().endswith("✓ PROVIDER: Kilo")
    assert "\033[2K" not in joined and "\033[2J" not in joined


def test_selector_fallback_back_summary_remains():
    out = []
    key = sel.select_provider(
        options(), default_key="kilo", title="PROVIDER",
        back_label="keep default",
        input_fn=lambda prompt="": "q", output=out.append,
        stdin=io.StringIO(), stdout=io.StringIO(), environ={})
    assert key is None
    assert out[-1] == "↩ PROVIDER: keep default"


# ---------------------------------------------------------------------------
# PTY: collapse-to-summary, resize, height windowing
# ---------------------------------------------------------------------------

class _Screen:
    """Minimal terminal emulator for the sequences the selector emits
    (CR/LF, cursor up/down, clear-line, SGR, cursor hide/show)."""

    def __init__(self, rows=24, cols=80):
        self.rows, self.cols = rows, cols
        self.lines = [""] * rows
        self.scrollback = []
        self.row = self.col = 0

    def feed(self, data: bytes):
        text = data.decode("utf-8", "replace")
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "\033":
                m = re.match(r"\033\[([0-9;?]*)([A-Za-z])", text[i:])
                if m:
                    params, cmd = m.group(1), m.group(2)
                    n = int(params) if params.isdigit() else 1
                    if cmd == "A":
                        self.row = max(0, self.row - n)
                    elif cmd == "B":
                        self.row = min(self.rows - 1, self.row + n)
                    elif cmd == "K":
                        self.lines[self.row] = ""
                        self.col = 0
                    i += m.end()
                    continue
                i += 1
                continue
            if ch == "\r":
                self.col = 0
            elif ch == "\n":
                if self.row == self.rows - 1:
                    self.scrollback.append(self.lines.pop(0))
                    self.lines.append("")
                else:
                    self.row += 1
            elif ch >= " ":
                line = self.lines[self.row]
                if self.col >= len(line):
                    line = line.ljust(self.col) + ch
                else:
                    line = line[:self.col] + ch + line[self.col + 1:]
                self.lines[self.row] = line
                self.col += 1
            i += 1

    @property
    def all_text(self):
        return "\n".join(self.scrollback + self.lines)


_PTY_SCRIPT = """
import sys
sys.path.insert(0, {bin!r}); sys.path.insert(0, {atlas!r})
import selector as sel
from bin.models import PROVIDER_MENU
print("INFO-ABOVE-MENU", flush=True)
opts = [sel.ProviderOption(p.key, p.label, p.description, p.tier,
                           number=i)
        for i, p in enumerate(PROVIDER_MENU, 1)]
key = sel.select_provider(opts, default_key="kilo", title="PROVIDER",
                          back_label="keep default")
print("RESULT", key, flush=True)
"""


def _run_pty(keys, cols=80, rows=24, resize_to=None):
    """Drive the selector in a PTY; optionally resize mid-menu.

    keys: list of byte strings sent in order (waiting for output
    between sends). resize_to=(cols, rows) is applied after the
    first key. Returns the emulated final screen."""
    import fcntl
    import pty
    import struct
    import termios

    master, slave = pty.openpty()

    def set_winsize(c, r):
        fcntl.ioctl(master, termios.TIOCSWINSZ,
                    struct.pack("HHHH", r, c, 0, 0))

    set_winsize(cols, rows)
    script = _PTY_SCRIPT.format(bin=str(REPO / "atlas" / "bin"),
                                atlas=str(REPO / "atlas"))
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave, stdout=slave, stderr=slave, close_fds=True)
    os.close(slave)
    screen = _Screen(rows=rows, cols=cols)
    raw = b""

    def drain(timeout=2.0):
        nonlocal raw
        end = time.time() + timeout
        while time.time() < end:
            ready, _, _ = select.select([master], [], [], 0.1)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            raw += chunk
            screen.feed(chunk)
            end = time.time() + 0.4   # settle after last output

    try:
        drain()
        for i, key in enumerate(keys):
            if resize_to and i == 1:
                set_winsize(*resize_to)
            os.write(master, key)
            drain()
        proc.wait(timeout=5)
        drain(0.5)
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)
    assert proc.returncode == 0, raw.decode("utf-8", "replace")
    return screen


@pytest.mark.skipif(os.name == "nt", reason="PTY test is POSIX-only")
def test_pty_selector_summary_remains_after_select():
    # Cursor starts on Kilo; Enter selects it immediately.
    screen = _run_pty([b"\r"])
    text = screen.all_text
    assert "INFO-ABOVE-MENU" in text
    assert "✓ PROVIDER: Kilo" in text
    assert "RESULT kilo" in text
    # The menu itself collapsed away (no provider rows left behind).
    assert "OpenRouter" not in text
    assert "More providers" not in text


@pytest.mark.skipif(os.name == "nt", reason="PTY test is POSIX-only")
def test_pty_selector_resize_never_clears_info_above():
    # Down, resize 80->50 cols, down again, Esc back out.
    screen = _run_pty([b"\x1b[B", b"\x1b[B", b"\x1b"],
                      cols=80, rows=24, resize_to=(50, 24))
    text = screen.all_text
    assert "INFO-ABOVE-MENU" in text
    assert "↩ PROVIDER: keep default" in text
    assert "RESULT None" in text


@pytest.mark.skipif(os.name == "nt", reason="PTY test is POSIX-only")
def test_pty_selector_expanded_menu_windows_on_short_screen():
    # 12-row screen: expand paid list (menu > screen), move, select
    # Kilo by going home then down x3 (OpenRouter, NVIDIA, Groq, Kilo). Summary + info must survive.
    screen = _run_pty([b"m", b"\x1b[H", b"\x1b[B", b"\x1b[B",
                       b"\x1b[B", b"\r"],
                      cols=80, rows=12)
    text = screen.all_text
    assert "INFO-ABOVE-MENU" in text
    assert "✓ PROVIDER: Kilo" in text
    assert "RESULT kilo" in text


# ---------------------------------------------------------------------------
# Wizard headings / final summary
# ---------------------------------------------------------------------------

def _wizard_console(monkeypatch, width):
    from rich.console import Console

    from setup import wizard
    monkeypatch.setattr(wizard, "CONSOLE",
                        Console(width=width, highlight=False))
    return wizard


@pytest.mark.parametrize("width,rule", [(100, 80), (80, 80),
                                        (50, 50), (32, 32)])
def test_wizard_section_rule_follows_width(monkeypatch, capsys,
                                           width, rule):
    wizard = _wizard_console(monkeypatch, width)
    wizard._section("NETWORK CONFIG")
    lines = capsys.readouterr().out.split("\n")
    assert lines[0] == ""                    # section spacing
    assert lines[1] == "NETWORK CONFIG"
    assert lines[2] == "─" * rule            # never wraps


def test_wizard_final_summary_last_and_aligned(monkeypatch, capsys,
                                               tmp_path):
    wizard = _wizard_console(monkeypatch, 80)
    wizard._final_summary(tmp_path, provider="kilo",
                          model="kilo-auto/free", proxy_p=8788,
                          dash_p=8080, configured_agents=["claude"])
    out = capsys.readouterr().out
    lines = [line for line in out.split("\n") if line.strip()]
    assert all(len(line) <= 80 for line in lines)
    assert "✓ Atlas is ready." in out
    assert "GET STARTED" in out
    # Label columns aligned (left-justified panel, not centred).
    cols = {line.index(label) for line in lines
            for label in ("Proxy", "Dashboard", "Provider", "Model")
            if label in line}
    assert len(cols) == 1
    # Panel is the last output: bottom border is the final line.
    assert lines[-1].strip().startswith("╰")


def test_wizard_agent_section_heading(monkeypatch, capsys, tmp_path):
    wizard = _wizard_console(monkeypatch, 80)
    monkeypatch.setattr(wizard.Prompt, "ask",
                        staticmethod(lambda *a, **k: "5"))
    assert wizard._cli_picker_section(tmp_path, Path(sys.executable)) == []
    out = capsys.readouterr().out
    assert "CODING AGENT" in out
    assert "─" * 80 in out


# ---------------------------------------------------------------------------
# Discovery numbered prompt + source guards
# ---------------------------------------------------------------------------

def test_browser_numbered_summary_and_error_remain():
    from localmodels import browser
    out = []
    answers = iter(["99", "2"])
    prompt = browser.NumberedPrompt(
        input_fn=lambda p="": next(answers), output_fn=out.append)
    value = prompt.choose("Pick:", [
        {"label": "a", "detail": None, "value": "a"},
        {"label": "b", "detail": None, "value": "b"}])
    assert value == "b"
    joined = "\n".join(out)
    assert joined.index("Type a number") < joined.index("✓ Pick: b")
    assert out[-1] == "✓ Pick: b"


def test_no_sleep_timers_or_full_screen_clear():
    for rel in ("setup/wizard.py", "atlas/bin/selector.py",
                "atlas/bin/localmodels/browser.py"):
        source = (REPO / rel).read_text(encoding="utf-8")
        assert "time.sleep" not in source, rel
        assert "[2J" not in source and "[3J" not in source, rel
