"""Interactive `atlas switch` command — provider + model picker.

Flow:
  1. Provider selector (arrow keys on a TTY; compact numbered list with
     the same stable numbering when piped). Paid providers collapse
     behind "More providers…"; the default is the current provider.
  2. Fetch live models for the chosen provider (cached, 6h TTL)
  3. Numbered model list with search-by-substring
  4. Save the selection via the existing runtime_provider.json mechanism
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from _console import make_console as _make_console  # shared factory (atlas/bin/_console.py)
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.prompt import Prompt
from rich.table import Table

# Type-only import for the _ctx_str helper.
if TYPE_CHECKING:
    from bin.models import Model

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

def _find_repo_root() -> Path:
    """Walk up from this file to find the proxy repo, like atlas CLI does."""
    here = Path(__file__).resolve().parent  # atlas/bin
    candidate = here.parent.parent            # repo root
    if (candidate / "proxy" / "main.py").is_file():
        return candidate
    cwd = Path.cwd().resolve()
    if (cwd / "proxy" / "main.py").is_file():
        return cwd
    raise RuntimeError("Could not locate proxy repo root")


REPO_ROOT = _find_repo_root()
# Runtime config must be written to the SAME data dir the running proxy reads.
# The proxy resolves ATLAS_DATA_DIR (npm sets it to ~/.atlas/data; a GitHub
# install leaves it unset and uses repo/data). switch.py runs under the same
# env as the CLI, so honour the identical variable — otherwise the switch
# writes to a file the proxy never reads (the model-change-doesn't-apply bug).

DATA_DIR = Path(os.environ.get("ATLAS_DATA_DIR") or (REPO_ROOT / "data"))
RUNTIME_PROVIDER_FILE = DATA_DIR / "proxy_data" / "runtime_provider.json"
PREFS_FILE = REPO_ROOT / ".atlas_preferences.json"


CONSOLE = _make_console()


# ---------------------------------------------------------------------------
# Favourites
# ---------------------------------------------------------------------------

def _load_favourites() -> set[str]:
    if not PREFS_FILE.exists():
        return set()
    try:
        return set(json.loads(PREFS_FILE.read_text()).get("favourites", []))
    except Exception:
        return set()


def _save_favourites(favs: set[str]) -> None:
    PREFS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PREFS_FILE.write_text(json.dumps(
        {"favourites": sorted(favs), "updated_at": int(time.time())}, indent=2
    ))


# ---------------------------------------------------------------------------
# Save selection
# ---------------------------------------------------------------------------

def _save_selected(provider: str, model: str) -> None:
    """Write the chosen provider + model to the existing runtime_provider.json."""
    RUNTIME_PROVIDER_FILE.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if RUNTIME_PROVIDER_FILE.exists():
        try:
            existing = json.loads(RUNTIME_PROVIDER_FILE.read_text())
        except Exception:
            existing = {}
    existing.update({
        "provider": provider,
        "model": model,
        "selected_at": int(time.time()),
    })
    RUNTIME_PROVIDER_FILE.write_text(json.dumps(existing, indent=2))


# ---------------------------------------------------------------------------
# Model picker (numbered, searchable, with favourites)
# ---------------------------------------------------------------------------

def _short_name(model_id: str) -> str:
    """Return a short, friendly name for display."""
    # Strip provider prefix: 'z-ai/glm-5.2:free' -> 'glm-5.2:free'
    return model_id.split("/")[-1] if "/" in model_id else model_id


def _ctx_str(m: Model) -> str:
    """Context length display: '128k', '1M', or '—' if unknown."""
    cl = m.context_length
    if cl <= 0:
        return "—"
    if cl >= 1_000_000:
        return f"{cl // 1_000_000}M"
    if cl >= 1000:
        return f"{cl // 1000}k"
    return str(cl)


def _filter_models(models, query: str) -> list[Model]:
    """Return models matching the search query (substring on id/name/tasks)."""
    if not query:
        return list(models)
    q = query.lower()
    return [
        m for m in models
        if q in m.id.lower()
        or q in _short_name(m.id).lower()
        or any(q in t for t in m.tasks)
    ]


def _pick_model_interactive(models, provider_label: str) -> str | None | tuple:
    """Interactive picker.  Returns chosen model id, None (back), or
    tuple ("__refresh__",) to signal cache bust + refetch.

    Single-prompt model: type a number to pick, n/p to page,
    /text to search, fN to favourite row N, q to quit, r to refresh.
    """
    favs = _load_favourites()
    page = 0
    page_size = 20
    query = ""

    while True:
        filtered = _filter_models(models, query)
        total = len(filtered)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        start = page * page_size
        page_items = filtered[start:start + page_size]

        CONSOLE.print()
        header = f"[bold]{provider_label}[/bold] [dim]· {len(models)} models[/dim]"
        if query:
            header += f" [dim]· search[/dim] [bold]{query}[/bold] [dim]({total} match)[/dim]"
        CONSOLE.print(header)
        if not page_items:
            CONSOLE.print("[yellow]  No models match — /term to change search, q to go back.[/yellow]")
        else:
            table, _, _ = _render_model_table_paginated(
                page_items, favs, start_offset=start,
            )
            CONSOLE.print(table)
        footer = f"page {page + 1}/{total_pages}" if total_pages > 1 else f"{total} models"
        CONSOLE.print(f"[dim]  {footer} · number pick · n/p page · /term search · f<N> favourite · r refresh · q back[/dim]")

        # Single prompt — accept any of the above.
        raw = Prompt.ask(">").strip()
        if not raw:
            # Blank enter = pick the first item on this page (if any)
            if page_items:
                return page_items[0].id
            continue

        low = raw.lower()

        # Quit
        if low in ("q", "quit", "back", "exit", "b"):
            return None

        # Refresh
        if low in ("r", "refresh"):
            cache_slug = _cache_slug_for_provider(provider_label)
            cache = REPO_ROOT / ".cache" / f"{cache_slug}_models.json"
            meta = REPO_ROOT / ".cache" / f"{cache_slug}_models.meta.json"
            for p in (cache, meta):
                if p.exists():
                    p.unlink()
            CONSOLE.print("[dim]  refreshing…[/dim]")
            return ("__refresh__",)

        # Page nav
        if low in ("n", "next", "p", "prev"):
            if low.startswith("n"):
                page = min(page + 1, total_pages - 1)
            else:
                page = max(page - 1, 0)
            continue

        # Search
        if low.startswith("/") or low.startswith("s "):
            new_query = raw[1:].strip() if low.startswith("/") else raw[2:].strip()
            query = new_query
            page = 0
            continue

        # Favourite
        if low.startswith("f") and low[1:].isdigit():
            num = int(low[1:])
            if start + 1 <= num <= start + len(page_items):
                mid = page_items[num - start - 1].id
                if mid in favs:
                    favs.discard(mid)
                    CONSOLE.print(f"[dim]unfavourited {mid}[/dim]")
                else:
                    favs.add(mid)
                    CONSOLE.print(f"[yellow]★ {mid}[/yellow]")
                _save_favourites(favs)
            else:
                CONSOLE.print(f"[red]  no row {num} on this page ({start + 1}–{start + len(page_items)})[/red]")
            continue

        # Number → pick (the number shown in the table)
        if raw.isdigit():
            num = int(raw)
            if start + 1 <= num <= start + len(page_items):
                return page_items[num - start - 1].id
            CONSOLE.print(f"[red]  no row {num} on this page ({start + 1}–{start + len(page_items)})[/red]")
            continue

        # Otherwise: try to match by id or short-name
        match = next(
            (m for m in filtered if m.id == raw or _short_name(m.id) == raw),
            None,
        )
        if match:
            return match.id
        CONSOLE.print(f"[red]  don't understand: {raw!r} — number, n/p, /term, f<N>, r, or q[/red]")


def _render_model_table_paginated(page_items, favs, start_offset=0) -> tuple[Table, int, int]:
    """Render a single page.  start_offset is the absolute index of the first
    item on this page in the full filtered list (used for display numbering
    so /<n> page-nav picks the right model)."""
    table = Table(show_header=True, header_style="dim", box=None, padding=(0, 1), pad_edge=False)
    table.add_column("#", style="dim", width=4, justify="right")
    table.add_column("Model", overflow="fold")
    table.add_column("Tasks", style="dim", overflow="ellipsis")
    table.add_column("Ctx", style="dim", justify="right", width=6)
    table.add_column("Price", style="dim", width=10)
    table.add_column("", style="yellow", width=3)

    for i, m in enumerate(page_items, start=start_offset + 1):
        is_fav = m.id in favs
        tasks_str = ", ".join(t for t in m.tasks if t != "conversational") or "chat"
        ctx = _ctx_str(m)
        if isinstance(m.raw, dict) and m.raw.get("paid"):
            price = "[red]PAID[/red]"
        elif m.is_free:
            price = "[green]free[/green]"
        elif m.prompt_price or m.completion_price:
            price = f"${m.prompt_price:g}/${m.completion_price:g}"
        else:
            price = "—"
        star = "★" if is_fav else ""
        table.add_row(str(i), m.id, tasks_str, ctx, price, star)

    return table, 1, len(page_items)


def _cache_slug_for_provider(provider_label: str) -> str:
    return _slug(provider_label)


# ---------------------------------------------------------------------------
# Provider menu
# ---------------------------------------------------------------------------

def _selector():
    """The shared provider selector (atlas/bin/selector.py, stdlib only)."""
    try:
        import selector
    except ImportError:  # imported as bin.switch without bin/ on sys.path
        from bin import selector
    return selector


_TIER_HEADINGS = list(_selector().CATEGORIES)


def _current_provider_key() -> str | None:
    """Configured provider slug from runtime_provider.json, if any."""
    try:
        data = json.loads(RUNTIME_PROVIDER_FILE.read_text(
            encoding="utf-8", errors="replace"))
        key = str(data.get("provider") or "").strip().lower()
        return key or None
    except Exception:
        return None


def _pick_provider() -> str | None:
    """Provider selector; returns the display label, or None on back/EOF.

    Default = the current provider (fresh installs: Kilo). The old menu
    hardcoded Kilo as the prompt default, so a Local user saw 18 in the
    list but "(4)" in the prompt.
    """
    from bin.models import PROVIDER_MENU
    sel = _selector()
    options = [
        sel.ProviderOption(p.key, p.label, p.description, p.tier, number=i)
        for i, p in enumerate(PROVIDER_MENU, start=1)
    ]
    CONSOLE.print()
    key = sel.select_provider(
        options, current_key=_current_provider_key(), default_key="kilo",
        title="PROVIDER", back_label="back")
    if key is None:
        return None
    return _label_for_slug(key)


def _label_for_slug(slug: str) -> str:
    """Display label for a provider slug, derived from PROVIDER_MENU."""
    from bin.models import PROVIDER_MENU
    for p in PROVIDER_MENU:
        if p.key == slug:
            return p.label
    return slug.capitalize()


# ---------------------------------------------------------------------------
# Top-level: fetch + pick + save + restart
# ---------------------------------------------------------------------------

async def _fetch_for_provider(provider_slug: str):
    from bin import models as models_mod
    if provider_slug == "openrouter":
        return await models_mod.openrouter_models(REPO_ROOT, free_only=True)
    if provider_slug == "nvidia":
        return await models_mod.nvidia_models(REPO_ROOT)
    if provider_slug == "kilo":
        return await models_mod.kilo_models(REPO_ROOT, free_only=True)
    if provider_slug == "groq":
        return await models_mod.groq_models(REPO_ROOT, free_only=True)
    if provider_slug == "dahl":
        # Trial/prepaid credits (paid): never free-filtered.
        return await models_mod.dahl_models(REPO_ROOT, free_only=False)
    if provider_slug == "inferaft":
        # Credits/plan required (paid): never free-filtered.
        return await models_mod.inferaft_models(REPO_ROOT, free_only=False)
    if provider_slug in models_mod.PAID_PROVIDER_KEYS:
        return await models_mod.paid_models(REPO_ROOT, provider_slug)
    if provider_slug == "local":
        return await models_mod.local_models(REPO_ROOT)
    return []


def _slug(label: str) -> str:
    """Provider slug for a display label, derived from PROVIDER_MENU."""
    from bin.models import PROVIDER_MENU
    for p in PROVIDER_MENU:
        if p.label == label:
            return p.key
    return label.lower()


def _do_restart() -> bool:
    """Restart the proxy to pick up the new model. Returns success.

    Calls `<bin> stop` then `<bin> start` via subprocess, where `<bin>`
    is the configured CLI name (`ATLAS_BIN_NAME`, defaults to `atlas`).
    Subprocess chatter is swallowed; full output only on failure.
    """
    import subprocess
    bin_name = os.environ.get("ATLAS_BIN_NAME", "atlas")
    for action in ("stop", "start"):
        result = subprocess.run([bin_name, action], capture_output=True,
                                text=True, timeout=60)
        if result.returncode != 0:
            CONSOLE.print(f"[red]  {action} failed (exit {result.returncode})[/red]")
            for out in (result.stdout, result.stderr):
                if out and out.strip():
                    CONSOLE.print(f"[dim]{out.strip()}[/dim]")
            return False
    return True


def _await_hot_switch(timeout: float = 12.0) -> bool:
    """True when the running proxy applied the saved selection live.

    The proxy hot-applies runtime_provider.json within one 5s reload
    tick, so a switch normally needs no restart. Poll its root
    endpoint (bound_port file → LISTEN_PORT → 8788); unreachable or
    never-matching (old build) returns False and the caller restarts.
    """
    import urllib.request
    try:
        saved = json.loads(RUNTIME_PROVIDER_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    provider, model = saved.get("provider", ""), saved.get("model", "")
    port = os.environ.get("LISTEN_PORT", "")
    if not port:
        try:
            port = (DATA_DIR / "bound_port").read_text(
                encoding="utf-8").strip()
        except OSError:
            port = "8788"
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/", timeout=2) as resp:
                info = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001 — proxy down: restart path
            return False
        if info.get("provider") == provider and (
                not model or info.get("default_model") == model):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.4)


def _restart() -> None:
    """Apply after a selection — hot-switch if possible, else restart."""
    if _await_hot_switch():
        CONSOLE.print("[green]✓[/green] Switched live — no proxy restart")
    elif _do_restart():
        CONSOLE.print("[green]✓[/green] Proxy restarted")


def _report_selected(label: str, model: str, provider_slug: str = "") -> None:
    CONSOLE.print()
    CONSOLE.print(f"[green]✓[/green] [bold]{model}[/bold] [dim]· {label}[/dim]")
    from bin.models import PAID_PROVIDER_KEYS
    if provider_slug in PAID_PROVIDER_KEYS:
        CONSOLE.print("[red]PAID TIER[/red] [dim]— usage is billed to your "
                      f"{label} account.[/dim]")


def _print_local_sources(cfg: dict) -> None:
    """Both local sources + env-override warning (plan §5.4)."""
    env = cfg.get("env_overrides") or {}
    if env:
        parts = [f"{k}={v}" for k, v in sorted(env.items())]
        CONSOLE.print(f"  [yellow]⚠ env override active: {', '.join(parts)} "
                      "(stored config ignored for overridden fields)[/yellow]")
    for source, label in (("custom", "Your server (URL)"),
                          ("managed", "Managed by Atlas")):
        slot = cfg[source]
        active = " [green](active)[/green]" if cfg["active_source"] == source else ""
        if source == "managed" and not slot["base_url"]:
            CONSOLE.print(f"  [dim]{label}: not configured "
                          "(`atlas local catalogue` to install)[/dim]")
        else:
            extra = ""
            if source == "managed" and slot.get("runtime_version"):
                extra = f" · runtime {slot['runtime_version']}"
            CONSOLE.print(f"  {label}: {slot['base_url']} · "
                          f"{slot['model'] or '-'}{extra}{active}")


def _pick_local_model(models_mod, url: str, key: str,
                      model_arg: str | None, default_model: str) -> str | None:
    """Discover at url, pick/type a model. Shared by both sources."""
    models = []
    try:
        models = asyncio.run(models_mod.local_models(REPO_ROOT, url, key))
        CONSOLE.print(f"  [green]✓[/green] Connected — {len(models)} model(s) at {url}")
    except Exception as e:  # noqa: BLE001 — show, then allow typed model
        CONSOLE.print(f"  [yellow]Local endpoint unreachable at {url} ({e})[/yellow]")
        CONSOLE.print("  [dim]You can still save a model name for when it is running.[/dim]")
    chosen = model_arg
    if not chosen and models:
        chosen = _pick_model_interactive(models, "Local model")
        if isinstance(chosen, tuple):
            chosen = models[0].id
    if not chosen:
        try:
            chosen = Prompt.ask("Model name", default=default_model).strip()
        except (EOFError, KeyboardInterrupt):
            return None
    return chosen or None


def _configure_local_managed(models_mod, cfg: dict,
                             model_arg: str | None) -> str | None:
    """Select the Atlas-managed source; custom slot untouched."""
    slot = cfg["managed"]
    settings = models_mod.local_source_settings(REPO_ROOT, "managed")
    chosen = _pick_local_model(models_mod, settings["base_url"],
                               settings["api_key"], model_arg,
                               slot["model"] or settings["model"])
    if not chosen:
        return None
    models_mod.save_managed_local_settings(
        REPO_ROOT, slot["base_url"], chosen,
        api_key_ref=slot.get("api_key_ref") or "api_keys.txt",
        runtime_version=slot.get("runtime_version") or "", activate=True)
    return chosen


def _configure_local_custom(models_mod, cfg: dict,
                            model_arg: str | None) -> str | None:
    """Custom URL flow (unchanged prompts); managed slot untouched.
    Defaults come from the custom slot, never the resolved/env values."""
    settings = models_mod.local_source_settings(REPO_ROOT, "custom")
    try:
        url = Prompt.ask("Local model URL", default=settings["base_url"]).strip()
        key = Prompt.ask("API key (blank if none)", default="",
                         password=True).strip() or settings.get("api_key", "")
    except (EOFError, KeyboardInterrupt):
        return None
    chosen = _pick_local_model(models_mod, url, key, model_arg,
                               settings["model"])
    if not chosen:
        return None
    models_mod.save_local_settings(REPO_ROOT, url, chosen, key)
    return chosen


def _configure_local(model_arg: str | None = None) -> str | None:
    """Show both local sources, pick one, configure/select its model.

    Returns chosen model id, or None if cancelled. Saving one source
    never clobbers the other (plan §5.4); env overrides are surfaced.
    """
    from bin import models as models_mod
    cfg = models_mod.local_config(REPO_ROOT)
    CONSOLE.print()
    CONSOLE.print("[bold]LOCAL MODELS[/bold] [dim]· your own server or "
                  "Atlas-managed llama.cpp[/dim]")
    _print_local_sources(cfg)
    managed_ready = bool(cfg["managed"]["base_url"])
    if managed_ready and model_arg and model_arg == cfg["managed"]["model"]:
        return _configure_local_managed(models_mod, cfg, model_arg)
    if managed_ready and not model_arg:
        default = "1" if cfg["active_source"] == "managed" else "2"
        try:
            raw = Prompt.ask("Source (1=Managed by Atlas, 2=Your server URL)",
                             default=default).strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if raw == "1":
            return _configure_local_managed(models_mod, cfg, model_arg)
        if raw != "2":
            return None
    return _configure_local_custom(models_mod, cfg, model_arg)


def cmd_switch(args) -> int:
    """Interactive provider + model switcher.

    Usage: atlas switch [--<provider>] [model]  (free, Kilo, paid makers, or local)
    A provider flag skips the provider menu; a positional model picks it
    directly for that provider (no picker). "skip" is meaningless here.
    """
    sys.path.insert(0, str(REPO_ROOT / "atlas"))

    provider_arg = getattr(args, "provider", None)
    model_arg = getattr(args, "model", None)

    # Direct pick: atlas switch --nvidia <model> — save + restart,
    # no interactive menu.
    if provider_arg == "local" and model_arg:
        chosen_local = _configure_local(model_arg)
        if not chosen_local:
            return 1
        _save_selected("local", chosen_local)
        _report_selected("Local model", chosen_local)
        _restart()
        return 0

    from bin.models import PROVIDER_MENU as _MENU
    _known = {p.key for p in _MENU}
    if provider_arg in _known and model_arg:
        provider_slug = provider_arg
        label = _label_for_slug(provider_slug)
        _save_selected(provider_slug, model_arg)
        _report_selected(label, model_arg, provider_slug)
        _restart()
        return 0

    # Provider selection loop: backing out of the local flow returns to
    # the selector (Esc back) instead of exiting, unless a provider flag
    # skipped the menu — then backing out is a plain cancel.
    while True:
        if provider_arg in _known:
            label = _label_for_slug(provider_arg)
            provider_slug = provider_arg
        else:
            label = _pick_provider()
            if not label:
                return 0
            provider_slug = _slug(label)

        if provider_slug != "local":
            break

        # Local entry point: hand off to the local discovery browser
        # when it exists (see selector.run_local_discovery_handoff for
        # the contract); otherwise the existing URL/managed flow.
        discovery = _selector().run_local_discovery_handoff(
            REPO_ROOT, current_provider=_current_provider_key())
        if discovery.available:
            if discovery.model:
                _save_selected("local", discovery.model)
                _report_selected("Local model", discovery.model)
                _restart()
                return 0
            if provider_arg in _known:
                return 0
            continue  # backed out of discovery -> provider selector
        if discovery.error:
            CONSOLE.print(f"[dim]Local discovery unavailable "
                          f"({discovery.error}); using manual setup.[/dim]")
        chosen_local = _configure_local(model_arg)
        if chosen_local:
            _save_selected("local", chosen_local)
            _report_selected("Local model", chosen_local)
            _restart()
            return 0
        if provider_arg in _known:
            return 1
        # Cancelled the manual local flow from the menu -> back to it.

    # Fetch + show progress
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        transient=True,
        console=CONSOLE,
    ) as progress:
        progress.add_task(f"Fetching {label} models...", total=None)
        try:
            models = asyncio.run(_fetch_for_provider(provider_slug))
        except KeyboardInterrupt:
            CONSOLE.print("\n[yellow]Cancelled.[/yellow]")
            return 0

    if not models:
        CONSOLE.print(f"[red]  No models available for {label}.[/red]")
        CONSOLE.print("[dim]Tip: run `atlas switch` again — caching may have caught a transient error.[/dim]")
        return 1


    # Interactive picker (handles its own loop, including refresh)
    chosen: str | None = None
    while True:
        result = _pick_model_interactive(models, label)
        if result is None:
            return 0
        if isinstance(result, tuple) and result and result[0] == "__refresh__":
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                transient=True,
                console=CONSOLE,
            ) as progress:
                progress.add_task(f"Refetching {label} models...", total=None)
                models = asyncio.run(_fetch_for_provider(provider_slug))
            if not models:
                CONSOLE.print(f"[red]  No models available for {label} after refresh.[/red]")
                return 1
            continue
        chosen = result if isinstance(result, str) else None
        break

    if chosen is None:
        return 0
    # Save selection + restart
    _save_selected(provider_slug, chosen)
    _report_selected(label, chosen, provider_slug)
    _restart()

    return 0
