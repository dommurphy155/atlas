"""Interactive local-model browser: the menu Dominic actually sees when
he picks LOCAL MODELS.

    Recommended for this machine / Browse popular / Search Hugging Face /
    Hugging Face URL / GGUF URL / Local GGUF path /
    Connect existing server / Back

Every flow ends in a ``descriptor`` dict (see descriptor.py) or Back.
Nothing here downloads, installs or writes config — deployment (Builder
C) consumes the descriptor.  Estimates are always labelled estimated;
fit tags for arbitrary HF files are labelled rough (no architecture/KV
data for uncatalogued repos).

Prompt abstraction (so Builder A's arrow selector can drop in):
a prompt object provides
  choose(title, options) -> value | BACK
      options: [{"label": str, "detail": str|None, "value": any}, ...]
      A "Back" entry is appended by the prompt when allow_back=True.
  text(prompt, default=None) -> str   ("" = empty/cancelled entry)
  confirm(prompt, default=True) -> bool
  show(lines)                          (list[str] or str)
EOF / Ctrl-C raises BrowserCancelled.
``prompt_from_selector(module)`` adapts A's selector module if it
exposes choose/select/pick(title, labels); otherwise the built-in
ArrowPrompt (TTY, ↑/↓+Enter) or NumberedPrompt (non-TTY) is used.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from . import descriptor as descriptor_mod
from . import estimator
from . import hardware as hardware_mod
from .hf import HFClient, HFError, parse_hf_url
from .sources import probe_existing_server, validate_gguf_url, validate_local_path


def _load_theme():
    """Shared theme (atlas/bin/theme.py), however this module was
    imported; loaded by path if a foreign ``theme`` shadows it."""
    try:
        import theme as _t
        if hasattr(_t, "section"):
            return _t
    except ImportError:
        pass
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "theme.py"
    spec = importlib.util.spec_from_file_location("atlas_theme", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_theme = _load_theme()

GIB = 1024 ** 3
AGENT_MIN_CONTEXT = estimator.AGENT_MIN_CONTEXT


class _Back:
    def __repr__(self):
        return "BACK"


BACK = _Back()


class BrowserCancelled(Exception):
    """User hit EOF/Ctrl-C; caller returns to the previous screen."""


# --------------------------------------------------------------------------
# formatting helpers (pure, testable)
# --------------------------------------------------------------------------

def fmt_bytes(n) -> str:
    if not isinstance(n, (int, float)) or not n:
        return "size unknown"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


def fmt_count(n) -> str:
    if not isinstance(n, (int, float)):
        return "?"
    for suffix, scale in (("M", 1e6), ("k", 1e3)):
        if abs(n) >= scale:
            return f"{n / scale:.1f}{suffix}"
    return str(int(n))


_RATING_LABEL = {"runs_well": "runs well", "limitations": "runs with limits",
                 "not_recommended": "not recommended", "too_big": "too big"}


def pool_label(estimate: dict) -> str:
    """Full-GPU vs offload vs CPU, from an estimator result."""
    pool = ((estimate or {}).get("fit") or {}).get("pool")
    if pool == "vram":
        return "full GPU"
    if pool == "unified":
        return "unified memory"
    if pool == "ram_offload":
        frac = ((estimate or {}).get("fit") or {}).get(
            "gpu_weight_fraction")
        return (f"GPU+CPU offload (~{frac:.0%} on GPU)"
                if isinstance(frac, (int, float)) else "GPU+CPU offload")
    if pool == "cpu":
        return "CPU only"
    return "fit unknown"


def estimate_line(estimate: dict) -> str:
    est = estimate or {}
    bits = [_RATING_LABEL.get(est.get("rating"), est.get("rating") or "?"),
            pool_label(est)]
    decode = (est.get("est_decode_tok_s") or {}).get("value")
    if decode:
        bits.append(f"~{decode:g} tok/s decode (est.)")
    if est.get("agent_ready"):
        bits.append(f"agent-ready ≥{AGENT_MIN_CONTEXT // 1024}K")
    elif est.get("context", 0) >= AGENT_MIN_CONTEXT:
        bits.append("not agent-ready")
    return " · ".join(bits)


def rough_fit_tag(size_bytes, profile: dict) -> str:
    """Fit tag for an uncatalogued file: weights size vs pools only,
    labelled rough because KV/overhead/architecture are unknown."""
    if not isinstance(size_bytes, int) or not size_bytes:
        return "fit unknown (no size)"
    gpus = [g for g in (profile or {}).get("gpus") or []
            if isinstance(g, dict) and g.get("usable_for_compute", True)]
    ram = ((profile or {}).get("ram") or {}).get("total_bytes") or 0
    usable_ram = max(0, ram - max(4 * GIB, ram // 4)) if ram else 0
    for gpu in gpus:
        mem = gpu.get("memory") or {}
        usable = mem.get("usable_bytes") or mem.get("total_bytes") or 0
        kind = mem.get("kind")
        if kind in ("unified", "shared"):
            if size_bytes <= 0.75 * usable:
                return "fits unified memory (rough)"
            if size_bytes <= usable:
                return "tight in unified memory (rough)"
        elif usable and size_bytes <= 0.92 * usable:
            return "fits GPU fully (rough)"
        elif usable and size_bytes <= usable + usable_ram:
            return "GPU+CPU offload (rough)"
    if usable_ram and size_bytes <= usable_ram:
        return "CPU/RAM only (rough)"
    if ram and size_bytes <= ram:
        return "barely fits RAM (rough)"
    return "too big for this machine (rough)"


def recommendations(entries, profile: dict, limit: int = 5,
                    context: int = AGENT_MIN_CONTEXT) -> list[dict]:
    """~5 catalogue picks for this host: agent-ready + rating dominate,
    then coding tier, tool-calling, size (bigger within fit is usually
    better), decode sanity.  If the best GPU+CPU-offload agent model
    didn't make the cut it replaces the last pick, labelled as offload,
    so the user sees the stretch option.  Returns rated rows
    {entry, quant, estimate}."""
    # Prefer the dedicated recommendation ranker when present (diverse,
    # explained shortlist); fall back to the scorer below.
    try:
        from . import recommend as _recommend
        rows = _recommend.recommend(profile, entries, limit=limit)
    except Exception:
        rows = None
    if rows:
        by_id = {e.get("id"): e for e in entries or []}
        picks = []
        for row in rows:
            entry = by_id.get(row.get("id"))
            if entry is None:
                continue
            quant = next((q for q in entry.get("quants") or []
                          if q.get("name") == row.get("quant")), None)
            if quant is None:
                continue
            picks.append({"entry": entry, "quant": quant,
                          "estimate": row.get("estimate") or {},
                          "reasons": row.get("reasons") or []})
        if picks:
            return picks
    rated = estimator.rate_catalogue(entries, profile, context=context,
                                     show_all=True)
    rating_rank = {"runs_well": 3, "limitations": 2,
                   "not_recommended": 1, "too_big": 0}
    coding_rank = {"excellent": 5, "high": 4, "good": 3, "medium": 2,
                   "low": 1}
    tool_rank = {"native": 3, "template": 2, "weak": 1, "none": 0}

    def score(row):
        entry, est = row["entry"], row["estimate"]
        decode = (est.get("est_decode_tok_s") or {}).get("value") or 0
        params_b = (entry.get("params_total") or 0) / 1e9
        return (rating_rank.get(est["rating"], 0) * 100
                + (40 if est.get("agent_ready") else 0)
                + coding_rank.get(entry.get("coding_tier"), 0) * 8
                + tool_rank.get((entry.get("tool_calling") or {})
                                .get("level"), 0) * 5
                + min(params_b, 32) * 1.5
                + min(decode, 40) * 0.2)

    usable = [r for r in rated if r["estimate"]["rating"] != "too_big"]
    pool = usable or rated
    ranked = sorted(pool, key=score, reverse=True)
    picks = ranked[:limit]
    offload = next((r for r in ranked
                    if r["estimate"]["fit"]["pool"] == "ram_offload"
                    and r["estimate"].get("agent_ready")
                    and r not in picks), None)
    if offload is not None and len(picks) == limit and limit > 1:
        picks = picks[:-1] + [offload]
    return picks


# --------------------------------------------------------------------------
# prompts
# --------------------------------------------------------------------------

class NumberedPrompt:
    """Non-TTY / fallback prompt: numbered list, type a number, b=back."""

    def __init__(self, input_fn=input, output_fn=print):
        self.input_fn = input_fn
        self.output_fn = output_fn

    def show(self, lines):
        if isinstance(lines, str):
            lines = lines.splitlines()
        for line in lines or []:
            self.output_fn(line)

    def choose(self, title, options, allow_back=True):
        opts = list(options)
        while True:
            width = _theme.terminal_width()  # re-read: resize-safe
            for line in _theme.wrap(title, width, indent="",
                                    hanging="  "):
                self.output_fn(line)
            for line in _theme.option_rows(opts, width):
                self.output_fn(line)
            if allow_back:
                num_w = len(str(len(opts)))
                self.output_fn(f"  {'b':>{num_w}}. Back")
            try:
                raw = self.input_fn("> ").strip().lower()
            except (EOFError, KeyboardInterrupt) as e:
                raise BrowserCancelled from e
            if allow_back and raw in ("b", "back", "q", ""):
                self.output_fn(_menu_summary(title, None, width))
                return BACK
            if raw.isdigit() and 1 <= int(raw) <= len(opts):
                chosen = opts[int(raw) - 1]
                self.output_fn(_menu_summary(title, chosen["label"],
                                             width))
                return chosen["value"]
            self.output_fn("  Type a number"
                           + (" or b for back." if allow_back else "."))

    def text(self, prompt, default=None):
        suffix = f" [{default}]" if default else ""
        try:
            raw = self.input_fn(f"{prompt}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt) as e:
            raise BrowserCancelled from e
        return raw or (default or "")

    def confirm(self, prompt, default=True):
        hint = "Y/n" if default else "y/N"
        try:
            raw = self.input_fn(f"{prompt} [{hint}] ").strip().lower()
        except (EOFError, KeyboardInterrupt) as e:
            raise BrowserCancelled from e
        if not raw:
            return default
        return raw in ("y", "yes")


def _menu_summary(title, label, width, ansi=False) -> str:
    """One line that remains after a menu: ``✓ Title: Label`` (or
    ``↩ Title: back``), matching selector._summary_line."""
    th = _theme.Theme(ansi)
    if label is not None:
        text = _theme.truncate(f"✓ {title.rstrip(':')}: {label}", width)
        return th.success(text[:1]) + text[1:] if ansi else text
    return th.dim(_theme.truncate(f"↩ {title.rstrip(':')}: back", width))


def render_menu(title, options, selected: int, allow_back=True,
                width: int | None = None, ansi: bool = False) -> list[str]:
    """Arrow menu lines: title, rows (detail wraps under its label
    rather than overflowing), Back, dim key hint.  <= 80 cols."""
    th = _theme.Theme(ansi)
    width = _theme.terminal_width() if width is None else width
    lines = [th.bold(_theme.truncate(title, width))]
    lines += _theme.option_rows(options, width, th, numbered=False,
                                 selected=selected)
    if allow_back:
        marker = ">" if selected == len(options) else " "
        back = f"{marker} Back"
        lines.append(f"\033[1;36m{back}\033[0m"
                     if ansi and selected == len(options) else back)
    lines.append(th.dim(_theme.truncate(
        "(↑/↓ + Enter, Esc = back)", width)))
    return lines


def parse_key(data: bytes) -> str:
    """Raw terminal bytes -> up/down/enter/back/other."""
    if data in (b"\x1b[A", b"\x1bOA", b"k"):
        return "up"
    if data in (b"\x1b[B", b"\x1bOB", b"j"):
        return "down"
    if data in (b"\r", b"\n"):
        return "enter"
    if data in (b"\x1b", b"q", b"b", b"\x03"):
        return "back"
    return "other"


class ArrowPrompt(NumberedPrompt):
    """Arrow-key menu on a real TTY; falls back to numbered otherwise."""

    def __init__(self, stdin=None, stdout=None):
        super().__init__()
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout

    def _is_tty(self):
        try:
            return self.stdin.isatty() and self.stdout.isatty()
        except Exception:
            return False

    def choose(self, title, options, allow_back=True):
        if not self._is_tty():
            return super().choose(title, options, allow_back)
        try:
            import termios
            import tty
        except ImportError:
            return super().choose(title, options, allow_back)
        opts = list(options)
        total = len(opts) + (1 if allow_back else 0)
        selected = 0
        fd = self.stdin.fileno()
        old = termios.tcgetattr(fd)
        prev_lines = 0
        prev_width = None
        result = BACK
        cancelled = False

        def term_size():
            try:
                size = os.get_terminal_size(self.stdout.fileno())
                cols, rows = size.columns, size.lines
            except Exception:
                cols, rows = 80, 24
            return (cols if cols >= 24 else 80,
                    rows if rows >= 6 else 24)

        def draw():
            # Redraw in place, clearing each line (no stale trailing
            # text). Size is re-read every draw; on a width change the
            # old menu is left in the scrollback and a fresh one drawn
            # below it, rather than cursoring up over reflowed lines
            # and clearing information above the menu. A menu taller
            # than the screen is windowed around the cursor row.
            nonlocal prev_lines, prev_width
            cols, rows = term_size()
            width = min(_theme.MAX_WIDTH, cols)
            ansi = _theme.color_enabled(self.stdout)
            lines = render_menu(title, opts, selected, allow_back,
                                width=width, ansi=ansi)
            max_lines = max(6, rows - 1)
            if len(lines) > max_lines:
                head, body = lines[:1], lines[1:]
                cursor = next((i for i, line in enumerate(body)
                               if _theme.strip_ansi(line)
                               .startswith(">")), 0)
                room = max_lines - len(head)
                start = min(max(0, cursor - room + 1),
                            max(0, len(body) - room))
                lines = head + body[start:start + room]
            out = []
            if prev_lines and (width != prev_width
                               or prev_lines > rows - 1):
                out.append("\r\n")
                prev_lines = 0
            if prev_lines:
                out.append(f"\x1b[{prev_lines - 1}A")
            for i, line in enumerate(lines):
                out.append("\r\x1b[2K" + line)
                if i < len(lines) - 1:
                    out.append("\r\n")
            for _ in range(prev_lines - len(lines)):
                out.append("\r\n\r\x1b[2K")
            if prev_lines > len(lines):
                out.append(f"\x1b[{prev_lines - len(lines)}A")
            self.stdout.write("".join(out))
            self.stdout.flush()
            prev_lines = len(lines)
            prev_width = width

        def finish(label):
            # Collapse the menu to its summary line; clear nothing
            # above it. After a resize the menu stays in scrollback
            # and the summary is appended below it.
            cols, rows = term_size()
            width = min(_theme.MAX_WIDTH, cols)
            summary = _menu_summary(
                title, label, width,
                ansi=_theme.color_enabled(self.stdout))
            out = []
            if prev_lines and width == prev_width \
                    and prev_lines <= rows - 1:
                out.append(f"\r\x1b[{prev_lines - 1}A")
                for i in range(prev_lines):
                    out.append("\r\x1b[2K")
                    if i < prev_lines - 1:
                        out.append("\r\n")
                out.append(f"\r\x1b[{prev_lines - 1}A")
                out.append("\r\x1b[2K" + summary + "\r\n")
            else:
                out.append("\r\n" + summary + "\r\n")
            out.append("\x1b[?25h")
            self.stdout.write("".join(out))
            self.stdout.flush()

        try:
            tty.setraw(fd)
            self.stdout.write("\x1b[?25l")
            draw()
            while True:
                # os.read, not stdin.buffer: the buffered reader would
                # swallow the "[B" of an arrow key, leaving select()
                # nothing to peek at and Esc-as-Back misfiring.
                data = os.read(fd, 1)
                if not data:            # EOF: cancel, never spin
                    cancelled = True
                    break
                if data == b"\x1b":
                    # Peek for an escape sequence without blocking long.
                    import select
                    if select.select([fd], [], [], 0.05)[0]:
                        data += os.read(fd, 2)
                if data in (b"\r", b"\n"):
                    # CRLF Enter (iPad SSH): swallow paired \n so it
                    # cannot answer the next line prompt as empty/default.
                    import select as _sel
                    if _sel.select([fd], [], [], 0.02)[0]:
                        os.read(fd, 1)
                action = parse_key(data)
                if action == "up":
                    selected = (selected - 1) % total
                elif action == "down":
                    selected = (selected + 1) % total
                elif action == "back":
                    break
                elif action == "enter":
                    if not (allow_back and selected == len(opts)):
                        result = opts[selected]["value"]
                    break
                else:
                    continue
                draw()
        except (EOFError, KeyboardInterrupt) as e:
            cancelled = True
            finish(None)
            raise BrowserCancelled from e
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        label = None
        if result is not BACK:
            # By index, not value: duplicate values must not borrow
            # another row's label for the summary line.
            label = opts[selected]["label"]
        finish(label)
        if cancelled:
            raise BrowserCancelled
        return result



class _SelectorAdapter(NumberedPrompt):
    """Adapt Builder A's selector module (choose/select/pick taking
    (title, labels) -> index|label|None) to the prompt protocol."""

    def __init__(self, module):
        super().__init__()
        self.fn = next(getattr(module, name) for name in
                       ("choose", "select", "pick")
                       if callable(getattr(module, name, None)))

    def choose(self, title, options, allow_back=True):
        labels = [o["label"] + (f" — {o['detail']}" if o.get("detail")
                                else "") for o in options]
        if allow_back:
            labels.append("Back")
        result = self.fn(title, labels)
        if result is None:
            return BACK
        if isinstance(result, int):
            if allow_back and result == len(options):
                return BACK
            return options[result]["value"]
        for opt in options:
            if result in (opt["label"], opt["value"]):
                return opt["value"]
        return BACK


def default_prompt():
    """A's selector if present, else arrows on TTY, else numbered."""
    # selector.py lives in atlas/bin, which may not be on sys.path when
    # localmodels is imported as a package from elsewhere.
    import os
    bin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    for mod_name in ("selector", "localmodels.selector"):
        try:
            __import__(mod_name)
            module = sys.modules[mod_name]
            if any(callable(getattr(module, n, None))
                   for n in ("choose", "select", "pick")):
                return _SelectorAdapter(module)
        except Exception:
            continue
    return ArrowPrompt()


# --------------------------------------------------------------------------
# browser flows
# --------------------------------------------------------------------------

class LocalModelBrowser:
    def __init__(self, profile: dict, prompt=None, entries=None,
                 hf_client=None, context: int = AGENT_MIN_CONTEXT,
                 existing_detector=None, url_validator=None,
                 path_validator=None, server_probe=None, confirm=True):
        self.profile = profile or {}
        self.prompt = prompt or default_prompt()
        self._entries = entries
        self.hf = hf_client or HFClient()
        self.context = context
        self._existing_detector = existing_detector
        self.url_validator = url_validator or validate_gguf_url
        self.path_validator = path_validator or validate_local_path
        self.server_probe = server_probe or probe_existing_server
        # confirm=False when deployment's summary screen is the confirm
        # step (run_local_discovery), avoiding a double confirmation.
        self.confirm = confirm

    # -- plumbing ---------------------------------------------------------
    @property
    def entries(self):
        if self._entries is None:
            from . import catalogue
            self._entries = catalogue.load_catalogue()["entries"]
        return self._entries

    def _show(self, lines):
        self.prompt.show(lines)

    def _error(self, message):
        self._show([f"  {message}"])

    # -- entry point ------------------------------------------------------
    def run(self):
        """Main menu loop.  Returns a descriptor dict, or None on Back
        from the top menu.  Raises BrowserCancelled on EOF/Ctrl-C."""
        width = _theme.terminal_width()
        th = _theme.Theme.for_stream()
        self._show(_theme.title("Local models — this machine", width, th)
                   + _theme.section("Hardware", width, th)[1:]
                   + _theme.align_free_lines(
                       hardware_mod.summarize(self.profile), width, th)
                   + _theme.note(
                       f"Agent models need ≥{AGENT_MIN_CONTEXT // 1024}K "
                       "context; estimates are labelled (est.).",
                       width, th)
                   + [""])
        flows = [
            ("recommended", "Recommended for this machine",
             "best catalogue picks for your hardware"),
            ("popular", "Browse popular",
             "catalogue + trending GGUF on Hugging Face"),
            ("search", "Search Hugging Face", "any GGUF repo"),
            ("hf_url", "Hugging Face URL", "paste a repo or file URL"),
            ("gguf_url", "GGUF URL", "direct link to a .gguf file"),
            ("path", "Local GGUF path", "a .gguf file already on disk"),
            ("existing", "Connect existing server",
             "llama-server / Ollama / LM Studio already running"),
        ]
        while True:
            choice = self.prompt.choose(
                "Choose a local model:",
                [{"label": label, "detail": detail, "value": key}
                 for key, label, detail in flows])
            if choice is BACK:
                return None
            descriptor = getattr(self, f"flow_{choice}")()
            if descriptor is BACK or descriptor is None:
                continue
            if not self.confirm or self._confirm_descriptor(descriptor):
                return descriptor

    def _confirm_descriptor(self, d: dict) -> bool:
        width = _theme.terminal_width()
        th = _theme.Theme.for_stream()
        model_pairs = [("Selected", f"{d['display_name']}"
                        + (f" {d['quant']}" if d.get("quant") else "")
                        + f"  [{d['source']}]")]
        if d.get("repo_id"):
            model_pairs.append(("Repo", d["repo_id"]))
        if d.get("filename"):
            extra = (f" (+{len(d['filenames']) - 1} shards)"
                     if len(d.get("filenames") or []) > 1 else "")
            model_pairs.append(("File", f"{d['filename']}{extra}"))
        if d.get("local_path"):
            model_pairs.append(("Path", d["local_path"]))
        if d.get("base_url"):
            model_pairs.append(
                ("Server", f"{d['base_url']}  model: {d['model_id']}"))
        if d.get("context_max"):
            model_pairs.append(("Native context",
                                f"{d['context_max']:,}"))
        licence = d.get("licence") or {}
        if licence.get("name"):
            model_pairs.append(
                ("Licence", licence["name"]
                 + (" (gated)" if d.get("gated") else "")))
        lines = _theme.section("Model", width, th)
        lines += _theme.kv_lines(model_pairs, width, th)
        estimate = []
        if d.get("size_bytes"):
            estimate.append(("Download size",
                             fmt_bytes(d["size_bytes"])))
        if d.get("estimate"):
            estimate.append(("Fit", estimate_line(d["estimate"])))
        if estimate:
            lines += _theme.section("Resource estimate", width, th)
            lines += _theme.kv_lines(estimate, width, th)
        for warning in d.get("warnings") or []:
            lines += _theme.warning(f"warning: {warning}", width, th)
        self._show(lines)
        errors = descriptor_mod.validate_descriptor(d)
        if errors:
            self._error("This selection is incomplete: "
                        + "; ".join(errors))
            return False
        verb = "Connect" if d["source"] == "existing" else "Use this model"
        return self.prompt.confirm(f"{verb}?", default=True)

    # -- catalogue flows --------------------------------------------------
    def _catalogue_option(self, row) -> dict:
        entry, quant, est = row["entry"], row["quant"], row["estimate"]
        size = sum(f.get("size_bytes") or 0
                   for f in quant.get("files") or []) or None
        return {"label": f"{entry['display_name']} {quant['name']}",
                "detail": f"{fmt_bytes(size)} · {estimate_line(est)}",
                "value": row}

    def _pick_catalogue_row(self, row):
        """Quant choice for one catalogue entry, then descriptor."""
        entry = row["entry"]
        options = []
        for quant in entry.get("quants") or []:
            est = estimator.estimate(entry, quant, self.profile,
                                     context=self.context)
            size = sum(f.get("size_bytes") or 0
                       for f in quant.get("files") or []) or None
            marker = " (recommended)" if quant is row["quant"] else ""
            options.append({
                "label": f"{quant['name']}{marker}",
                "detail": f"{fmt_bytes(size)} · {estimate_line(est)}",
                "value": (quant, est)})
        if len(options) > 1:
            choice = self.prompt.choose(
                f"{entry['display_name']} — choose quant:", options)
            if choice is BACK:
                return BACK
            quant, est = choice
        else:
            quant, est = row["quant"], row["estimate"]
        return descriptor_mod.from_catalogue(entry, quant, est)

    def flow_recommended(self):
        picks = recommendations(self.entries, self.profile, limit=5,
                                context=self.context)
        if not picks:
            self._error("No catalogue models to recommend.")
            return BACK
        width = _theme.terminal_width()
        th = _theme.Theme.for_stream()
        self._show(_theme.section("Model", width, th)
                   + _theme.note(
                       f"Recommended for this machine "
                       f"(context {self.context // 1024}K, "
                       "speeds estimated):", width, th))
        choice = self.prompt.choose(
            "Recommended:",
            [self._catalogue_option(row) for row in picks])
        if choice is BACK:
            return BACK
        return self._pick_catalogue_row(choice)

    def flow_popular(self):
        rated = estimator.rate_catalogue(self.entries, self.profile,
                                         context=self.context,
                                         show_all=True)
        options = []
        for row in rated[:12]:
            opt = self._catalogue_option(row)
            opt["label"] = f"[catalogue] {opt['label']}"
            opt["value"] = ("catalogue", row)
            options.append(opt)
        try:
            trending = self.hf.trending_gguf(limit=10)
            if trending.get("warning"):
                self._error(trending["warning"])
            for model in trending["results"]:
                options.append({
                    "label": f"[HF trending] {model['repo_id']}",
                    "detail": self._hf_detail(model),
                    "value": ("hf", model)})
        except HFError as e:
            self._error(f"Hugging Face trending unavailable: {e} "
                        "Showing catalogue only.")
        choice = self.prompt.choose("Browse popular:", options)
        if choice is BACK:
            return BACK
        kind, payload = choice
        if kind == "catalogue":
            return self._pick_catalogue_row(payload)
        return self._hf_repo_flow(payload["repo_id"], known=payload)

    # -- Hugging Face flows ----------------------------------------------
    def _hf_detail(self, model: dict) -> str:
        bits = [f"↓{fmt_count(model.get('downloads'))}",
                f"♥{fmt_count(model.get('likes'))}"]
        if model.get("params_total"):
            bits.append(f"{model['params_total'] / 1e9:.1f}B params")
        if model.get("licence"):
            bits.append(str(model["licence"]))
        if model.get("gated"):
            bits.append("gated")
        if model.get("last_modified"):
            bits.append(f"updated {str(model['last_modified'])[:10]}")
        return " · ".join(bits)

    def flow_search(self):
        query = self.prompt.text(
            "Search Hugging Face GGUF models (name, publisher or family)")
        if not query:
            return BACK
        try:
            result = self.hf.search_models(query, limit=20)
        except HFError as e:
            self._error(str(e))
            return BACK
        if result.get("warning"):
            self._error(result["warning"])
        if not result["results"]:
            self._error(f"No GGUF models found for {query!r}.")
            return BACK
        choice = self.prompt.choose(
            f"Results for {query!r} (by downloads):",
            [{"label": m["repo_id"], "detail": self._hf_detail(m),
              "value": m} for m in result["results"]])
        if choice is BACK:
            return BACK
        return self._hf_repo_flow(choice["repo_id"], known=choice)

    def flow_hf_url(self):
        url = self.prompt.text("Hugging Face repo or file URL (or org/name)")
        if not url:
            return BACK
        parsed = parse_hf_url(url)
        if not parsed:
            self._error("That is not a Hugging Face repo/file URL.")
            return BACK
        return self._hf_repo_flow(parsed["repo_id"],
                                  revision=parsed["revision"],
                                  filename=parsed["filename"])

    def _hf_repo_flow(self, repo_id, known=None, revision=None,
                      filename=None):
        try:
            info = self.hf.model_info(repo_id)
            model = {**(known or {}), **{k: v for k, v in
                                         info["model"].items()
                                         if v not in (None, [], "")}}
            if info.get("warning"):
                self._error(info["warning"])
            rev = revision or model.get("sha") or "main"
            grouped = self.hf.quant_groups(repo_id, rev)
            if grouped.get("warning"):
                self._error(grouped["warning"])
        except HFError as e:
            self._error(str(e))
            return BACK
        groups = [g for g in grouped["groups"] if not g["mmproj"]]
        mmproj = [g for g in grouped["groups"] if g["mmproj"]]
        width = _theme.terminal_width()
        th = _theme.Theme.for_stream()
        pairs = [("Repo", repo_id)]
        if model.get("architecture"):
            pairs.append(("Architecture", model["architecture"]))
        if model.get("context_max"):
            pairs.append(
                ("Native context", f"{model['context_max']:,}"
                 + (" (agent-ready)" if model["context_max"]
                    >= AGENT_MIN_CONTEXT else
                    " — below 32K, not agent-ready")))
        if mmproj:
            pairs.append(
                ("Vision", "projector available separately "
                           f"({fmt_bytes(mmproj[0]['size_bytes'])})"))
        lines = _theme.section("Model", width, th)
        lines += _theme.kv_lines(pairs, width, th)
        lines += _theme.note(self._hf_detail(model), width, th)
        if model.get("gated"):
            lines += _theme.warning(
                "warning: gated repo — needs HF token + "
                "licence acceptance to download.", width, th)
        self._show(lines)
        if not groups:
            self._error("No GGUF files in this repo.")
            return BACK
        if filename:
            match = [g for g in groups if any(
                f["filename"] == filename for f in g["files"])]
            if match:
                groups = match
            else:
                self._error(f"{filename} not in the repo listing; "
                            "showing all quants.")
        options = []
        for group in groups:
            label = group["quant"] or group["files"][0]["filename"]
            detail_bits = [fmt_bytes(group["size_bytes"]),
                           rough_fit_tag(group["size_bytes"], self.profile)]
            if group["split"]:
                detail_bits.append(f"{group['shard_count']} shards")
            if not group["complete"]:
                detail_bits.append("INCOMPLETE — missing shards")
            options.append({"label": label,
                            "detail": " · ".join(detail_bits),
                            "value": group})
        choice = self.prompt.choose(f"{repo_id} — choose quant:", options)
        if choice is BACK:
            return BACK
        if not choice["complete"]:
            self._error("That quant is missing shards in the repo and "
                        "cannot be installed.")
            return BACK
        return descriptor_mod.from_hf(model, choice)

    # -- direct source flows ----------------------------------------------
    def flow_gguf_url(self):
        url = self.prompt.text("Direct https URL to a .gguf file")
        if not url:
            return BACK
        validation = self.url_validator(url)
        for warning in validation.get("warnings") or []:
            self._error(f"warning: {warning}")
        if not validation["ok"]:
            for error in validation["errors"]:
                self._error(error)
            return BACK
        self._show([f"  {validation['filename']} · "
                    f"{fmt_bytes(validation['size_bytes'])} · "
                    f"{rough_fit_tag(validation['size_bytes'], self.profile)}"
                    + (" · GGUF magic verified"
                       if validation.get("magic_checked") else "")])
        return descriptor_mod.from_url(url, validation)

    def flow_path(self):
        path = self.prompt.text("Path to a .gguf file on this machine")
        if not path:
            return BACK
        validation = self.path_validator(path)
        for warning in validation.get("warnings") or []:
            self._error(f"warning: {warning}")
        if not validation["ok"]:
            for error in validation["errors"]:
                self._error(error)
            return BACK
        gguf = validation.get("gguf") or {}
        self._show([f"  {validation['filename']} · "
                    f"{fmt_bytes(validation['size_bytes'])} · "
                    f"{rough_fit_tag(validation['size_bytes'], self.profile)}"
                    + (f" · {gguf['architecture']}"
                       if gguf.get("architecture") else "")
                    + (f" · context {gguf['context_length']:,}"
                       if gguf.get("context_length") else "")])
        return descriptor_mod.from_path(validation["path"], validation)

    def flow_existing(self):
        detector = self._existing_detector
        if detector is None:
            from .probes import detect_existing_runtimes
            detector = detect_existing_runtimes
        try:
            found = detector()
        except Exception:  # noqa: BLE001 — detection is best-effort
            found = []
        options = []
        for server in found or []:
            models = server.get("models") or []
            options.append({
                "label": f"{server.get('kind')} at {server.get('base_url')}",
                "detail": (f"{len(models)} model(s): "
                           f"{', '.join(models[:3])}" if models
                           else "no models listed"),
                "value": ("detected", server)})
        options.append({"label": "Enter server URL manually",
                        "detail": "e.g. http://127.0.0.1:8080",
                        "value": ("manual", None)})
        choice = self.prompt.choose("Connect existing server:", options)
        if choice is BACK:
            return BACK
        kind, server = choice
        if kind == "manual":
            url = self.prompt.text("Server URL")
            if not url:
                return BACK
            probe = self.server_probe(url)
            for warning in probe.get("warnings") or []:
                self._error(f"warning: {warning}")
            if not probe["ok"]:
                for error in probe["errors"]:
                    self._error(error)
                return BACK
            server = {"kind": probe["kind"], "base_url": probe["base_url"],
                      "models": probe["models"],
                      "warnings": probe["warnings"]}
        models = server.get("models") or []
        if not models:
            self._error("That server lists no models yet — load one "
                        "there first.")
            return BACK
        if len(models) == 1:
            model_id = models[0]
        else:
            model_id = self.prompt.choose(
                f"Model on {server['base_url']}:",
                [{"label": m, "detail": None, "value": m} for m in models])
            if model_id is BACK:
                return BACK
        return descriptor_mod.from_existing(
            server["base_url"], model_id, server.get("kind"),
            warnings=list(server.get("warnings") or []),
            metadata={"detected_models": models})


def browse_local_models(profile: dict, prompt=None, entries=None,
                        hf_client=None, **kwargs):
    """Convenience entry for A/C: run the browser, return descriptor|None."""
    return LocalModelBrowser(profile, prompt=prompt, entries=entries,
                             hf_client=hf_client, **kwargs).run()


def run_local_discovery(repo_root=None, current_provider=None, prompt=None,
                        data_dir=None, profile=None, hf_client=None,
                        deployment=None):
    """A's handoff contract (selector.run_local_discovery_handoff):
    browse -> configure (C) -> deploy/connect (C) -> model id str, or
    None when the user backs out at any stage.  Deployment's summary
    screen (Install/Back) is the confirmation; nothing downloads
    before it."""
    import os
    from pathlib import Path
    if data_dir is None:
        data_dir = os.environ.get("ATLAS_DATA_DIR") or (
            str(Path(repo_root) / "data") if repo_root else "data")
    if profile is None:
        profile = hardware_mod.detect_hardware(data_dir)
    if deployment is None:
        try:
            from . import deployment as deployment
        except Exception:
            deployment = None
    if hf_client is None:
        hf_client = HFClient(
            cache_dir=str(Path(data_dir) / "local_data" / "hf_cache"))
    try:
        chosen = LocalModelBrowser(
            profile, prompt=prompt, hf_client=hf_client,
            confirm=deployment is None).run()
    except BrowserCancelled:
        return None
    if chosen is None:
        return None
    if deployment is None:
        print("Local model deployment is unavailable in this build; "
              f"selected {chosen['display_name']} was not installed.")
        return None
    try:
        model = deployment.normalize_descriptor(chosen)
        defaults = {"quant": chosen.get("quant"),
                    "context": chosen.get("context_recommended")}
        config = deployment.configure_interactively(
            model, hardware=profile, defaults=defaults)
        if config is None:
            return None

        # In-place stages + download bar (pure-stdlib ANSI; the
        # selector path is pre-venv, so no rich here).
        try:
            from . import progress as _progress_mod
        except ImportError:
            import progress as _progress_mod  # type: ignore
        stages = (("install", "Connect to existing server"),) \
            if model.get("source") == "existing" \
            else _progress_mod.DEFAULT_STAGES
        renderer = _progress_mod.InstallProgress(stages)
        try:
            result = deployment.deploy(
                model, config, data_dir, hardware=profile,
                progress_cb=renderer, start_runtime=True, activate=True)
        except BaseException as e:
            if type(e).__name__ == "Cancelled" or \
                    isinstance(e, KeyboardInterrupt):
                renderer.cancelled()
            else:
                renderer.fail(str(e))
            raise
        renderer.finish()
    except Exception as e:  # noqa: BLE001 — report, don't crash switch
        print(f"error: local model deployment failed: {e}")
        return None
    return (result.get("preset_name") or result.get("model_id")
            or chosen.get("model_id") or chosen.get("suggested_preset"))


__all__ = ["LocalModelBrowser", "browse_local_models", "run_local_discovery",
           "recommendations",
           "NumberedPrompt", "ArrowPrompt", "default_prompt", "BACK",
           "BrowserCancelled", "fmt_bytes", "fmt_count", "estimate_line",
           "pool_label", "rough_fit_tag", "render_menu", "parse_key"]
