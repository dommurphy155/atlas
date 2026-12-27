"""Shared terminal theme for the local-model setup screens.

Pure stdlib on purpose (same constraint as selector.py: the wizard /
switch may run without the project venv, so no rich/textual here).

Rules every caller gets for free:

- colour is sparing (headings, cursor, warnings) and only when the
  stream is a TTY; ``NO_COLOR`` (any value, per no-color.org) and
  ``TERM=dumb`` always win, ``FORCE_COLOR``/``CLICOLOR_FORCE``/
  ``ATLAS_FORCE_COLOR`` force it on for a pipe, ``CLICOLOR=0`` off;
- nothing rendered here exceeds 80 columns, however wide the
  terminal is (iPad SSH sessions are the narrow case that matters);
- plain mode is the same layout with the escapes removed, so piped
  output and tests see identical structure.

Layout vocabulary: a screen is a title, then sections
(``HARDWARE`` / ``MODEL`` / ``CONTEXT`` / ``RESOURCE ESTIMATE``)
with a dim rule, aligned ``Label:  value`` rows inside, wrapped
notes, and an actions line last.  Detail that only matters on
demand (advanced options, warnings) stays below the fold of its
section instead of competing with the headline choice.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import textwrap

MAX_WIDTH = 80
MIN_WIDTH = 40
# Hard floor for an explicitly narrow terminal: render at the real
# width (down to 24) rather than the 40-col comfort floor, or lines
# wrap and in-place redraw maths breaks.
HARD_MIN_WIDTH = 24
INDENT = "  "
# "  Download: 9.0 GB" — label field (colon included) is 10 wide, so
# values start at column 12 and short labels keep exactly one space
# after the colon.
LABEL_W = 10

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")
_FORCE_VARS = ("FORCE_COLOR", "CLICOLOR_FORCE", "ATLAS_FORCE_COLOR")


def color_enabled(stream=None, env=None) -> bool:
    """True when ANSI colour is welcome on *stream* (default stdout)."""
    env = os.environ if env is None else env
    if "NO_COLOR" in env:
        return False
    if env.get("TERM") == "dumb":
        return False
    if env.get("CLICOLOR") == "0":
        return False
    if any(env.get(name) not in (None, "", "0") for name in _FORCE_VARS):
        return True
    stream = sys.stdout if stream is None else stream
    try:
        return bool(stream.isatty())
    except Exception:  # noqa: BLE001 — a stream without isatty is a pipe
        return False


def terminal_width(stream=None, env=None) -> int:
    """Usable width: the terminal's, clamped to [40, 80]."""
    env = os.environ if env is None else env
    width = None
    columns = env.get("COLUMNS")
    if columns and str(columns).isdigit():
        width = int(columns)
    if not width:
        try:
            width = shutil.get_terminal_size().columns
        except Exception:  # noqa: BLE001
            width = MAX_WIDTH
    return max(HARD_MIN_WIDTH, min(MAX_WIDTH, width or MAX_WIDTH))


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def visible_len(text: str) -> int:
    return len(strip_ansi(text))


def truncate(text: str, width: int) -> str:
    """Plain-text truncate with an ellipsis; width is visible cols."""
    text = text or ""
    if width <= 0:
        return ""
    if visible_len(text) <= width:
        return text
    plain = strip_ansi(text)
    return plain[: max(0, width - 1)].rstrip() + "…" if width > 1 else "…"


def wrap(text: str, width: int = MAX_WIDTH, indent: str = INDENT,
         hanging: str | None = None) -> list[str]:
    """Wrap *text* to <= width cols; continuation lines use *hanging*
    (default: same as *indent*).  Long unbroken tokens (URLs, paths)
    are hard-split rather than allowed to overflow."""
    width = max(HARD_MIN_WIDTH, min(MAX_WIDTH, width))
    hanging = indent if hanging is None else hanging
    body = " ".join(str(text).split())
    if not body:
        return []
    return textwrap.wrap(
        body, width=width, initial_indent=indent,
        subsequent_indent=hanging, break_long_words=True,
        break_on_hyphens=False) or [indent + truncate(body, width)]


class Theme:
    """ANSI styling, or a no-op pass-through when colour is off."""

    def __init__(self, enabled: bool = False):
        self.enabled = bool(enabled)

    @classmethod
    def for_stream(cls, stream=None, env=None) -> Theme:
        return cls(color_enabled(stream, env))

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled or not text:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def accent(self, text: str) -> str:
        return self._wrap("36", text)

    def heading(self, text: str) -> str:
        return self._wrap("1;36", text)

    def success(self, text: str) -> str:
        return self._wrap("32", text)

    def warn(self, text: str) -> str:
        return self._wrap("33", text)

    def error(self, text: str) -> str:
        return self._wrap("31", text)


PLAIN = Theme(False)


def _resolve(theme: Theme | None, width: int | None) -> tuple[Theme, int]:
    return (PLAIN if theme is None else theme,
            terminal_width() if width is None else
            max(HARD_MIN_WIDTH, min(MAX_WIDTH, width)))


def rule(width: int | None = None, theme: Theme | None = None) -> str:
    """Dim horizontal separator, never wider than 80 cols."""
    theme, width = _resolve(theme, width)
    return theme.dim("─" * width)


def title(text: str, width: int | None = None,
          theme: Theme | None = None) -> list[str]:
    """Screen title + rule (no leading blank; caller spaces screens)."""
    theme, width = _resolve(theme, width)
    return [theme.bold(truncate(text, width)), rule(width, theme)]


def section(name: str, width: int | None = None,
            theme: Theme | None = None) -> list[str]:
    """Section header: blank line, NAME, dim rule.  The blank line is
    the spacing between sections; strip it for the first section of a
    screen if a title already provides separation."""
    theme, width = _resolve(theme, width)
    return ["", theme.heading(truncate(name.upper(), width)),
            rule(width, theme)]


def section_inline(name: str, width: int | None = None,
                   theme: Theme | None = None) -> str:
    """One-line section header (``NAME ─────``) for height-constrained
    menus like the provider selector, where a blank+rule per group
    would push rows off a small screen."""
    theme, width = _resolve(theme, width)
    name = truncate(name, width)
    fill = width - len(name) - 1
    if fill < 3:
        return theme.heading(name)
    return f"{theme.heading(name)} {theme.dim('─' * fill)}"


def kv(label: str, value, width: int | None = None,
       theme: Theme | None = None, label_w: int = LABEL_W) -> list[str]:
    """Aligned ``  Label:  value`` row(s); the value wraps with a
    hanging indent under the value column."""
    theme, width = _resolve(theme, width)
    head = f"{label}:"
    field = max(label_w, len(head) + 1)
    if len(INDENT) + field > width - 10:
        field = max(6, width - 10 - len(INDENT))
        if len(head) > field:
            head = truncate(head, field)
    prefix = INDENT + head.ljust(field)
    hanging = " " * len(prefix)
    lines = wrap(str(value), width, indent=prefix, hanging=hanging)
    if not lines:
        return [prefix.rstrip()]
    if theme.enabled:
        # Dim the label only; the value stays full strength.
        lines[0] = (INDENT + theme.dim(head.ljust(field))
                    + lines[0][len(prefix):])
    return lines


def kv_lines(pairs, width: int | None = None,
             theme: Theme | None = None) -> list[str]:
    """kv() for a list of (label, value), skipping empty values and
    widening the label column once so a section aligns as a block."""
    pairs = [(label, value) for label, value in pairs
             if value not in (None, "", [], {})]
    if not pairs:
        return []
    label_w = max([LABEL_W] + [len(label) + 2 for label, _ in pairs])
    lines: list[str] = []
    for label, value in pairs:
        lines += kv(label, value, width, theme, label_w=label_w)
    return lines


def align_free_lines(lines, width: int | None = None,
                     theme: Theme | None = None) -> list[str]:
    """Re-align free-form ``Label: value`` lines (e.g. hardware
    summarize()) into the kv column; lines without a short label are
    wrapped as notes.  Content is preserved, only spacing changes."""
    parsed = []
    for line in lines or []:
        text = str(line).strip()
        if not text:
            continue
        label, sep, value = text.partition(": ")
        if sep and 0 < len(label) <= 18 and len(label.split()) <= 2:
            parsed.append((label.strip(), value.strip()))
        else:
            parsed.append((None, text))
    label_w = max([LABEL_W] + [len(label) + 2
                               for label, _ in parsed if label])
    result: list[str] = []
    for label, value in parsed:
        if label:
            result += kv(label, value, width, theme, label_w=label_w)
        else:
            result += note(value, width, theme)
    return result


def note(text: str, width: int | None = None,
         theme: Theme | None = None) -> list[str]:
    """Dim explanatory line(s), indented under the section."""
    theme, width = _resolve(theme, width)
    return [theme.dim(line) for line in wrap(text, width)]


def warning(text: str, width: int | None = None,
            theme: Theme | None = None) -> list[str]:
    theme, width = _resolve(theme, width)
    lines = wrap(text, width, hanging=INDENT + "  ")
    return [theme.warn(line) for line in lines]


def error(text: str, width: int | None = None,
          theme: Theme | None = None) -> list[str]:
    theme, width = _resolve(theme, width)
    lines = wrap(text, width, hanging=INDENT + "  ")
    return [theme.error(line) for line in lines]


def actions(items, width: int | None = None,
            theme: Theme | None = None, hint: str | None = None) -> list[str]:
    """Actions footer: blank line, ``[I]nstall   [B]ack   [Q]uit``,
    then an optional dim hint (progressive disclosure: the hint is
    where 'nothing downloads until…' style reassurance lives)."""
    theme, width = _resolve(theme, width)
    line = INDENT + "   ".join(items)
    lines = ["", theme.bold(truncate(line, width))]
    if hint:
        lines += note(hint, width, theme)
    return lines


def option_rows(options, width: int | None = None,
                theme: Theme | None = None, numbered: bool = True,
                selected: int | None = None) -> list[str]:
    """Menu rows from [{label, detail}] dicts (or (label, detail)
    pairs).  Detail rides on the same line when it fits, otherwise
    drops to a dim continuation line under the label — the label the
    user is choosing between never gets truncated for detail.
    Numbered rows keep ``  1. label``; arrow rows keep ``> label`` /
    ``  label`` so existing parsers/tests keep working."""
    theme, width = _resolve(theme, width)
    opts = []
    for opt in options or []:
        if isinstance(opt, dict):
            opts.append((str(opt.get("label", "")), opt.get("detail")))
        else:
            label, detail = (list(opt) + [None])[:2]
            opts.append((str(label), detail))
    num_w = len(str(len(opts))) if numbered else 0
    lines: list[str] = []
    for i, (label, detail) in enumerate(opts):
        if numbered:
            prefix = f"{INDENT}{i + 1:>{num_w}}. "
        else:
            prefix = "> " if i == selected else "  "
        hanging = " " * len(prefix)
        detail = str(detail).strip() if detail else ""
        one_line = f"{prefix}{label}" + (f" — {detail}" if detail else "")
        if visible_len(one_line) <= width:
            row = [one_line]
        elif visible_len(prefix + label) <= width:
            row = [prefix + label]
            row += [theme.dim(line) for line in
                    wrap(detail, width, indent=hanging + "  ",
                         hanging=hanging + "  ")]
        else:
            row = wrap(label, width, indent=prefix, hanging=hanging)
            if detail:
                row += [theme.dim(line) for line in
                        wrap(detail, width, indent=hanging + "  ",
                             hanging=hanging + "  ")]
        if theme.enabled and not numbered and i == selected:
            row[0] = f"\033[1;36m{row[0]}\033[0m"
        elif theme.enabled and detail and len(row) == 1:
            head, sep, tail = row[0].partition(" — ")
            if sep:
                row[0] = head + theme.dim(sep + tail)
        lines += row
    return lines


__all__ = ["MAX_WIDTH", "MIN_WIDTH", "HARD_MIN_WIDTH", "INDENT", "LABEL_W", "Theme",
           "PLAIN", "color_enabled", "terminal_width", "strip_ansi",
           "visible_len", "truncate", "wrap", "rule", "title",
           "section", "section_inline", "kv", "kv_lines",
           "align_free_lines", "note", "warning", "error", "actions",
           "option_rows"]
