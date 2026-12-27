"""Shared TUI theme + local setup section hierarchy.

Colour is sparing and TTY-only (NO_COLOR always wins), layout is
identical plain vs coloured, and nothing exceeds 80 columns.
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import theme  # noqa: E402
from localmodels import browser  # noqa: E402
from localmodels import deployment as dep  # noqa: E402

GIB = 1024 ** 3
HW = {"gpus": [{"vendor": "nvidia", "name": "RTX 3060",
                "memory": {"kind": "dedicated", "total_bytes": 12 * GIB,
                           "usable_bytes": 11 * GIB}}],
      "ram": {"total_bytes": 32 * GIB}}


class _TTY(io.StringIO):
    def isatty(self):
        return True


def _model():
    return dep.normalize_descriptor({
        "id": "qwen-test-8b", "display_name": "Qwen Test 8B",
        "params_total": 8_000_000_000,
        "architecture": {"layers": 32, "kv_heads": 8, "head_dim": 128,
                         "attn_type": "full"},
        "context": {"native": 131072, "recommended": 32768},
        "quants": [{"name": "Q8_0", "files": [{
            "repo": "org/qwen-gguf", "revision": "a" * 40,
            "filename": "qwen-Q8_0.gguf", "size_bytes": 9 * GIB,
            "sha256": "c" * 64}]}]})


# ---------------------------------------------------------------------------
# Colour gating
# ---------------------------------------------------------------------------

def test_color_enabled_no_color_and_dumb_always_win():
    assert theme.color_enabled(_TTY(), {"NO_COLOR": ""}) is False
    assert theme.color_enabled(_TTY(), {"NO_COLOR": "1",
                                        "FORCE_COLOR": "1"}) is False
    assert theme.color_enabled(_TTY(), {"TERM": "dumb"}) is False
    assert theme.color_enabled(_TTY(), {"CLICOLOR": "0"}) is False


def test_color_enabled_tty_force_and_pipe():
    assert theme.color_enabled(_TTY(), {}) is True
    assert theme.color_enabled(io.StringIO(), {}) is False
    assert theme.color_enabled(io.StringIO(), {"FORCE_COLOR": "1"}) is True
    assert theme.color_enabled(io.StringIO(), {"FORCE_COLOR": "0"}) is False
    assert theme.color_enabled(object(), {}) is False


def test_terminal_width_clamped_to_80():
    assert theme.terminal_width(env={"COLUMNS": "200"}) == 80
    assert theme.terminal_width(env={"COLUMNS": "72"}) == 72
    assert theme.terminal_width(env={"COLUMNS": "20"}) == 24  # hard floor: real narrow width


# ---------------------------------------------------------------------------
# Layout primitives
# ---------------------------------------------------------------------------

def test_section_and_kv_alignment():
    lines = theme.section("Hardware", 72)
    assert lines[0] == "" and lines[1] == "HARDWARE"
    assert set(lines[2]) == {"─"} and len(lines[2]) == 72
    rows = theme.kv_lines([("GPU", "RTX 3060"), ("Download", "9.0 GB"),
                           ("Memory", "~10 GB")], 72)
    # Values share one column; Download keeps its single space.
    assert rows[1] == "  Download: 9.0 GB"
    assert {row.index(":") for row in rows} == {5, 10, 8}
    assert all(row[12:].strip() for row in rows)


def test_plain_and_coloured_layout_identical():
    th = theme.Theme(True)
    plain = (theme.title("Local models", 72) + theme.section("Model", 72)
             + theme.kv_lines([("Model", "Qwen"), ("Quant", "Q8_0")], 72)
             + theme.actions(["[I]nstall", "[B]ack"], 72, hint="hint"))
    coloured = (theme.title("Local models", 72, th)
                + theme.section("Model", 72, th)
                + theme.kv_lines([("Model", "Qwen"), ("Quant", "Q8_0")],
                                 72, th)
                + theme.actions(["[I]nstall", "[B]ack"], 72, th,
                                hint="hint"))
    assert "\033[" not in "\n".join(plain)
    assert "\033[" in "\n".join(coloured)
    assert [theme.strip_ansi(line) for line in coloured] == plain
    assert all(theme.visible_len(line) <= 72 for line in coloured)


def test_wrap_never_exceeds_width_even_for_urls():
    lines = theme.wrap("see https://huggingface.co/" + "x" * 120, 72,
                       hanging="    ")
    assert lines and all(len(line) <= 72 for line in lines)
    assert lines[1].startswith("    ")


def test_option_rows_detail_drops_below_label():
    rows = theme.option_rows(
        [{"label": "Qwen3 8B Q4_K_M",
          "detail": "5.0 GB · runs well · full GPU · ~55 tok/s decode "
                    "(est.) · agent-ready ≥32K"}], 72)
    assert rows[0] == "  1. Qwen3 8B Q4_K_M"
    assert all(len(row) <= 72 for row in rows)
    assert "agent-ready" in " ".join(rows)
    short = theme.option_rows([{"label": "one", "detail": "d"}], 72)
    assert short == ["  1. one — d"]


def test_align_free_lines_preserves_content():
    rows = theme.align_free_lines(
        ["Host: box (linux/x86_64)", "GPU: RTX 3060, 12GB VRAM",
         "a free-form note"], 72)
    assert rows[0].startswith("  Host:")
    assert "RTX 3060, 12GB VRAM" in rows[1]
    assert rows[2] == "  a free-form note"


# ---------------------------------------------------------------------------
# Setup screens: section hierarchy
# ---------------------------------------------------------------------------

def test_render_summary_sections_in_order_within_80():
    model = _model()
    config = dep.build_config(model, quant="Q8_0", context=32768,
                              hardware=HW)
    text = dep.render_summary(model, config, HW, width=200, ansi=False)
    headings = ["HARDWARE", "MODEL", "CONTEXT", "RESOURCE ESTIMATE",
                "[I]nstall"]
    positions = [text.index(h) for h in headings]
    assert positions == sorted(positions)
    assert "Deployment summary" in text
    assert "Download: 9.0 GB" in text and "Memory:" in text
    assert "\033[" not in text
    assert all(len(line) <= 80 for line in text.splitlines())
    coloured = dep.render_summary(model, config, HW, width=72, ansi=True)
    assert "\033[" in coloured
    assert all(theme.visible_len(line) <= 72
               for line in coloured.splitlines())
    assert theme.strip_ansi(coloured).splitlines()[0] == \
        "Deployment summary"


def test_render_summary_no_color_env(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    model = _model()
    config = dep.build_config(model, quant="Q8_0", context=32768,
                              hardware=HW)
    assert "\033[" not in dep.render_summary(model, config, HW)


def test_configure_screens_have_sections():
    model = _model()
    answers = iter(["", "", "i"])  # quant (single) -> context -> install
    out = []
    config = dep.configure_interactively(
        model, hardware=HW, input_fn=lambda prompt="": next(answers),
        output_fn=out.append)
    assert config["quant"] == "Q8_0"
    joined = "\n".join(out)
    for heading in ("MODEL", "CONTEXT", "ADVANCED",
                    "RESOURCE ESTIMATE"):
        assert heading in joined
    assert all(theme.visible_len(line) <= 80
               for line in joined.splitlines())


def test_browser_menu_and_confirm_sections():
    lines = browser.render_menu(
        "Choose a local model:",
        [{"label": "Recommended for this machine",
          "detail": "best catalogue picks for your hardware and then "
                    "some considerably longer explanation",
          "value": "recommended"}], 0, width=72, ansi=True)
    assert all(theme.visible_len(line) <= 72 for line in lines)
    assert theme.strip_ansi(lines[1]).startswith("> Recommended")
    assert theme.strip_ansi(lines[-2]).strip() == "Back"

    shown = []
    prompt = browser.NumberedPrompt(
        input_fn=lambda p="": "y", output_fn=shown.append)
    flow = browser.LocalModelBrowser(HW, prompt=prompt, entries=[])
    assert flow._confirm_descriptor({
        "descriptor_version": 1, "catalogue_id": "qwen-test-8b",
        "files": [{"filename": "qwen-Q8_0.gguf",
                   "download_url": "https://example.invalid/q.gguf"}],
        "display_name": "Qwen Test 8B", "quant": "Q8_0",
        "source": "catalogue", "repo_id": "org/qwen-gguf",
        "filename": "qwen-Q8_0.gguf", "filenames": ["qwen-Q8_0.gguf"],
        "size_bytes": 9 * GIB, "context_max": 131072,
        "estimate": None, "licence": {"name": "apache-2.0"},
        "warnings": []}) is True
    joined = "\n".join(shown)
    assert joined.index("MODEL") < joined.index("RESOURCE ESTIMATE")
    assert "Download size:" in joined
    assert all(theme.visible_len(line) <= 80 for line in shown)


def test_arrow_prompt_pty_down_then_enter():
    """Regression: buffered stdin swallowed the '[B' of arrow-down,
    so the menu treated it as Esc/Back on a real terminal."""
    import os
    import threading
    import time

    try:
        import pty
        master, slave = pty.openpty()
    except (ImportError, OSError):
        import pytest
        pytest.skip("no PTY available")
    stdin = os.fdopen(os.dup(slave), "rb")
    stdout = os.fdopen(os.dup(slave), "w")
    prompt = browser.ArrowPrompt(stdin=stdin, stdout=stdout)
    result = {}

    def run():
        result["value"] = prompt.choose(
            "Pick:", [{"label": "one", "detail": None, "value": 1},
                      {"label": "two", "detail": None, "value": 2}])

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    time.sleep(0.3)
    os.write(master, b"\x1b[B")
    time.sleep(0.3)
    os.write(master, b"\r")
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert result["value"] == 2
    for fh in (stdin, stdout):
        fh.close()
    os.close(master)
    os.close(slave)


def test_selector_label_detail_gap_and_wrap():
    import sys
    sys.path.insert(0, "atlas/bin")
    import selector
    opts = [selector.ProviderOption("a", "Recommended for this machine",
                                    "best catalogue picks for your hardware"),
            selector.ProviderOption(
                "b", "Phi-4-mini Instruct Q5_K_M",
                "2.7 GB · runs well · full GPU · ~57 tok/s decode "
                "(est.) · 32K context agent-ready")]
    state = selector.SelectorState(opts, default_key="a")
    text = selector.render(state, title="Choose", width=80)
    assert "machinebest" not in text
    assert "Q5_K_M2.7" not in text
    assert "…" not in text
    assert "best catalogue" in text and "agent-ready" in text
    assert all(len(l) <= 80 for l in text.splitlines())
