"""Provider selector: navigation, grouping, More expansion, fallback.

The selector is pure stdlib (atlas/bin/selector.py) shared by the wizard
provider step and `atlas switch`. These tests pin: category grouping and
order, paid collapsed behind "More providers…", default = current
provider (the old hardcoded-Kilo "(5)" bug), arrow/Esc key handling,
the piped numbered fallback with stable 1-18 numbering, env driving,
80-column rendering, and the local-discovery handoff contract.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for _p in (REPO, REPO / "atlas", REPO / "atlas" / "bin"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import selector as sel  # noqa: E402
from bin.models import PROVIDER_MENU  # noqa: E402

EXPECTED_KEYS = ["openrouter", "nvidia", "groq", "kilo", "dahl", "inferaft",
                 "openai", "anthropic", "google", "xai", "deepseek", "zai",
                 "moonshot", "minimax", "alibaba", "mistral", "cohere",
                 "local"]


def options():
    return [sel.ProviderOption(p.key, p.label, p.description, p.tier,
                               number=i)
            for i, p in enumerate(PROVIDER_MENU, start=1)]


def state(current=None, default="kilo"):
    return sel.SelectorState(options(), current_key=current,
                             default_key=default)


# ---------------------------------------------------------------------------
# Grouping / More expansion
# ---------------------------------------------------------------------------

def test_category_grouping_and_order():
    st = state()
    assert [o.key for o in st.options] == EXPECTED_KEYS
    text = sel.render(st)
    headings = [h for _k, h in sel.CATEGORIES]
    positions = [text.index(h) for h in headings]
    assert positions == sorted(positions)
    assert headings == ["FREE — API KEY REQUIRED", "FREE — NO API KEY",
                        "PAID — BILLED TO YOUR ACCOUNT", "LOCAL MODELS"]


def test_paid_collapsed_behind_more_by_default():
    st = state()
    assert not st.expanded
    identities = [r.identity for r in st.rows()]
    assert identities == ["openrouter", "nvidia", "groq",
                          "kilo", sel.MORE_KEY, "local"]
    text = sel.render(st)
    assert "More providers…" in text
    assert "Dahl, Inferaft, OpenAI +10" in text
    # Paid labels beyond the preview are hidden until expanded.
    for hidden in ("xAI", "Moonshot", "Cohere"):
        assert hidden not in text
    # Compact: 12 lines, fits an 80-col iPad SSH session.
    lines = text.split("\n")
    assert len(lines) <= 13
    assert all(len(line) <= 80 for line in lines)


def test_more_expansion_and_collapse_via_keys():
    st = state()
    st.cursor = [r.identity for r in st.rows()].index(sel.MORE_KEY)
    assert st.handle_key("enter") is False
    assert st.expanded
    assert st.cursor_row.identity == "dahl"        # first paid row
    identities = [r.identity for r in st.rows()]
    assert identities[-3:] == ["cohere", sel.LESS_KEY, "local"]
    # Esc from a paid row collapses one level, cursor back on More.
    assert st.handle_key("esc") is False
    assert not st.expanded
    assert st.cursor_row.identity == sel.MORE_KEY
    # Second Esc leaves the selector.
    assert st.handle_key("esc") is True
    assert st.cancelled


def test_m_toggles_more_from_anywhere():
    st = state(current="local")
    st.handle_key("m")
    assert st.expanded and st.cursor_row.identity == "local"
    st.handle_key("m")
    assert not st.expanded and st.cursor_row.identity == "local"


# ---------------------------------------------------------------------------
# Default = current provider (the 18-shows-(4) bug)
# ---------------------------------------------------------------------------

def test_default_is_current_provider_not_kilo():
    st = state(current="local")
    assert st.default_option.key == "local"
    assert st.cursor_row.identity == "local"
    assert st.parse_input("") == ("default", "local")
    prompt = sel._fallback_prompt(st, title="Provider", back_label="back")
    assert "Enter = Local model (current)" in prompt
    assert "(5)" not in prompt
    assert "● current" in sel.render(st)
    # Enter in the TTY menu selects the current provider.
    assert st.handle_key("enter") is True
    assert st.result == "local"


def test_fresh_install_defaults_to_kilo():
    st = state(current=None)
    assert st.default_option.key == "kilo"
    assert st.cursor_row.identity == "kilo"
    assert "● current" not in sel.render(st)


def test_paid_current_provider_starts_expanded_on_cursor():
    st = state(current="anthropic")
    assert st.expanded
    assert st.cursor_row.identity == "anthropic"
    assert st.default_option.key == "anthropic"


def test_unknown_current_falls_back_to_default():
    st = state(current="no-such-provider")
    assert st.current_key is None
    assert st.default_option.key == "kilo"


# ---------------------------------------------------------------------------
# Key navigation (pure logic)
# ---------------------------------------------------------------------------

def test_arrow_and_jk_navigation_wraps():
    st = state(current="openrouter")
    st.handle_key("down")
    assert st.cursor_row.identity == "nvidia"
    st.handle_key("j")
    assert st.cursor_row.identity == "groq"
    st.handle_key("up")
    st.handle_key("k")
    assert st.cursor_row.identity == "openrouter"
    st.handle_key("up")                      # wraps to the bottom
    assert st.cursor_row.identity == "local"
    st.handle_key("down")                    # wraps to the top
    assert st.cursor_row.identity == "openrouter"
    st.handle_key("end")
    assert st.cursor_row.identity == "local"
    st.handle_key("home")
    assert st.cursor_row.identity == "openrouter"


def test_enter_selects_and_q_cancels():
    st = state(current="kilo")
    st.handle_key("down")                    # More row
    st.handle_key("down")                    # Local
    assert st.handle_key("enter") is True
    assert st.result == "local"

    st = state()
    assert st.handle_key("q") is True
    assert st.cancelled and st.result is None


def test_decode_key_sequences():
    assert sel.decode_key(b"\x1b[A") == "up"
    assert sel.decode_key(b"\x1b[B") == "down"
    assert sel.decode_key(b"\x1bOA") == "up"
    assert sel.decode_key(b"\r") == "enter"
    assert sel.decode_key(b"\x1b") == "esc"
    assert sel.decode_key(b"\x03") == "ctrl-c"
    assert sel.decode_key(b"Q") == "q"
    assert sel.decode_key(b"\x1b[6~") == "pagedown"


# ---------------------------------------------------------------------------
# Piped / non-TTY fallback
# ---------------------------------------------------------------------------

def run_fallback(answers, current=None, environ=None):
    out = []
    it = iter(answers)
    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        try:
            return next(it)
        except StopIteration:
            raise EOFError from None

    key = sel.select_provider(
        options(), current_key=current, default_key="kilo",
        input_fn=fake_input, output=out.append,
        stdin=io.StringIO(), stdout=io.StringIO(),
        environ={} if environ is None else environ)
    return key, "\n".join(out), prompts


def test_fallback_numbered_stable_numbering():
    key, out, _ = run_fallback(["18"])
    assert key == "local"
    assert "5-17  More providers…" in out
    assert "18  Local model" in out
    # Paid numbers work even while collapsed (scripts/muscle memory).
    assert run_fallback(["8"])[0] == "anthropic"
    assert run_fallback(["3"])[0] == "groq"
    assert run_fallback(["5"])[0] == "dahl"
    assert run_fallback(["6"])[0] == "inferaft"
    assert run_fallback(["1"])[0] == "openrouter"


def test_fallback_enter_is_current_and_prompt_has_no_choice_wall():
    key, _out, prompts = run_fallback([""], current="local")
    assert key == "local"
    assert "Enter = Local model (current)" in prompts[0]
    assert "1/2/3" not in prompts[0] and "(5)" not in prompts[0]


def test_fallback_more_then_pick_and_names_and_aliases():
    key, out, _ = run_fallback(["m", "17"])
    assert key == "cohere"
    assert "Fewer providers…" in out
    assert run_fallback(["gemini"])[0] == "google"
    assert run_fallback(["kimi"])[0] == "moonshot"
    assert run_fallback(["NVIDIA"])[0] == "nvidia"
    assert run_fallback(["q"])[0] is None


def test_fallback_invalid_then_valid_and_eof():
    key, out, _ = run_fallback(["99", "bogus", "4"])
    assert key == "kilo"
    assert "no provider 99" in out
    assert run_fallback([])[0] is None       # EOF -> back/None


def test_env_var_drives_selection():
    key, out, _ = run_fallback(
        [], environ={"ATLAS_PROVIDER": "inferaft"})
    # env only honoured when caller passes env_var; run_fallback doesn't,
    # so this is EOF. Direct call below covers the env path.
    assert key is None
    out2 = []
    key = sel.select_provider(
        options(), default_key="kilo", env_var="ATLAS_PROVIDER",
        environ={"ATLAS_PROVIDER": "gemini"},
        input_fn=lambda prompt="": (_ for _ in ()).throw(EOFError),
        output=out2.append, stdin=io.StringIO(), stdout=io.StringIO())
    assert key == "google"
    assert "from ATLAS_PROVIDER" in "\n".join(out2)


def test_render_numbered_expanded_fits_80_cols():
    st = state(current="anthropic")
    for numbered in (False, True):
        text = sel.render(st, width=80, numbered=numbered)
        assert all(len(line) <= 80 for line in text.split("\n"))
    assert "8  Anthropic" in sel.render(st, numbered=True)


# ---------------------------------------------------------------------------
# Wizard + switch integration
# ---------------------------------------------------------------------------

def test_wizard_pick_provider_default_current(tmp_path, monkeypatch, capsys):
    from setup import wizard
    monkeypatch.delenv("ATLAS_PROVIDER", raising=False)
    monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
    rp = tmp_path / "data" / "proxy_data" / "runtime_provider.json"
    rp.parent.mkdir(parents=True)
    rp.write_text(json.dumps({"provider": "local", "model": "m"}))
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert wizard._pick_provider(tmp_path) == "local"
    out = capsys.readouterr().out
    assert "More providers…" in out and "● current" in out


def test_wizard_pick_provider_fresh_eof_is_kilo(tmp_path, monkeypatch):
    from setup import wizard
    monkeypatch.delenv("ATLAS_PROVIDER", raising=False)
    monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)

    def eof(prompt=""):
        raise EOFError
    monkeypatch.setattr("builtins.input", eof)
    assert wizard._pick_provider(tmp_path) == "kilo"


def test_switch_pick_provider_default_current(tmp_path, monkeypatch, capsys):
    import switch as switch_mod
    rp = tmp_path / "runtime_provider.json"
    rp.write_text(json.dumps({"provider": "local", "model": "m"}))
    monkeypatch.setattr(switch_mod, "RUNTIME_PROVIDER_FILE", rp)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert switch_mod._pick_provider() == "Local model"
    out = capsys.readouterr().out
    assert "● current" in out
    # Esc/q equivalent in fallback: back -> None.
    monkeypatch.setattr("builtins.input", lambda prompt="": "q")
    assert switch_mod._pick_provider() is None


def test_wizard_and_switch_offer_same_providers():
    from setup.wizard import _PROVIDER_CHOICES
    assert [slug for _n, _l, slug, _c in _PROVIDER_CHOICES] == EXPECTED_KEYS
    assert [p.key for p in PROVIDER_MENU] == EXPECTED_KEYS


def test_choose_generic_list_fallback():
    out = []
    answers = iter(["2"])
    idx = sel.choose("Model", ["qwen3-8b — 5.2 GB", "llama-3.1-8b — 4.9 GB",
                               "Back"],
                     input_fn=lambda prompt="": next(answers),
                     output=out.append, stdin=io.StringIO(),
                     stdout=io.StringIO(), environ={})
    assert idx == 1
    text = "\n".join(out)
    assert "qwen3-8b" in text and "OTHER" not in text
    # Esc/q/EOF equivalent -> None (back).
    assert sel.choose("Model", ["a", "b"],
                      input_fn=lambda prompt="": "q",
                      output=lambda s: None, stdin=io.StringIO(),
                      stdout=io.StringIO(), environ={}) is None


# ---------------------------------------------------------------------------
# Local discovery handoff contract
# ---------------------------------------------------------------------------

def test_local_discovery_handoff_unavailable_without_function(monkeypatch):
    # No run_local_discovery anywhere -> clean fallback signal. (Stubbed
    # modules: never invoke a real discovery browser from a unit test.)
    import types
    for name in ("local_cli", "localmodels.discovery_browser",
                 "localmodels.browser"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    result = sel.run_local_discovery_handoff(REPO, current_provider="kilo")
    assert result.available is False and result.model is None


def test_local_discovery_handoff_calls_and_normalises(monkeypatch):
    import types
    fake = types.ModuleType("local_cli")
    fake.run_local_discovery = (
        lambda repo_root, current_provider=None: "qwen3-8b")
    monkeypatch.setitem(sys.modules, "local_cli", fake)
    result = sel.run_local_discovery_handoff(REPO, current_provider="local")
    assert result.available and result.model == "qwen3-8b"

    fake.run_local_discovery = lambda: None        # backed out, no args
    result = sel.run_local_discovery_handoff(REPO)
    assert result.available and result.model is None

    def boom(repo_root):
        raise RuntimeError("nope")
    fake.run_local_discovery = boom
    result = sel.run_local_discovery_handoff(REPO)
    assert not result.available and "nope" in result.error
