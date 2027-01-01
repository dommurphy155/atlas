"""Simplified Atlas installer wizard.

Flow (one command):
    1. Bootstrap   — detect OS, check Python >= 3.10, create venv, install deps
    2. Provider    — selector (arrows on a TTY, compact numbered list
                     when piped): FREE — API KEY REQUIRED / FREE — NO
                     API KEY / PAID (collapsed behind "More providers…")
                     / LOCAL MODELS; default is the current provider
                     (fresh install: Kilo); Kilo gets a free-model
                     picker, keyed providers collect API keys
                     (EOF/non-interactive defaults to current/Kilo)
    3. Start proxy — launch with a supervisor so it stays alive after exit
    4. Verify      — confirm /health is up and keys are loaded (Kilo: health only)
    5. (Optional)  — ensure the `atlas` CLI shim (install or update, never asked)
    6. (Optional)  — set the dashboard password and start the dashboard
    7. Exit        — report success, tell user how to stop

Also offers (all optional, all in-wizard): the `atlas` CLI shim, dashboard
admin creation + immediate start, and harness configuration via the shared
`atlas setup <harness>` path. The proxy keeps running after setup finishes.
Cross-platform: Linux, macOS, Windows.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.text import Text

import setup.core as core


def _make_console() -> Console:
    """Console honouring FORCE_COLOR/CLICOLOR_FORCE (and NO_COLOR) like the main CLI."""
    if os.environ.get("NO_COLOR"):
        return Console(highlight=False)
    forced = os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE") \
        or os.environ.get("ATLAS_FORCE_COLOR")
    if forced and forced != "0":
        return Console(force_terminal=True, highlight=False)
    return Console(highlight=False)


_PAID_LABELS = {"openai": "OpenAI", "anthropic": "Anthropic", "google": "Google",
                "xai": "xAI", "deepseek": "DeepSeek", "zai": "Z.ai",
                "moonshot": "Moonshot", "minimax": "MiniMax",
                "alibaba": "Alibaba", "mistral": "Mistral", "cohere": "Cohere"}
CONSOLE = _make_console()


def _panel(body: str, *, justify: str = "center",
           padding: tuple[int, int] = (1, 4)) -> None:
    """Print a bordered panel sized to its content.

    ``expand=False`` makes the box hug the widest line (plus padding) instead
    of filling the terminal width; rich caps it at the console width and
    wraps inside, so a narrow/resized terminal never overflows. The brand
    panel centres its text; the final summary left-aligns so its label
    columns stay aligned when a long model/test-command line wraps.
    """
    text = Text.from_markup(body)
    text.justify = justify
    CONSOLE.print(Panel(text, border_style="cyan", padding=padding,
                        expand=False))


def _intro() -> None:
    """Brand panel — the first thing shown, before any questions.

    Port numbers are deliberately not in the panel: they don't exist yet
    at this point. The network section below confirms the chosen values,
    and the final summary always shows the final ports.
    """
    body = (
        "[bold]ATLAS[/bold]\n\n"
        "One proxy. Any coding agent."
    )
    _panel(body)


def _section(title: str) -> None:
    """Section heading, same style as atlas/bin/theme.section (the
    local-setup screens): blank line, bold-cyan title, dim rule.
    The rule follows the actual console width (capped at 80 like the
    theme) instead of a fixed 60, so it never wraps on a narrow or
    resized terminal. Body/status lines under a section are indented
    two spaces; prompts stay at column 0."""
    CONSOLE.print(f"\n[bold cyan]{title}[/bold cyan]")
    CONSOLE.print("[dim]" + "─" * min(80, CONSOLE.width) + "[/dim]")


# Harness ids the picker offers, in display order. The value is the argument
# passed to the SAME `atlas setup <harness>` entry point the CLI uses, so any
# future change to a harness install automatically applies here too.
_CLI_PICKER = [
    ("1", "Claude Code", "claude"),
    ("2", "Codex", "codex"),
    ("3", "Hermes", "hermes"),
]

# Verified per-agent test commands, sourced from the harness adapters
# themselves (atlas/bin/harness/*/verify_cmd) so the final summary can
# never drift from what dispatch prints. Fallback mirrors the adapters'
# current values if the package cannot be imported (offline/minimal env).
_TEST_CMDS_FALLBACK = {
    "claude": 'claude -p "say Claude Code configured and working"',
    "codex": 'codex exec "working"',
    "hermes": 'hermes -z "say Hermes configured and working"',
}


def _harness_test_cmd(slug: str) -> str:
    """The adapter's own verify_cmd for *slug*, or the mirrored fallback."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "atlas" / "bin"))
        try:
            from harness.core import _load_adapter  # noqa: WPS433
            cmd = getattr(_load_adapter(slug), "verify_cmd", "") or ""
            if cmd:
                return cmd
        finally:
            try:
                sys.path.remove(str(Path(__file__).resolve().parent.parent / "atlas" / "bin"))
            except ValueError:
                pass
    except Exception:
        pass
    return _TEST_CMDS_FALLBACK.get(slug, "")


def _configured_label(slug: str) -> str:
    return next((label for _n, label, s in _CLI_PICKER if s == slug), slug.title())


def _effective_model_label(repo: Path, provider: str, selected: str) -> str:
    """The model the running proxy will actually serve after this install.

    Wizard picks are persisted by write_runtime_provider(); a keyed
    provider with no explicit pick resolves through the proxy's own
    registry defaults, so read the persisted file the proxy itself reads.
    """
    if selected:
        return selected
    try:
        import json as _json
        rp = core.runtime_provider_file(repo)
        if rp.exists():
            data = _json.loads(rp.read_text(encoding="utf-8", errors="replace"))
            if str(data.get("provider") or "").lower() == provider:
                model = str(data.get("model") or "").strip()
                if model:
                    return model
    except Exception:
        pass
    return ""


def _final_summary(repo: Path, *, provider: str, model: str,
                   proxy_p: int, dash_p: int,
                   configured_agents: list[str]) -> None:
    """Final installation output in the intro's panel style.

    One bordered box (same cyan Panel the ATLAS brand uses): ready line,
    endpoints, provider/model, configured agents + their test commands,
    and GET STARTED commands. Actual configured ports, no repeated
    branding, no second completion panel.
    """
    lines = [
        "[green]✓ Atlas is ready.[/green]",
        "",
        f"Proxy       http://127.0.0.1:{proxy_p}",
        f"Dashboard   http://127.0.0.1:{dash_p}",
    ]
    prov_label = {"kilo": "Kilo", "openrouter": "OpenRouter",
                  "nvidia": "NVIDIA", "groq": "Groq", "dahl": "Dahl",
                  "inferaft": "Inferaft",
                  "local": "Local model", **_PAID_LABELS}.get(
                      provider, provider.title())
    lines.append(f"Provider    {prov_label}")
    if model:
        lines.append(f"Model       {model}")
    if configured_agents:
        names = ", ".join(_configured_label(s) for s in configured_agents)
        lines.append(f"Agents      {names}")
        lines.append("[dim]Test with:[/dim]")
        for slug in configured_agents:
            cmd = _harness_test_cmd(slug)
            if cmd:
                lines.append(f"  {cmd}")
    lines += [
        "",
        "[bold]GET STARTED[/bold]",
        "atlas              Launch Atlas",
        "atlas dashboard    Open dashboard",
        "atlas status       Check status",
        "atlas switch       Change provider or model",
        "atlas setup        Configure a coding agent",
    ]
    # Last thing printed on success: nothing after this clears or
    # overwrites it, so the summary stays in the scrollback.
    CONSOLE.print()
    _panel("\n".join(lines), justify="left", padding=(1, 2))


def _cli_picker_section(repo: Path, venv_py: Path) -> list[str]:
    """Offer to configure a coding harness via the shared `atlas setup` path.

    Runs the real harness dispatch in-process (the exact code `atlas setup
    <harness>` runs) so harness installs stay in one place. The chosen setup's
    own output is shown; any failure is a warning, never a failed install.
    Skipping (or a non-TTY / EOF) leaves the rest of the install untouched.

    Returns the slugs actually configured (verified or already-configured),
    so the final summary can list exactly those agents and their test
    commands — never agents the user did not configure.
    """
    _section("CODING AGENT")
    CONSOLE.print("  Atlas can automatically configure your preferred coding agent.")
    CONSOLE.print("  [dim]Choose one to set up now, or skip and configure it later "
                  "using atlas setup {harness}.[/dim]")
    for num, label, _slug in _CLI_PICKER:
        CONSOLE.print(f"  [cyan]{num}[/cyan]  {label}")
    CONSOLE.print("  [cyan]4[/cyan]  All")
    CONSOLE.print("  [cyan]5[/cyan]  Skip")

    try:
        choice = Prompt.ask("Selection", choices=["1", "2", "3", "4", "5"], default="5")
    except (EOFError, KeyboardInterrupt):
        return []
    if choice == "5":
        return []

    if choice == "4":
        targets = [s for _n, _l, s in _CLI_PICKER]
        auto = True
    else:
        slug = next((s for n, _l, s in _CLI_PICKER if n == choice), None)
        targets = [slug] if slug else []
        auto = False
    if not targets:
        return []

    # Invoke the SAME entry point as the `atlas setup <harness>` command.
    configured: list[str] = []
    sys.path.insert(0, str(repo / "atlas" / "bin"))
    try:
        from harness import dispatch  # noqa: WPS433
        if auto:
            # "All": sequential. (Concurrent dispatch was possible after
            # the thread-local journal fix, but signal handlers only
            # install on the main thread and harness output interleaves;
            # sequential is honest and barely slower.)
            for s in targets:
                rc = dispatch([s], auto=True)
                if rc == 0:
                    configured.append(s)
        else:
            # dispatch() takes a list (or an argparse namespace) — a bare
            # string resolved to harness=None and printed usage/exit 2, so
            # single-harness picks never configured anything ("All" worked
            # because it passed [s]).
            rc = dispatch([targets[0]])
            if rc == 0:
                configured.append(targets[0])
            else:
                CONSOLE.print(f"  [yellow]⚠ {targets[0]} setup did not complete cleanly "
                              f"(exit {rc}); continuing.[/yellow]")
    except Exception as e:  # never fail the install on a harness problem
        CONSOLE.print(f"  [yellow]⚠ harness setup skipped: {e}[/yellow]")
    finally:
        try:
            sys.path.remove(str(repo / "atlas" / "bin"))
        except ValueError:
            pass
    return configured


def _key_responsibility_note() -> None:
    CONSOLE.print("  [dim]We recommend one legitimate key per provider. Atlas also "
                  "supports multiple free/paid tier provider keys, with "
                  "rotation and failover, for keys you "
                  "are authorised to use. You are responsible for how you obtain, "
                  "manage and use your keys, and for following each provider's "
                  "terms and limits.[/dim]")


def _collect_keys(repo: Path) -> list[str]:
    """Prompt the user for OpenRouter API keys. Returns the full key list.

    At least one key is required. After each saved key the user is asked
    whether to add another, rather than being re-prompted unconditionally.
    """
    target = core.key_file(repo)
    existing = core.read_keys(target)

    _section("API KEYS")
    _key_responsibility_note()
    if existing:
        CONSOLE.print(
            f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]"
        )
        if not Confirm.ask("Add more keys?", default=False):
            return existing

    keys = list(existing)
    while True:
        while True:
            key = Prompt.ask("OpenRouter API key", default="", password=True).strip()
            if not key:
                break
            if key in keys:
                CONSOLE.print("  [yellow]already saved[/yellow]")
                continue
            if not core.key_prefix_ok(key):
                CONSOLE.print(
                    "  [yellow]⚠ warning: does not look like an OpenRouter key "
                    "(expected 'sk-or-' prefix) — saving anyway[/yellow]"
                )
            keys.append(key)
            CONSOLE.print("  [green]✓ Key saved[/green]")
            if not Confirm.ask("Add another API key?", default=False):
                break

        # A blank key with nothing collected yet means the user must try again.
        if keys:
            break
        CONSOLE.print("  [red]At least one API key is required.[/red]")

    return keys


def _prompt_port(label: str, current: int, example: int,
                 other: int | None = None) -> int:
    """Prompt until the user picks a valid, free port (never silent fallback).

    The example is the shipped default, shown as an example only — the
    persisted/current value is the pre-filled answer, so re-running the
    installer keeps a custom port instead of reverting to the default.
    Occupied/invalid input re-prompts with the reason; EOF keeps *current*.
    """
    while True:
        try:
            raw = Prompt.ask(
                f"{label} port (e.g. {example})", default=str(current))
        except (EOFError, KeyboardInterrupt):
            return current
        try:
            port = int(str(raw).strip())
            core.validate_port(port)
        except (TypeError, ValueError):
            CONSOLE.print(f"  [red]Invalid port {raw!r} — enter an integer "
                          f"between 1 and 65535.[/red]")
            continue
        if other is not None and port == other:
            CONSOLE.print(f"  [red]Port {port} is already the other Atlas "
                          f"port — choose a different one.[/red]")
            continue
        if core._can_bind("127.0.0.1", port):
            return port
        CONSOLE.print(f"  [red]Port {port} is occupied — choose another "
                      f"port (or free it and retry).[/red]")


def _ports_section(repo: Path) -> tuple[int, int]:
    """NETWORK CONFIG: ask for proxy + dashboard ports BEFORE anything
    depends on them.

    Selected values are persisted to .env + ports_state.json immediately,
    so the proxy start, dashboard start, harness picker and every later
    ``atlas`` invocation all read the same effective ports. Re-running the
    installer offers the persisted ports as the current values — a custom
    selection (8000/9000…) is never silently reverted to 8788/8080.
    """
    _section("NETWORK CONFIG")
    CONSOLE.print("  Press Enter to keep the current value.")
    current_proxy = core._env_port(repo, "LISTEN_PORT") or core.PROXY_DEFAULT_PORT
    current_dash = core._env_port(repo, "DASHBOARD_PORT") or core.DASHBOARD_DEFAULT_PORT
    proxy_p = _prompt_port("Proxy", current_proxy, core.PROXY_DEFAULT_PORT,
                           other=current_dash)
    dash_p = _prompt_port("Dashboard", current_dash, core.DASHBOARD_DEFAULT_PORT,
                          other=proxy_p)
    # Persist BEFORE starting/configuring anything that depends on them.
    core.persist_port(repo, "LISTEN_PORT", proxy_p)
    core.persist_port(repo, "DASHBOARD_PORT", dash_p)
    CONSOLE.print(f"  [green]✓[/green] Proxy port:    [bold]{proxy_p}[/bold] "
                  f"(http://127.0.0.1:{proxy_p}/v1)")
    CONSOLE.print(f"  [green]✓[/green] Dashboard port: [bold]{dash_p}[/bold] "
                  f"(http://127.0.0.1:{dash_p})")
    return proxy_p, dash_p


def _save_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    """Save keys, return (newly_added, total_on_disk)."""
    target = core.key_file(repo)
    added = core.append_keys(target, keys)
    total = len(core.read_keys(target))
    return added, total


def _os_module():
    """The unified OS-install module (delegates to core._os_module)."""
    return core._os_module()


def _start_with_supervisor(repo: Path, osmod, quiet_stdout=None) -> tuple[bool, str]:
    """Start the proxy via the OS supervisor so it stays alive after exit.

    Delegates to setup._supervisor.start_proxy -> runtime.install_runtime,
    which picks the best available supervisor (systemd / launchd /
    scheduled-task / tmux / nohup), starts the proxy, health-checks it, and
    persists the choice for later `atlas start/stop/status`.
    """
    try:
        ok, msg = osmod.start_proxy(repo)
    except Exception as e:  # never crash the installer on a supervisor error
        return False, f"supervisor start failed: {type(e).__name__}: {e}"
    return ok, msg


def _install_cli_shim(repo: Path, osmod) -> tuple[bool, str]:
    """Install the `atlas` CLI wrapper on PATH so the user can manage the proxy."""
    try:
        return osmod.install_cli_shim(repo)
    except Exception as e:
        return False, f"CLI shim install failed: {type(e).__name__}: {e}"


def _verify(repo: Path, expected_keys: int) -> tuple[bool, str]:
    """Verify the proxy is healthy and keys are loaded."""
    healthy, hmsg = core.health_check(repo, timeout=15.0)
    if not healthy:
        return False, f"proxy not healthy: {hmsg}"

    actual_keys = core.read_keys(core.key_file(repo))
    if not actual_keys:
        return False, "no OpenRouter keys found in key file"
    if len(actual_keys) < expected_keys:
        return False, f"expected {expected_keys} key(s), found {len(actual_keys)}"

    port = core.proxy_port(repo)
    return True, f"healthy on 127.0.0.1:{port} with {len(actual_keys)} key(s)"


# Clean separation: FREE — API KEY REQUIRED / FREE — NO API KEY / PAID /
# LOCAL MODELS. Numbering is stable (1-18) for piped input; the selector
# collapses the paid group behind "More providers…" on screen. Dahl and
# Inferaft sit in PAID: trial/prepaid credits and credits/plan, never
# permanent free. Groq is free with small limits.
_PROVIDER_GROUPS = [
    ("FREE — API KEY REQUIRED", "free allowances", [
        ("1", "OpenRouter — 50 req/day per API key", "openrouter"),
        ("2", "NVIDIA — generous free tier · slower", "nvidia"),
        ("3", "Groq — free · ~10 RPM/100 RPD · small limits", "groq"),
    ]),
    ("FREE — NO API KEY", "free anonymous access", [
        ("4", "Kilo — 200 req/hour per IP", "kilo"),
    ]),
    ("PAID — BILLED TO YOUR ACCOUNT", "billed to your provider account", [
        ("5", "Dahl — trial/prepaid credits · $0.02/1M", "dahl"),
        ("6", "Inferaft — credits/plan required", "inferaft"),
        ("7", "OpenAI — GPT models", "openai"),
        ("8", "Anthropic — Claude models", "anthropic"),
        ("9", "Google — Gemini models", "google"),
        ("10", "xAI — Grok models", "xai"),
        ("11", "DeepSeek — DeepSeek models", "deepseek"),
        ("12", "Z.ai — GLM models", "zai"),
        ("13", "Moonshot — Kimi models", "moonshot"),
        ("14", "MiniMax — MiniMax models", "minimax"),
        ("15", "Alibaba — Qwen models", "alibaba"),
        ("16", "Mistral — Mistral models", "mistral"),
        ("17", "Cohere — Command models", "cohere"),
    ]),
    ("LOCAL MODELS", "run on your own hardware", [
        ("18", "Local model — run on your own hardware", "local"),
    ]),
]
_PROVIDER_CHOICES = [
    (*choice, {"FREE — API KEY REQUIRED": "free",
               "FREE — NO API KEY": "no_api_key",
               "PAID — BILLED TO YOUR ACCOUNT": "paid",
               "LOCAL MODELS": "local"}[heading])
    for heading, _s, choices in _PROVIDER_GROUPS
    for choice in choices
]
_KILO_DEFAULT_MODEL = "kilo-auto/free"


def _selector():
    """The shared provider selector (atlas/bin/selector.py, stdlib only,
    so it works before the venv/deps exist)."""
    bin_dir = str(Path(__file__).resolve().parent.parent / "atlas" / "bin")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import selector
    return selector


def _current_provider(repo: Path) -> str | None:
    """Configured provider slug from runtime_provider.json, if any."""
    try:
        import json as _json
        data = _json.loads(core.runtime_provider_file(repo).read_text(
            encoding="utf-8", errors="replace"))
        key = str(data.get("provider") or "").strip().lower()
        return key or None
    except Exception:
        return None


def _pick_provider(repo: Path | None = None) -> str:
    """Provider selector (first credential step).

    Arrow keys on a TTY, compact numbered list (same 1-18 numbering)
    when piped; ``ATLAS_PROVIDER=<slug>`` drives it non-interactively.
    The default is the CURRENT provider — fresh installs default to
    Kilo so a keyless install completes. EOF/Esc keeps that default.
    (The old menu hardcoded Kilo as the prompt default, so a Local
    user saw 18 in the list but "(4)" in the prompt.)
    """
    repo = repo or core.repo_root()
    current = _current_provider(repo)
    sel = _selector()
    options = []
    for num, label, slug, cat in _PROVIDER_CHOICES:
        name, _, desc = label.partition(" — ")
        options.append(sel.ProviderOption(
            slug, name, desc, cat, number=int(num)))
    CONSOLE.print()   # section spacing; heading/rule are the selector's
    key = sel.select_provider(
        options, current_key=current, default_key="kilo",
        title="PROVIDER", back_label="keep default",
        subtitle="Choose how Atlas connects to AI models — change "
                 "anytime with atlas switch.",
        env_var="ATLAS_PROVIDER")
    if key is None:
        key = current if current in {s for _n, _l, s, _c in _PROVIDER_CHOICES} \
            else "kilo"
        CONSOLE.print(f"  [dim]No selection — keeping {key}.[/dim]")
    return key


def _try_local_discovery(repo: Path):
    """Local discovery browser handoff (see selector for the contract).

    Returns a LocalDiscoveryResult; ``available=False`` (or a backed-out
    ``model=None``) means the caller uses the existing local flow.
    """
    return _selector().run_local_discovery_handoff(
        repo, current_provider=_current_provider(repo))


def _kilo_models(repo: Path) -> list:
    """Dynamic Kilo free-tier catalogue for the model picker.

    Uses the CLI's own discovery (atlas/bin/models.kilo_models) so the
    wizard and `atlas switch` show the identical free-only list. Any
    failure (offline, timeout) returns [] — the picker then offers the
    alias default instead of blocking the install.
    """
    import asyncio as _asyncio
    sys.path.insert(0, str(repo / "atlas"))
    try:
        from bin.models import kilo_models  # noqa: WPS433
        return _asyncio.run(kilo_models(repo, free_only=True))
    except Exception:
        return []
    finally:
        try:
            sys.path.remove(str(repo / "atlas"))
        except ValueError:
            pass


def _pick_kilo_model(repo: Path) -> str:
    """Second screen after Kilo: pick the model (dynamic, free-only).

    Same numbered-list presentation as `atlas switch`. EOF/failure →
    the verified free-tier alias default; never blocks installation.
    """
    _section("KILO MODEL")
    models = _kilo_models(repo)
    if not models:
        CONSOLE.print("  [dim]Could not fetch the Kilo catalogue — using "
                      f"{_KILO_DEFAULT_MODEL} (free auto-routing).[/dim]")
        return _KILO_DEFAULT_MODEL
    CONSOLE.print(f"  {len(models)} free models available anonymously:")
    for i, m in enumerate(models, start=1):
        ctx = f" {m.context_length // 1000}k ctx" if m.context_length >= 1000 else ""
        CONSOLE.print(f"  [cyan]{i}[/cyan]  {m.id}{ctx}")
    CONSOLE.print(f"  [cyan]0[/cyan]  {_KILO_DEFAULT_MODEL} (auto-routing, recommended)")
    try:
        raw = Prompt.ask("Selection (0 for auto-routing)", default="0").strip()
    except (EOFError, KeyboardInterrupt):
        return _KILO_DEFAULT_MODEL
    if raw == "0" or not raw:
        return _KILO_DEFAULT_MODEL
    if raw.isdigit():
        n = int(raw)
        if 1 <= n <= len(models):
            return models[n - 1].id
    # id / substring match, switch-style
    low = raw.lower()
    for m in models:
        if m.id.lower() == low or low in m.id.lower():
            return m.id
    CONSOLE.print(f"  [yellow]Unknown selection {raw!r} — using "
                  f"{_KILO_DEFAULT_MODEL}.[/yellow]")
    return _KILO_DEFAULT_MODEL


def _collect_nv_keys(repo: Path) -> list[str]:
    """Prompt for NVIDIA API key(s); saved to nvda_data/keys.txt.

    Mirrors _collect_keys (existing-kept, add-another loop, prefix hint).
    EOF with nothing collected aborts the NVIDIA branch (caller falls
    back to Kilo rather than starting a keyed provider with no keys).
    """
    target = core.nv_key_file(repo)
    existing = core.read_keys(target)
    _section("NVIDIA KEYS")
    _key_responsibility_note()
    if existing:
        CONSOLE.print(f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]")
        try:
            if not Confirm.ask("Add more keys?", default=False):
                return existing
        except (EOFError, KeyboardInterrupt):
            return existing
    keys = list(existing)
    while True:
        try:
            key = Prompt.ask("NVIDIA API key", default="", password=True).strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            break
        if key in keys:
            CONSOLE.print("  [yellow]already saved[/yellow]")
            continue
        if not key.startswith("nvapi-"):
            CONSOLE.print(
                "  [yellow]⚠ warning: does not look like an NVIDIA key "
                "(expected 'nvapi-' prefix) — saving anyway[/yellow]"
            )
        keys.append(key)
        CONSOLE.print("  [green]✓ Key saved[/green]")
        try:
            if not Confirm.ask("Add another API key?", default=False):
                break
        except (EOFError, KeyboardInterrupt):
            break
    return keys


def _save_nv_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    target = core.nv_key_file(repo)
    added = core.append_keys(target, keys)
    total = len(core.read_keys(target))
    return added, total


def _collect_groq_keys(repo: Path) -> list[str]:
    """Prompt for Groq API key(s); saved to groq_data/keys.txt."""
    target = core.groq_key_file(repo)
    existing = core.read_keys(target)
    _section("GROQ KEYS")
    _key_responsibility_note()
    CONSOLE.print("  Free tier, small limits (approx 10 RPM / 100 RPD / "
                  "8K TPM / 200K TPD per model): not for huge contexts, "
                  "preview may change.")
    CONSOLE.print("  [dim]Create a key at console.groq.com/keys[/dim]")
    if existing:
        CONSOLE.print(f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]")
        try:
            if not Confirm.ask("Add more keys?", default=False):
                return existing
        except (EOFError, KeyboardInterrupt):
            return existing
    keys = list(existing)
    while True:
        try:
            key = Prompt.ask("Groq API key", default="", password=True).strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            break
        if key in keys:
            CONSOLE.print("  [yellow]already saved[/yellow]")
            continue
        if not key.startswith("gsk_"):
            CONSOLE.print(
                "  [yellow]⚠ warning: does not look like a Groq key "
                "(expected 'gsk_' prefix) — saving anyway[/yellow]"
            )
        keys.append(key)
        CONSOLE.print("  [green]✓ Key saved[/green]")
        try:
            if not Confirm.ask("Add another API key?", default=False):
                break
        except (EOFError, KeyboardInterrupt):
            break
    return keys


def _save_groq_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    target = core.groq_key_file(repo)
    added = core.append_keys(target, keys)
    total = len(core.read_keys(target))
    return added, total


def _collect_dahl_keys(repo: Path) -> list[str]:
    """Prompt for Dahl API key(s); saved to dahl_data/keys.txt."""
    target = core.dahl_key_file(repo)
    existing = core.read_keys(target)
    _section("DAHL KEYS — PAID CREDITS")
    _key_responsibility_note()
    CONSOLE.print("  [red]PAID[/red] trial/prepaid credits, not permanent "
                  "free: $0.02/1M prepaid, 100M one-time signup grant on "
                  "the key; free signup/guest keys expire after 7 days "
                  "without a request unless topped up.")
    if existing:
        CONSOLE.print(f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]")
        try:
            if not Confirm.ask("Add more keys?", default=False):
                return existing
        except (EOFError, KeyboardInterrupt):
            return existing
    keys = list(existing)
    while True:
        try:
            key = Prompt.ask("Dahl API key", default="", password=True).strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            break
        if key in keys:
            CONSOLE.print("  [yellow]already saved[/yellow]")
            continue
        if not key.startswith("dahl_"):
            CONSOLE.print(
                "  [yellow]⚠ warning: does not look like a Dahl key "
                "(expected 'dahl_' prefix) — saving anyway[/yellow]"
            )
        keys.append(key)
        CONSOLE.print("  [green]✓ Key saved[/green]")
        try:
            if not Confirm.ask("Add another API key?", default=False):
                break
        except (EOFError, KeyboardInterrupt):
            break
    return keys


def _save_dahl_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    target = core.dahl_key_file(repo)
    added = core.append_keys(target, keys)
    total = len(core.read_keys(target))
    return added, total


def _collect_inferaft_keys(repo: Path) -> list[str]:
    """Prompt for Inferaft API key(s); saved to inferaft_data/keys.txt."""
    target = core.inferaft_key_file(repo)
    existing = core.read_keys(target)
    _section("INFERAFT KEYS — PAID CREDITS/PLAN")
    _key_responsibility_note()
    CONSOLE.print("  [red]PAID[/red] credits or plan required: free daily "
                  "text tokens ended 2026-12-30; use prepaid credits, "
                  "a plan or a pass.")
    if existing:
        CONSOLE.print(f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]")
        try:
            if not Confirm.ask("Add more keys?", default=False):
                return existing
        except (EOFError, KeyboardInterrupt):
            return existing
    keys = list(existing)
    while True:
        try:
            key = Prompt.ask("Inferaft API key", default="", password=True).strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            break
        if key in keys:
            CONSOLE.print("  [yellow]already saved[/yellow]")
            continue
        if not key.startswith("rl_"):
            CONSOLE.print("  [yellow]⚠ warning: does not look like an Inferaft key (expected 'rl_' prefix) — saving anyway[/yellow]")
        keys.append(key)
        CONSOLE.print("  [green]✓ Key saved[/green]")
        try:
            if not Confirm.ask("Add another API key?", default=False):
                break
        except (EOFError, KeyboardInterrupt):
            break
    return keys


def _save_inferaft_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    target = core.inferaft_key_file(repo)
    added = core.append_keys(target, keys)
    total = len(core.read_keys(target))
    return added, total


def _collect_paid_keys(repo: Path, provider: str) -> list[str]:
    label = _PAID_LABELS[provider]
    target = core.provider_key_file(repo, provider)
    existing = core.read_keys(target)
    _section(f"{label.upper()} KEYS — PAID TIER")
    _key_responsibility_note()
    CONSOLE.print("  [red]PAID TIER[/red] — usage is billed to your "
                  f"{label} account.")
    if existing:
        CONSOLE.print(f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]")
        try:
            if not Confirm.ask("Add more keys?", default=False):
                return existing
        except (EOFError, KeyboardInterrupt):
            return existing
    keys = list(existing)
    while True:
        try:
            key = Prompt.ask(f"{label} API key", default="", password=True).strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            break
        if key in keys:
            CONSOLE.print("  [yellow]already saved[/yellow]")
            continue
        keys.append(key)
        CONSOLE.print("  [green]✓ Key saved[/green]")
        try:
            if not Confirm.ask("Add another API key?", default=False):
                break
        except (EOFError, KeyboardInterrupt):
            break
    return keys
def _local_recommendations(repo: Path) -> list[dict]:
    """Detect host hardware + top rated catalogue models (read-only).

    Best-effort: any failure (localmodels absent, probe error) returns
    [] and the wizard falls through to the custom-URL path — this step
    must never block install.
    """
    bin_dir = str(repo / "atlas" / "bin")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    try:
        from localmodels import catalogue as _catalogue
        from localmodels import estimator as _estimator
        from localmodels import hardware as _hardware
    except Exception:  # noqa: BLE001 — optional feature, never block
        return []
    try:
        data_dir = os.environ.get("ATLAS_DATA_DIR") or str(repo / "data")
        try:
            profile = _hardware.detect_hardware(data_dir)
        except TypeError:
            profile = _hardware.detect_hardware()
        summarize = getattr(_hardware, "summarize", None)
        if callable(summarize):
            for line in summarize(profile) or []:
                CONSOLE.print(f"  [dim]{line}[/dim]")
        raw = _catalogue.load_catalogue()
        entries = (raw.get("entries") or raw.get("models")) \
            if isinstance(raw, dict) else raw
        try:
            rated = _estimator.rate_catalogue(entries or [], profile)
        except TypeError:
            rated = _estimator.rate_catalogue(profile, entries or [])
    except Exception as e:  # noqa: BLE001 — recommend is advisory only
        CONSOLE.print(f"  [dim]Hardware recommendation unavailable ({e}).[/dim]")
        return []
    recs = []
    for item in rated or []:
        entry = item.get("entry") if isinstance(item, dict) else None
        entry = entry or item
        # Real estimator rows nest the verdict under "estimate".
        info = item.get("estimate") if isinstance(item, dict) else None
        info = info if isinstance(info, dict) else item
        rating = info.get("rating") if isinstance(info, dict) \
            else getattr(info, "rating", "")
        if rating in ("too_big", "not_recommended"):
            continue
        mid = entry.get("id") if isinstance(entry, dict) \
            else getattr(entry, "id", "")
        if not mid:
            continue
        decode = info.get("est_decode_tok_s") if isinstance(info, dict) \
            else getattr(info, "est_decode_tok_s", None)
        if isinstance(decode, dict):
            decode = decode.get("value")
        quant = item.get("quant") if isinstance(item, dict) else None
        if isinstance(quant, dict):
            quant = quant.get("name")
        recs.append({"id": str(mid), "rating": str(rating or ""),
                     "decode_tok_s": decode, "quant": quant})
        if len(recs) >= 3:
            break
    return recs


def _try_managed_install(repo: Path, _models, rec: dict) -> str | None:
    """Optional managed install from the wizard; None → custom path."""
    try:
        if not Confirm.ask(
                f"Install {rec['id']} as an Atlas-managed model now?",
                default=False):
            return None
    except (EOFError, KeyboardInterrupt):
        return None
    bin_dir = str(repo / "atlas" / "bin")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    try:
        from localmodels import catalogue as _catalogue
        from localmodels.runtime_manager import RuntimeManager
        data_dir = os.environ.get("ATLAS_DATA_DIR") or str(repo / "data")
        entry = _catalogue.get_entry(rec["id"])
        if entry is None:
            return None
        licence = entry.get("licence") or {}
        threshold = licence.get("commercial_threshold") or {}
        if threshold.get("warning_text"):
            CONSOLE.print(f"  [yellow]Licence: "
                          f"{threshold['warning_text']}[/yellow]")
        if licence.get("gated"):
            CONSOLE.print("  [yellow]Gated model: HF token / licence "
                          "acceptance may be required.[/yellow]")
        quants = entry.get("quants") or []
        quant = rec.get("quant") or ""
        if not quant and quants:
            first = quants[0]
            quant = first.get("name") if isinstance(first, dict) else str(first)
        mgr = RuntimeManager(data_dir)
        # Runtime first: installing a model alone registers a managed
        # slot pointing at a port nothing listens on.
        if not mgr.installed().get("runtime"):
            CONSOLE.print("  Installing managed llama.cpp runtime…")
            try:
                from localmodels import hardware as _hardware
                profile = _hardware.detect_hardware(data_dir)
            except Exception:  # noqa: BLE001
                profile = None
            mgr.install_runtime(hardware=profile)
        result = mgr.install_model(entry, quant or "Q4_K_M")
        preset = ""
        if isinstance(result, dict):
            preset = str(result.get("preset_name") or result.get("model")
                         or result.get("id") or "")
        chosen = preset or rec["id"]
        # Explicit user choice: write managed slot + make it active.
        base_url = ""
        if isinstance(result, dict):
            base_url = str(result.get("base_url") or "")
        if not base_url and callable(getattr(mgr, "base_url", None)):
            base_url = mgr.base_url()
        if base_url:
            _models.save_managed_local_settings(repo, base_url, chosen,
                                                activate=True)
        else:
            _models.set_active_local_source(repo, "managed")
        # Start the managed service + load the model so the wizard's
        # health check verifies a real endpoint, not a dead port.
        try:
            mgr.start()
            mgr.load(chosen)
        except Exception as e:  # noqa: BLE001
            CONSOLE.print(f"  [yellow]Managed runtime start/load: {e} — "
                          "start it with `atlas local runtime start`.[/yellow]")
        CONSOLE.print(f"  [green]✓[/green] Installed {chosen} (managed)")
        return chosen
    except Exception as e:  # noqa: BLE001 — never block the wizard
        CONSOLE.print(f"  [yellow]Managed install failed ({e}) — "
                      "continuing with your own server URL.[/yellow]")
        return None


def _configure_local(repo: Path) -> str:
    """LOCAL MODELS step: detect hardware, recommend, optional managed
    install, else URL + optional key, discover, pick/type model.

    Saves data/local_data/config.json via the shared CLI helpers
    (custom slot; managed slot preserved). Unreachable endpoint does
    not block install — a typed model is saved for when the server is
    running. Env overrides are surfaced, never rewritten.
    """
    import asyncio as _asyncio
    sys.path.insert(0, str(repo / "atlas"))
    try:
        from bin import models as _models
        cfg = _models.local_config(repo)
        settings = _models.local_source_settings(repo, "custom")
        _section("LOCAL MODEL")
        env = cfg.get("env_overrides") or {}
        if env:
            parts = [f"{k}={v}" for k, v in sorted(env.items())]
            CONSOLE.print(f"  [yellow]⚠ env override active: "
                          f"{', '.join(parts)} (stored config ignored "
                          "for overridden fields)[/yellow]")
        recs = _local_recommendations(repo)
        if recs:
            CONSOLE.print("  Recommended for this machine (estimated):")
            for rec in recs:
                speed = (f" · ~{rec['decode_tok_s']:.0f} tok/s decode"
                         if isinstance(rec["decode_tok_s"], (int, float))
                         and rec["decode_tok_s"] else "")
                CONSOLE.print(f"    {rec['id']}  {rec['rating']}{speed}")
            installed = _try_managed_install(repo, _models, recs[0])
            if installed:
                return installed
        CONSOLE.print("  Point Atlas at your OpenAI-compatible local server "
                      "(llama.cpp / Ollama / LM Studio / vLLM).")
        try:
            url = Prompt.ask("Local model URL",
                             default=settings["base_url"]).strip()
            key = Prompt.ask("API key (blank if none)", default="",
                             password=True).strip() \
                or settings.get("api_key", "")
        except (EOFError, KeyboardInterrupt):
            url, key = settings["base_url"], settings.get("api_key", "")
        discovered = []
        try:
            discovered = _asyncio.run(_models.local_models(repo, url, key))
            CONSOLE.print(f"  [green]✓[/green] Connected — "
                          f"{len(discovered)} model(s) at {url}")
        except Exception as e:  # noqa: BLE001
            CONSOLE.print(f"  [yellow]Local endpoint unreachable at {url} "
                          f"({e})[/yellow]")
            CONSOLE.print("  [dim]Saving anyway — start your local server, "
                          "then Atlas will use it.[/dim]")
        chosen = ""
        if discovered:
            for i, m in enumerate(discovered, start=1):
                CONSOLE.print(f"  [cyan]{i}[/cyan]  {m.id}")
            try:
                raw = Prompt.ask("Selection (number or model name)",
                                 default="1").strip()
            except (EOFError, KeyboardInterrupt):
                raw = "1"
            if raw.isdigit() and 1 <= int(raw) <= len(discovered):
                chosen = discovered[int(raw) - 1].id
            elif raw:
                chosen = raw
        if not chosen:
            try:
                chosen = Prompt.ask("Model name",
                                    default=settings["model"]).strip()
            except (EOFError, KeyboardInterrupt):
                chosen = settings["model"]
        _models.save_local_settings(repo, url, chosen, key)
        return chosen
    finally:
        try:
            sys.path.remove(str(repo / "atlas"))
        except ValueError:
            pass


def _verify_selected(repo: Path, provider: str, expected_keys: int,
                     key_path: Path | None) -> tuple[bool, str]:
    """Health + (for keyed providers) key-presence verification.

    Kilo needs no key: health (+ provider sanity via /health keyless flag
    when present) is the whole check.
    """
    healthy, hmsg = core.health_check(repo, timeout=15.0)
    if not healthy:
        return False, f"proxy not healthy: {hmsg}"
    port = core.proxy_port(repo)
    if provider == "kilo":
        return True, (f"healthy on 127.0.0.1:{port} — Kilo needs no API key "
                      f"(free tier, 200 req/hour/IP)")
    if provider == "local":
        return True, f"healthy on 127.0.0.1:{port} — local model endpoint configured"
    if key_path is not None:
        actual = core.read_keys(key_path)
        if len(actual) < expected_keys:
            return False, (f"expected {expected_keys} key(s) in {key_path}, "
                           f"found {len(actual)}")
        return True, (f"healthy on 127.0.0.1:{port} with {len(actual)} key(s)")
    return True, f"healthy on 127.0.0.1:{port}"


def _start_and_verify_selected(repo: Path, venv_py: Path, provider: str,
                               expected_keys: int,
                               key_path: Path | None) -> tuple[bool, str]:
    osmod = _os_module()
    ok, msg = _start_with_supervisor(repo, osmod)
    if not ok:
        return False, msg
    ok, vmsg = _verify_selected(repo, provider, expected_keys, key_path)
    if not ok:
        return False, vmsg
    return True, vmsg


def _start_and_verify(repo: Path, venv_py: Path, expected_keys: int
                      ) -> tuple[bool, str]:
    """Start the proxy with a supervisor and verify it is healthy with keys loaded."""
    osmod = _os_module()
    ok, msg = _start_with_supervisor(repo, osmod)
    if not ok:
        return False, msg

    ok, vmsg = _verify(repo, expected_keys)
    if not ok:
        return False, vmsg

    return True, vmsg


def _show_exit(repo: Path, started_ok: bool,
               shim_ok: bool | None = None,
               dash: dict | None = None) -> None:
    """Failure exit only — success is reported by _final_summary().

    (The old SETUP COMPLETE box is gone: run_wizard prints one final
    summary block instead, so there is no second completion panel.)
    """
    if not started_ok:
        CONSOLE.print("\n  [red]✗ Setup failed.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Check the proxy log: {log}")


def _prompt_password(prompt: str) -> str:
    """Read the dashboard password visible as the user types.

    Owner requirement: the user must see their own password while typing
    (hidden input caused repeated typos). The value is read in-process
    only — never logged, never placed in argv (dashboard_setup hands it
    to the setup child on stdin). piped stdin in tests behaves the same.
    """
    try:
        return Prompt.ask(prompt, default="")
    except (EOFError, KeyboardInterrupt):
        return ""


def _drain_pending_input() -> None:
    """Discard typeahead queued before a line prompt (TTY only).

    Raw-mode menus (provider/local browser) consume Enter as \r; SSH
    clients sending CRLF leave \n queued, which Rich Confirm would read
    as an empty answer = its default, auto-choosing Yes. Flushing the
    input queue before asking makes the prompt actually wait. Piped
    stdin (tests/automation) is never touched.
    """
    try:
        if sys.stdin.isatty():
            import termios
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


def _dashboard_section(repo: Path, venv_py: Path) -> dict:
    """Dashboard onboarding, entirely inside the wizard (owner decision 3).

    Flow: ask whether to configure the dashboard now -> (if no admin yet)
    create the password via the single ``dashboard_setup.ensure_admin``
    path -> ask whether to start it immediately -> start it. Never
    raises — a failure here must not fail a successful proxy install.
    """
    from . import dashboard_setup as dash

    result: dict = {"wanted": False, "ok": False, "detail": "skipped"}

    _drain_pending_input()
    try:
        if not Confirm.ask("Configure the dashboard now?", default=True):
            result["detail"] = "declined"
            return result
    except (EOFError, KeyboardInterrupt):
        result["detail"] = "cancelled"
        return result
    result["wanted"] = True

    # ---- Admin (single creation path) ----
    # Recoverable input errors (mismatch / too short / empty) loop here:
    # show the exact short message, offer skip, and retry until created
    # or the user explicitly declines. Only non-recoverable failures
    # (setup crash, already-exists) leave this section.
    while True:
        try:
            ok, msg = dash.ensure_admin(repo, venv_py, _prompt_password)
        except (EOFError, KeyboardInterrupt):
            result["detail"] = "cancelled"
            return result
        except Exception as e:  # never let dashboard setup break the install
            result["detail"] = f"admin setup failed: {e}"
            CONSOLE.print(f"  [red]✘ {result['detail']}[/red]")
            return result
        if ok:
            break
        if msg == "passwords did not match":
            CONSOLE.print("  [red]✘ Passwords don't match.[/red]")
        else:
            CONSOLE.print(f"  [red]✘ {msg}[/red]")
        try:
            if not Confirm.ask("Try again? (No = skip dashboard admin setup)",
                               default=True):
                result["detail"] = "skipped by user"
                return result
        except (EOFError, KeyboardInterrupt):
            result["detail"] = "skipped by user"
            return result
    if msg == "already exists":
        CONSOLE.print("  [yellow]A dashboard admin already exists — keeping it.[/yellow]")
    else:
        CONSOLE.print("  [green]✓[/green] Admin account created")

    # ---- Start now? ----
    try:
        if not Confirm.ask("Start the dashboard now?", default=True):
            cfg = dash.dashboard_config(repo, venv_py)
            result["detail"] = "configured, not started"
            CONSOLE.print(f"  [dim]Start it anytime with: atlas dashboard start "
                          f"(http://{cfg['host']}:{cfg['port']})[/dim]")
            return result
    except (EOFError, KeyboardInterrupt):
        result["detail"] = "configured, not started"
        return result

    try:
        ok, msg, pid = dash.start_detached(repo, venv_py)
    except Exception as e:
        result["detail"] = f"start failed: {e}"
        CONSOLE.print(f"  [red]✘ {result['detail']}[/red]")
        return result
    if not ok:
        result["detail"] = msg
        CONSOLE.print(f"  [red]✘ {msg}[/red]")
        return result

    healthy, hmsg = dash.health_check(repo, timeout=25.0)
    result["ok"] = healthy
    result["detail"] = hmsg
    if healthy:
        cfg = dash.dashboard_config(repo, venv_py)
        CONSOLE.print(f"  [green]✓[/green] Dashboard up — http://{cfg['host']}:{cfg['port']}")
    else:
        CONSOLE.print(f"  [red]✘ Dashboard did not become healthy: {hmsg}[/red]")
        log = dash.dashboard_log_file(repo)
        if log.exists():
            CONSOLE.print(f"  [dim]log: {log}[/dim]")
    return result


def run_wizard(repo: Path, venv_py: Path) -> int:
    """Run the simplified setup flow. Returns 0 on success, 1 on failure."""
    # Brand first: the panel is the first thing the user sees.
    _intro()

    # PORTS second: the user's selection is persisted before the proxy,
    # dashboard or any harness is configured to depend on it.
    proxy_p, dash_p = _ports_section(repo)

    osmod = _os_module()

    # ---- Step 2: Provider + credentials ----
    # Provider selector FIRST. Default = current provider (fresh
    # install: Kilo, so keyless installs complete without API keys).
    # Interactive users keep the full choice; keyed providers collect keys.
    provider = _pick_provider(repo)
    selected_model = ""
    expected_keys = 0
    key_path: Path | None = None
    if provider == "local":
        # Hand off to the local discovery browser when it exists;
        # unavailable/backed-out falls through to the existing flow.
        discovery = _try_local_discovery(repo)
        if discovery.available and discovery.model:
            selected_model = discovery.model
        else:
            if discovery.error:
                CONSOLE.print(f"  [dim]Local discovery unavailable "
                              f"({discovery.error}); using manual setup.[/dim]")
            selected_model = _configure_local(repo)
        CONSOLE.print(f"  [green]✓ Local model selected[/green] — model "
                      f"[bold]{selected_model}[/bold].")
    elif provider == "kilo":
        selected_model = _pick_kilo_model(repo)
        CONSOLE.print(f"  [green]✓ Kilo selected[/green] — model "
                      f"[bold]{selected_model}[/bold], no API key needed.")
    elif provider == "groq":
        groq_keys = _collect_groq_keys(repo)
        if not groq_keys:
            CONSOLE.print("\n[red]✘ No keys provided — cannot start the proxy "
                          "without Groq keys.[/red]")
            CONSOLE.print("  Re-run the installer and enter at least one key "
                          "(console.groq.com/keys).")
            return 1
        _added, _total = _save_groq_keys(repo, groq_keys)
        CONSOLE.print(f"  [dim]Add more keys anytime: {core.groq_key_file(repo)}[/dim]")
        expected_keys = len(groq_keys)
        key_path = core.groq_key_file(repo)
    elif provider == "dahl":
        # OpenRouter-style: collect keys, use registry default model,
        # change model later with `atlas switch --dahl`. No Kilo fallback
        # and no NVIDIA-style special handling.
        dahl_keys = _collect_dahl_keys(repo)
        if not dahl_keys:
            CONSOLE.print("\n[red]✘ No keys provided — cannot start the proxy "
                          "without Dahl keys.[/red]")
            CONSOLE.print("  Re-run the installer and enter at least one key.")
            return 1
        _added, _total = _save_dahl_keys(repo, dahl_keys)
        CONSOLE.print(f"  [dim]Add more keys anytime: {core.dahl_key_file(repo)}[/dim]")
        expected_keys = len(dahl_keys)
        key_path = core.dahl_key_file(repo)
    elif provider == "inferaft":
        inferaft_keys = _collect_inferaft_keys(repo)
        if not inferaft_keys:
            CONSOLE.print("\n[red]✘ No keys provided — cannot start the proxy "
                          "without Inferaft keys.[/red]")
            CONSOLE.print("  Re-run the installer and enter at least one key.")
            return 1
        _added, _total = _save_inferaft_keys(repo, inferaft_keys)
        CONSOLE.print(f"  [dim]Add more keys anytime: {core.inferaft_key_file(repo)}[/dim]")
        expected_keys = len(inferaft_keys)
        key_path = core.inferaft_key_file(repo)
    elif provider in _PAID_LABELS:
        paid_keys = _collect_paid_keys(repo, provider)
        if not paid_keys:
            CONSOLE.print(f"\n[red]✘ No keys provided — cannot start the proxy "
                          f"without {_PAID_LABELS[provider]} keys.[/red]")
            return 1
        core.append_keys(core.provider_key_file(repo, provider), paid_keys)
        CONSOLE.print(f"  [dim]Add more keys anytime: "
                      f"{core.provider_key_file(repo, provider)}[/dim]")
        expected_keys = len(paid_keys)
        key_path = core.provider_key_file(repo, provider)
    elif provider == "nvidia":
        nv_keys = _collect_nv_keys(repo)
        if not nv_keys:
            CONSOLE.print("\n[yellow]No NVIDIA key entered — falling back to "
                          "Kilo (no API key).[/yellow]")
            provider = "kilo"
            selected_model = _pick_kilo_model(repo)
        else:
            _added, _total = _save_nv_keys(repo, nv_keys)
            CONSOLE.print(f"  [dim]Add more keys anytime: {core.nv_key_file(repo)}[/dim]")
            expected_keys = len(nv_keys)
            key_path = core.nv_key_file(repo)
    else:  # openrouter
        keys = _collect_keys(repo)
        if not keys:
            CONSOLE.print("\n[red]✘ No keys provided — cannot start the proxy "
                          "without OpenRouter keys.[/red]")
            CONSOLE.print("  Re-run the installer and enter at least one key.")
            return 1
        _added, _total = _save_keys(repo, keys)
        CONSOLE.print(f"  [dim]Add more keys anytime: {core.key_file(repo)}[/dim]")
        expected_keys = len(keys)
        key_path = core.key_file(repo)

    # Write runtime provider config (provider + model together)
    core.write_runtime_provider(repo, provider, selected_model)

    # ---- Step 3: Start proxy with supervisor (stays alive) ----
    _section("STARTING ATLAS")
    started_ok, message = _start_and_verify_selected(
        repo, venv_py, provider, expected_keys, key_path)

    if not started_ok:
        CONSOLE.print("\n[red]✗ Proxy failed to start.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Log tail: {log.read_text(encoding='utf-8', errors='replace')[-500:]}", markup=False, highlight=False)
        return 1

    CONSOLE.print("  [green]✓[/green] Proxy running")
    CONSOLE.print("  [green]✓[/green] Connection healthy")
    if provider == "kilo":
        CONSOLE.print("  [green]✓[/green] Kilo free tier active — no API key "
                      "loaded (200 req/hour/IP anonymous allowance)")
    elif provider == "local":
        CONSOLE.print("  [green]✓[/green] Local model active — requests go "
                      "to your own server")
    else:
        CONSOLE.print(f"  [green]✓[/green] {expected_keys} API key loaded")

    # ---- Step 4: CLI shim — always ensured, never asked ----
    # npm installs already register `atlas` globally, so the shim would be a
    # duplicate. Every other install gets install-or-update in the
    # background: existing own shim updated if stale, foreign `atlas`
    # left untouched, absent shim installed.
    shim_ok: bool | None = None
    shim_msg = "skipped"
    if os.environ.get("ATLAS_NPM_INSTALL"):
        shim_msg = "skipped (npm provides the atlas command)"
    else:
        _section("CLI")
        shim_ok, shim_msg = _install_cli_shim(repo, osmod)
        shim_style = "[green]✓[/green]" if shim_ok else "[red]✘[/red]"
        CONSOLE.print(f"  {shim_style} {shim_msg}" if shim_ok else f"  {shim_style} {shim_msg}")
        if not shim_ok:
            CONSOLE.print("  [yellow]The Atlas proxy is running; only the 'atlas' "
                          "convenience command is unavailable.[/yellow]")
            CONSOLE.print(f"  [dim]Invoke the CLI directly: "
                          f"{core.venv_python(repo)} {repo / 'atlas' / 'bin' / 'atlas'}[/dim]")

    # ---- Step 5: Optional dashboard (onboarding lives entirely here) ----
    _section("DASHBOARD")
    dash_result = _dashboard_section(repo, venv_py)

    # ---- Step 5c: Optional coding-agent picker ----
    configured_agents = _cli_picker_section(repo, venv_py)

    # ---- Step 6: Final summary (actual configured values, one block) ----
    effective_model = _effective_model_label(repo, provider, selected_model)
    _final_summary(repo, provider=provider, model=effective_model,
                   proxy_p=core.proxy_port(repo), dash_p=core.dashboard_port(repo),
                   configured_agents=configured_agents)
    _show_exit(repo, True, shim_ok, dash_result)

    return 0


def main() -> int:
    # --help / -h regression guard (used by install.sh / install.ps1 to verify
    # the module entry point is runnable before handing off).
    if "--help" in sys.argv or "-h" in sys.argv:
        print("Atlas Proxy Setup")
        print()
        print("Usage:  python -m setup.wizard")
        print()
        print("Flow: bootstrap -> choose provider (OpenRouter/NVIDIA/Groq/Kilo/Dahl/Inferaft/paid/local) -> "
              "start proxy -> verify -> exit.")
        print("Run interactively; no arguments required.")
        return 0

    repo = core.repo_root()

    # ---- Step 1: Bootstrap (silent; the panel is the first thing shown) ----
    try:
        venv_py = core.bootstrap(repo)
    except RuntimeError as e:
        CONSOLE.print(f"[red]✗ Setup failed while preparing the environment: {e}[/red]")
        return 1

    return run_wizard(repo, venv_py)


if __name__ == "__main__":
    sys.exit(main())
