"""Clean interactive provider selector shared by the wizard and `atlas switch`.

Pure stdlib on purpose: the wizard and switch may run without the project
venv, so this must not depend on textual/rich. On a real TTY it is a small
raw-terminal menu (arrows / j / k, Enter, Esc back) redrawn in place and
erased on exit, so it never leaves a wall of text in the scrollback. On a
pipe / non-TTY it falls back to a compact numbered list with the SAME
stable numbering (1-17) the old menus used, so piped input and scripts
keep working; an env var (wizard: ``ATLAS_PROVIDER``) can drive it
non-interactively. Paid providers collapse behind "More providers…"
unless the current/default provider is paid, in which case the list
starts expanded with the cursor on it.

The default is always the CURRENT provider when one is configured (the
old menus hardcoded Kilo, so a Local user saw "17" in the list but "(5)"
in the prompt). Callers pass ``current_key``; fresh installs pass a
``default_key`` (Kilo) used only when nothing is configured yet.

Local discovery handoff (builder B/C): selecting Local in a caller should
first try :func:`run_local_discovery_handoff`, which lazily imports
``run_local_discovery`` from ``local_cli`` (then
``localmodels.discovery_browser`` / ``localmodels.browser``). Contract
for that function::

    run_local_discovery(repo_root, *, current_provider=None) -> str | None

It may accept any subset of those arguments (inspected, not guessed).
Return the chosen model id as a string, or ``None`` when the user backed
out. If no such function exists the handoff reports ``available=False``
and the caller falls back to its existing local flow.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

# Category order + headings (Dominic's grouping). Keys match the tier /
# category values already used by PROVIDER_MENU and the wizard groups.
CATEGORIES = (
    ("free", "FREE — API KEY REQUIRED"),
    ("no_api_key", "FREE — NO API KEY"),
    ("paid", "PAID — BILLED TO YOUR ACCOUNT"),
    ("local", "LOCAL MODELS"),
)
_CATEGORY_ORDER = {key: i for i, (key, _h) in enumerate(CATEGORIES)}

# One short line per provider; anything longer is truncated to the
# terminal width at render time. Keys not listed fall back to the
# caller's description.
SHORT_DESCRIPTIONS = {
    "openrouter": "50 req/day per API key",
    "nvidia": "generous free tier · slower",
    "dahl": "signup token grant",
    "inferaft": "DeepSeek V4.1 Flash · 5M tok/day",
    "kilo": "200 req/hour per IP",
    "openai": "GPT models",
    "anthropic": "Claude models",
    "google": "Gemini models",
    "xai": "Grok models",
    "deepseek": "DeepSeek models",
    "zai": "GLM models",
    "moonshot": "Kimi models",
    "minimax": "MiniMax models",
    "alibaba": "Qwen models",
    "mistral": "Mistral models",
    "cohere": "Command models",
    "local": "run on your own hardware",
}

# Flag aliases the CLI already accepts; accepted as typed input too.
ALIASES = {"gemini": "google", "kimi": "moonshot", "qwen": "alibaba"}

MORE_KEY = "__more__"
LESS_KEY = "__less__"


@dataclass(frozen=True)
class ProviderOption:
    key: str                 # provider slug, e.g. "openrouter"
    label: str               # "OpenRouter"
    description: str = ""
    category: str = "free"   # free | no_api_key | paid | local
    number: int | None = None   # stable menu number; default = position
    aliases: tuple = ()

    @property
    def short_description(self) -> str:
        return SHORT_DESCRIPTIONS.get(self.key) or self.description.rstrip(".")


@dataclass(frozen=True)
class Row:
    kind: str                # "option" | "more" | "less"
    option: ProviderOption | None = None

    @property
    def identity(self) -> str:
        return self.option.key if self.option else (
            MORE_KEY if self.kind == "more" else LESS_KEY)


@dataclass
class SelectorState:
    """Pure selector state machine — no I/O, unit-testable key by key."""

    options: list
    current_key: str | None = None    # configured provider, if any
    default_key: str | None = None    # used only when no current
    expanded: bool = False
    cursor: int = 0
    result: str | None = None         # chosen provider key
    cancelled: bool = False
    _numbers: dict = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.options = sorted(
            self.options,
            key=lambda o: _CATEGORY_ORDER.get(o.category, len(CATEGORIES)))
        for i, opt in enumerate(self.options, start=1):
            self._numbers[opt.key] = opt.number if opt.number else i
        # Default = current provider; the fresh-install default only
        # applies when nothing is configured. (Root cause of the old
        # "selecting 17 shows (5)" bug: the prompt default was hardcoded
        # to Kilo regardless of the configured provider.)
        if self.by_key(self.current_key) is None:
            self.current_key = None
        if self.by_key(self.default_key) is None:
            self.default_key = None
        target = self.current_key or self.default_key
        target_opt = self.by_key(target)
        if target_opt is not None and target_opt.category == "paid":
            self.expanded = True   # never hide the default behind "More"
        if target:
            self._move_cursor_to(target)

    # -- lookups ---------------------------------------------------------
    def by_key(self, key: str | None) -> ProviderOption | None:
        if not key:
            return None
        return next((o for o in self.options if o.key == key), None)

    def number_of(self, key: str) -> int:
        return self._numbers[key]

    @property
    def default_option(self) -> ProviderOption | None:
        return self.by_key(self.current_key or self.default_key)

    def paid_options(self) -> list:
        return [o for o in self.options if o.category == "paid"]

    # -- rows ------------------------------------------------------------
    def rows(self) -> list:
        """Visible selectable rows in category order, paid collapsed."""
        rows: list = []
        for cat, _heading in CATEGORIES:
            opts = [o for o in self.options if o.category == cat]
            if cat == "paid" and opts and not self.expanded:
                rows.append(Row("more"))
            else:
                rows.extend(Row("option", o) for o in opts)
                if cat == "paid" and opts and self.expanded:
                    rows.append(Row("less"))
        # Options in unknown categories still show, at the end.
        known = {c for c, _ in CATEGORIES}
        rows.extend(Row("option", o) for o in self.options
                    if o.category not in known)
        return rows

    @property
    def cursor_row(self) -> Row:
        rows = self.rows()
        self.cursor = max(0, min(self.cursor, len(rows) - 1)) if rows else 0
        return rows[self.cursor]

    def _move_cursor_to(self, identity: str) -> bool:
        for i, row in enumerate(self.rows()):
            if row.identity == identity:
                self.cursor = i
                return True
        return False

    # -- key handling ------------------------------------------------------
    def handle_key(self, key: str) -> bool:
        """Apply one normalised key. Returns True when finished."""
        if self.result is not None or self.cancelled:
            return True
        rows = self.rows()
        if not rows:
            self.cancelled = True
            return True
        key = key.lower()
        if key in ("down", "j"):
            self.cursor = (self.cursor + 1) % len(rows)
        elif key in ("up", "k"):
            self.cursor = (self.cursor - 1) % len(rows)
        elif key == "home":
            self.cursor = 0
        elif key == "end":
            self.cursor = len(rows) - 1
        elif key == "pagedown":
            self.cursor = min(self.cursor + 5, len(rows) - 1)
        elif key == "pageup":
            self.cursor = max(self.cursor - 5, 0)
        elif key == "m":
            self._toggle_more()
        elif key == "enter":
            row = self.cursor_row
            if row.kind == "more":
                self.expanded = True
                paid = self.paid_options()
                if paid:
                    self._move_cursor_to(paid[0].key)
            elif row.kind == "less":
                self.expanded = False
                self._move_cursor_to(MORE_KEY)
            else:
                self.result = row.option.key
                return True
        elif key in ("esc", "q", "ctrl-c", "ctrl-d"):
            # Esc/q backs out one level: expanded paid list collapses
            # first, a second press leaves the selector.
            row = self.cursor_row
            if self.expanded and (row.kind == "less" or (
                    row.option and row.option.category == "paid")):
                self.expanded = False
                self._move_cursor_to(MORE_KEY)
            else:
                self.cancelled = True
                return True
        return False

    def _toggle_more(self) -> None:
        if not self.paid_options():
            return
        identity = self.cursor_row.identity
        self.expanded = not self.expanded
        if not self._move_cursor_to(identity):
            # Cursor was on a now-hidden paid row (or More/Less itself).
            if self.expanded:
                self._move_cursor_to(self.paid_options()[0].key)
            else:
                self._move_cursor_to(MORE_KEY)

    # -- typed (fallback) input --------------------------------------------
    def parse_input(self, text: str) -> tuple:
        """Parse one fallback line.

        Returns ("select", key) | ("default", key) | ("expand",) |
        ("collapse",) | ("back",) | ("invalid", message).
        Numbers are the stable menu numbers, accepted even while the
        paid list is collapsed; slugs, labels and CLI aliases work too.
        """
        raw = (text or "").strip()
        if not raw:
            default = self.default_option
            return ("default", default.key) if default else ("back",)
        low = raw.lower()
        if low in ("q", "quit", "back", "exit", "b", "esc"):
            if self.expanded:
                return ("collapse",)
            return ("back",)
        if low in ("m", "more", "more providers", "more providers…",
                   "more providers..."):
            return ("collapse",) if self.expanded else ("expand",)
        if low in ("less", "fewer", "fewer providers"):
            return ("collapse",)
        if raw.isdigit():
            num = int(raw)
            for opt in self.options:
                if self._numbers[opt.key] == num:
                    return ("select", opt.key)
            return ("invalid", f"no provider {num}")
        key = ALIASES.get(low, low)
        for opt in self.options:
            names = {opt.key, opt.label.lower()} | {a.lower() for a in opt.aliases}
            if key in names or low in names:
                return ("select", opt.key)
        return ("invalid", f"unknown provider {raw!r}")


# ---------------------------------------------------------------------------
# Rendering (plain text = snapshot/test surface; ansi = TTY surface)
# ---------------------------------------------------------------------------

_LABEL_W = 17


def _truncate(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)].rstrip() + "…" if width > 1 else "…"


def _more_description(state: SelectorState) -> str:
    paid = state.paid_options()
    if not paid:
        return ""
    head = ", ".join(o.label for o in paid[:3])
    rest = len(paid) - 3
    return head + (f" +{rest}" if rest > 0 else "")


def render(state: SelectorState, *, title: str = "Provider",
           width: int = 80, numbered: bool = False, ansi: bool = False,
           back_label: str = "back") -> str:
    """Render the selector as plain (or ANSI-styled) text, <= width cols."""
    width = max(40, width)
    bold = "\033[1m" if ansi else ""
    dim = "\033[2m" if ansi else ""
    cyan = "\033[36m" if ansi else ""
    green = "\033[32m" if ansi else ""
    reset = "\033[0m" if ansi else ""

    if numbered:
        lines = [f"{bold}{title}{reset}"]
    else:
        hint = f"↑↓ move · Enter select · Esc {back_label}"
        lines = [_truncate(f"{title}  {hint}", width)]
        if ansi:
            shown_title = _truncate(title, max(10, width - len(hint) - 2))
            lines = [f"{bold}{shown_title}{reset}  {dim}{hint}{reset}"]

    rows = state.rows()
    cursor_identity = state.cursor_row.identity if rows else None
    # Group rows under their category heading, in order.
    grouped: list = []
    for cat, heading in CATEGORIES:
        cat_rows = [r for r in rows
                    if (r.kind in ("more", "less") and cat == "paid")
                    or (r.option and r.option.category == cat)]
        if cat_rows:
            grouped.append((heading, cat_rows))
    known = {c for c, _ in CATEGORIES}
    extra = [r for r in rows if r.option and r.option.category not in known]
    if extra:
        # Generic choose() lists (category="") render with no heading.
        grouped.append(("" if all(not r.option.category for r in extra)
                        else "OTHER", extra))

    # Label column: fixed for providers; generic choose() lists with
    # longer labels (model names) widen it, descriptions truncating.
    label_w = _LABEL_W
    for _heading, cat_rows in grouped:
        for row in cat_rows:
            if row.option:
                label_w = max(label_w, min(len(row.option.label), width - 12))

    for heading, cat_rows in grouped:
        if heading:
            lines.append(f"{bold}{heading}{reset}" if ansi else heading)
        for row in cat_rows:
            if row.kind == "more":
                label, desc = "More providers…", _more_description(state)
                paid = state.paid_options()
                num = (f"{state.number_of(paid[0].key)}-"
                       f"{state.number_of(paid[-1].key)}") if paid else "m"
                current = False
            elif row.kind == "less":
                label, desc, num, current = "Fewer providers…", "", "m", False
            else:
                label = row.option.label
                desc = row.option.short_description
                num = str(state.number_of(row.option.key))
                current = row.option.key == state.current_key
            suffix = "  ● current" if current else ""
            if numbered:
                prefix = f"{num:>6}  "
            else:
                prefix = "❯ " if row.identity == cursor_identity else "  "
            budget = width - len(prefix) - label_w - len(suffix)
            desc = _truncate(desc, budget)
            label = _truncate(label, label_w)
            plain = f"{prefix}{label:<{label_w}}{desc}{suffix}".rstrip()
            if not ansi:
                lines.append(plain)
            else:
                style = f"{bold}{cyan}" if row.identity == cursor_identity else ""
                cur = f"  {green}● current{reset}" if current else ""
                lines.append(
                    f"{style}{prefix}{label:<{label_w}}{reset}"
                    f"{dim}{desc}{reset}{cur}".rstrip())
    return "\n".join(lines)


def _fallback_prompt(state: SelectorState, *, title: str,
                     back_label: str) -> str:
    default = state.default_option
    parts = []
    if default:
        marker = " (current)" if default.key == state.current_key else ""
        parts.append(f"Enter = {default.label}{marker}")
    if state.paid_options():
        parts.append("m = fewer" if state.expanded else "m = more")
    parts.append(f"q = {back_label}")
    return f"{title} [{', '.join(parts)}]: "


# ---------------------------------------------------------------------------
# Terminal I/O
# ---------------------------------------------------------------------------

def decode_key(data: bytes) -> str:
    """Normalise one raw keypress byte-sequence to a key name."""
    if not data:
        return "esc"
    if data in (b"\r", b"\n"):
        return "enter"
    if data == b"\x03":
        return "ctrl-c"
    if data == b"\x04":
        return "ctrl-d"
    if data in (b"\x1b[A", b"\x1bOA"):
        return "up"
    if data in (b"\x1b[B", b"\x1bOB"):
        return "down"
    if data in (b"\x1b[H", b"\x1bOH", b"\x1b[1~"):
        return "home"
    if data in (b"\x1b[F", b"\x1bOF", b"\x1b[4~"):
        return "end"
    if data == b"\x1b[5~":
        return "pageup"
    if data == b"\x1b[6~":
        return "pagedown"
    if data.startswith(b"\x1b"):
        return "esc"
    try:
        return data.decode("utf-8", "ignore").lower()
    except Exception:
        return ""


def _read_key_posix(fd: int) -> str:
    import select as _select
    data = os.read(fd, 1)
    if not data:
        return "ctrl-d"
    if data == b"\x1b":
        # Escape alone = back; a following sequence = arrow/function key.
        # Poll briefly so a bare Esc is not swallowed waiting for more.
        seq = data
        for _ in range(5):
            ready, _, _ = _select.select([fd], [], [], 0.05)
            if not ready:
                break
            seq += os.read(fd, 1)
            if seq[-1:] in b"ABCDHF~" and len(seq) >= 3:
                break
        return decode_key(seq)
    return decode_key(data)


def _read_key_windows() -> str:  # pragma: no cover - exercised on Windows
    import msvcrt
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        code = msvcrt.getwch()
        return {"H": "up", "P": "down", "G": "home", "O": "end",
                "I": "pageup", "Q": "pagedown"}.get(code, "esc")
    if ch in ("\r", "\n"):
        return "enter"
    if ch == "\x1b":
        return "esc"
    if ch == "\x03":
        return "ctrl-c"
    return ch.lower()


def _run_tty(state: SelectorState, *, title: str, back_label: str,
             stdin, stdout) -> str | None:
    """Raw-terminal menu: redraw in place, erase on exit."""
    try:
        width = os.get_terminal_size(stdout.fileno()).columns
    except Exception:
        width = 80
    if width < 40:      # degenerate PTY size (0 cols) -> assume 80
        width = 80
    ansi = not os.environ.get("NO_COLOR")
    use_color = ansi and os.environ.get("TERM", "") != "dumb"
    prev_lines = 0

    def draw() -> None:
        nonlocal prev_lines
        text = render(state, title=title, width=width, ansi=use_color,
                      back_label=back_label)
        lines = text.split("\n")
        out = []
        if prev_lines:
            out.append(f"\033[{prev_lines - 1}A")   # back to first line
        for i, line in enumerate(lines):
            out.append("\r\033[2K" + line)
            if i < len(lines) - 1:
                out.append("\n")
        # If the menu shrank (collapse), clear the leftover lines.
        for _ in range(prev_lines - len(lines)):
            out.append("\n\r\033[2K")
        if prev_lines > len(lines):
            out.append(f"\033[{prev_lines - len(lines)}A")
        stdout.write("".join(out))
        stdout.flush()
        prev_lines = len(lines)

    def erase() -> None:
        if prev_lines:
            stdout.write(f"\r\033[{prev_lines - 1}A")
            for i in range(prev_lines):
                stdout.write("\r\033[2K")
                if i < prev_lines - 1:
                    stdout.write("\n")
            stdout.write(f"\r\033[{prev_lines - 1}A")
        stdout.write("\033[?25h")   # show cursor
        stdout.flush()

    stdout.write("\033[?25l")       # hide cursor while navigating
    try:
        if os.name == "nt":  # pragma: no cover - Windows only
            draw()
            while not state.handle_key(_read_key_windows()):
                draw()
        else:
            import termios
            import tty
            fd = stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd)
                draw()
                while not state.handle_key(_read_key_posix(fd)):
                    draw()
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except (KeyboardInterrupt, EOFError):
        state.cancelled = True
    finally:
        erase()
    return None if state.cancelled else state.result


def _run_fallback(state: SelectorState, *, title: str, back_label: str,
                  input_fn: Callable, output: Callable) -> str | None:
    """Compact numbered list for pipes / non-TTY / dumb terminals."""
    try:
        width = os.get_terminal_size().columns
    except Exception:
        width = 80
    if width < 40:
        width = 80
    output(render(state, title=title, width=min(width, 100),
                  numbered=True, back_label=back_label))
    while True:
        try:
            raw = input_fn(_fallback_prompt(state, title=title,
                                            back_label=back_label))
        except (EOFError, KeyboardInterrupt, OSError):
            return None
        action = state.parse_input(raw)
        if action[0] in ("select", "default"):
            return action[1]
        if action[0] == "back":
            return None
        if action[0] in ("expand", "collapse"):
            state.expanded = action[0] == "expand"
            output(render(state, title=title, width=min(width, 100),
                          numbered=True, back_label=back_label))
            continue
        output(f"  {action[1]} — number, name, m, or q")


def select_provider(options: Iterable[ProviderOption], *,
                    current_key: str | None = None,
                    default_key: str | None = None,
                    title: str = "Provider",
                    back_label: str = "back",
                    env_var: str | None = None,
                    environ: dict | None = None,
                    input_fn: Callable | None = None,
                    output: Callable | None = None,
                    stdin=None, stdout=None) -> str | None:
    """Pick a provider key, or None when the user backs out / EOF.

    TTY stdin+stdout gets the arrow-key menu; anything else (pipe,
    redirect, TERM=dumb, ATLAS_NO_TTY=1) gets the compact numbered
    fallback. ``env_var`` (e.g. ATLAS_PROVIDER) short-circuits both
    when set to a valid provider slug/alias.
    """
    # Resolved at call time (not def time) so tests can monkeypatch
    # builtins.input / builtins.print.
    input_fn = input if input_fn is None else input_fn
    output = print if output is None else output
    state = SelectorState(list(options), current_key=current_key,
                          default_key=default_key)
    if not state.options:
        return None
    env = os.environ if environ is None else environ
    if env_var and env.get(env_var):
        action = state.parse_input(env[env_var])
        if action[0] == "select":
            opt = state.by_key(action[1])
            output(f"{title}: {opt.label} (from {env_var})")
            return action[1]
        output(f"  ignoring invalid {env_var}={env[env_var]!r}")

    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    is_tty = False
    try:
        is_tty = bool(stdin.isatty() and stdout.isatty())
    except Exception:
        is_tty = False
    if is_tty and env.get("TERM") != "dumb" and not env.get("ATLAS_NO_TTY"):
        try:
            return _run_tty(state, title=title, back_label=back_label,
                            stdin=stdin, stdout=stdout)
        except Exception:
            # Raw-terminal setup failed (odd SSH client, no termios):
            # the numbered fallback always works.
            state.result, state.cancelled = None, False
    return _run_fallback(state, title=title, back_label=back_label,
                         input_fn=input_fn, output=output)


def choose(title: str, options, *, default_index: int = 0,
           back_label: str = "back", input_fn: Callable | None = None,
           output: Callable | None = None,
           stdin=None, stdout=None, environ: dict | None = None,
           ) -> int | None:
    """Generic list picker for other flows (e.g. the local browser).

    ``options`` items may be strings ("Label" or "Label — detail"),
    (label, detail) pairs, or dicts with label/detail keys. Returns the
    chosen index, or None on Esc/q/EOF. Same TTY arrows / piped
    numbered fallback as the provider selector.
    """
    input_fn = input if input_fn is None else input_fn
    output = print if output is None else output
    opts = []
    for i, item in enumerate(options):
        if isinstance(item, dict):
            label = str(item.get("label") or item.get("value") or i)
            desc = str(item.get("detail") or item.get("description") or "")
        elif isinstance(item, (tuple, list)):
            label = str(item[0])
            desc = str(item[1]) if len(item) > 1 else ""
        else:
            label, _, desc = str(item).partition(" — ")
        opts.append(ProviderOption(str(i), label, desc, category="",
                                   number=i + 1))
    if not opts:
        return None
    default_index = max(0, min(default_index, len(opts) - 1))
    state = SelectorState(opts, default_key=str(default_index))
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    env = os.environ if environ is None else environ
    try:
        is_tty = bool(stdin.isatty() and stdout.isatty())
    except Exception:
        is_tty = False
    key = None
    if is_tty and env.get("TERM") != "dumb" and not env.get("ATLAS_NO_TTY"):
        try:
            key = _run_tty(state, title=title, back_label=back_label,
                           stdin=stdin, stdout=stdout)
        except Exception:
            state.result, state.cancelled = None, False
            key = _run_fallback(state, title=title, back_label=back_label,
                                input_fn=input_fn, output=output)
    else:
        key = _run_fallback(state, title=title, back_label=back_label,
                            input_fn=input_fn, output=output)
    return int(key) if key is not None else None


# ---------------------------------------------------------------------------
# Local discovery handoff (interface for builder B/C)
# ---------------------------------------------------------------------------

class LocalDiscoveryResult(NamedTuple):
    available: bool            # a run_local_discovery function exists
    model: str | None       # chosen model id; None = user backed out
    error: str = ""


def run_local_discovery_handoff(repo_root, *,
                                current_provider: str | None = None,
                                ) -> LocalDiscoveryResult:
    """Try the local discovery browser; never raise.

    Lazily imports ``run_local_discovery`` from ``local_cli``, then
    ``localmodels.discovery_browser``, then ``localmodels.browser``.
    The function may accept any subset of ``(repo_root,
    current_provider=...)`` — its signature is inspected. It must
    return a model-id string, or None when the user backed out.
    ``available=False`` means: no such function (or it raised) — the
    caller should use its existing local flow.
    """
    repo_root = Path(repo_root)
    bin_dir = str(repo_root / "atlas" / "bin")
    added = bin_dir not in sys.path and Path(bin_dir).is_dir()
    if added:
        sys.path.insert(0, bin_dir)
    fn = None
    try:
        import importlib
        for mod_name in ("local_cli", "localmodels.discovery_browser",
                         "localmodels.browser"):
            try:
                mod = importlib.import_module(mod_name)
            except Exception:
                continue
            fn = getattr(mod, "run_local_discovery", None)
            if callable(fn):
                break
            fn = None
    finally:
        if added:
            try:
                sys.path.remove(bin_dir)
            except ValueError:
                pass
    if fn is None:
        return LocalDiscoveryResult(False, None)
    try:
        import inspect
        params = inspect.signature(fn).parameters
        kwargs = {}
        args = []
        if "repo_root" in params or any(
                p.kind == inspect.Parameter.VAR_POSITIONAL
                for p in params.values()):
            args.append(repo_root)
        if "current_provider" in params:
            kwargs["current_provider"] = current_provider
        result = fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001 — fall back, never block switch
        return LocalDiscoveryResult(False, None, f"{type(e).__name__}: {e}")
    if isinstance(result, str) and result.strip():
        return LocalDiscoveryResult(True, result.strip())
    if isinstance(result, dict):
        model = result.get("model") or result.get("id") or result.get("preset")
        if model:
            return LocalDiscoveryResult(True, str(model))
    model = getattr(result, "model", None)
    if isinstance(model, str) and model.strip():
        return LocalDiscoveryResult(True, model.strip())
    return LocalDiscoveryResult(True, None)
