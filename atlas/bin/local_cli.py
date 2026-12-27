"""``atlas local`` / ``atlas models`` — managed local models.

    atlas local hardware              detected host hardware + summary
    atlas local catalogue [--all]     catalogue rated for this host
    atlas local install <id> [opts]   configure -> summary -> download
    atlas models list|install|remove|switch|config|connect
    atlas local load/unload/select/probe/benchmark/status
    atlas local runtime install|start|stop|restart

Selecting/configuring a model downloads nothing: quant (from actually
available GGUF files), context and optional advanced settings are
chosen first, a deployment summary is shown, and only Install starts
the resumable download (Ctrl-C cancels safely, partials resume).
``atlas switch`` remains the central provider/model picker; these
commands manage the installed-model registry behind it.

Heavy lifting lives in ``localmodels/`` (deployment / installer /
runtime_manager), imported lazily per command. Thin control plane:
the managed llama-server runs as its own service.
"""
from __future__ import annotations

import inspect
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any

USAGE = """\
usage: atlas local <command> [args]

  hardware                     detected host hardware
  catalogue [--all]            models rated for this host (--all: show all)
  install <id> [options]       configure, review summary, then download
  install --hf ORG/REPO --file F.gguf [--file SHARD...] [options]
  install --descriptor FILE.json | --url URL | --path FILE.gguf
      --quant Q                quant (must exist for this model)
      --context N              context tokens (4096..65536/custom;
                               >=32768 agent-ready, smaller allowed)
      --gpu-layers auto|N  --threads N  --batch N
      --flash-attn auto|on|off  --kv-quant Q  --backend B
      --mmproj / --no-mmproj   vision projector when available
      --yes                    skip interactive configure/summary
      --dry-run                show summary only; download nothing
      --activate               select the model after installing
  list                         installed models (sizes, active marker)
  config <preset> [options]    show / change context + advanced opts
  connect <url> [model]        connect external OpenAI-compatible server
  load <preset>                load a model in the managed runtime
  unload [preset]              unload a model (default: current)
  remove <preset>              uninstall a managed model (reclaim disk)
  status                       config sources + managed runtime status
  select <preset>              start + load + activate managed model
  probe <preset>               tool-call probe suite (measured, not claimed)
  benchmark <preset>           measured tok/s recorded beside estimate
  catalogue-update <url>       fetch verified remote catalogue (fail-closed)
  runtime install|start|stop|restart
                               managed llama.cpp runtime lifecycle
"""

MODELS_USAGE = """\
usage: atlas models <command> [args]

  list                         installed models (sizes, active marker)
  install <id> [options]       configure -> summary -> download
                               (same options as `atlas local install`)
  switch <preset>              make an installed model active
  config <preset> [options]    show / change context + advanced opts
      --context N  --gpu-layers auto|N  --threads N  --batch N
      --flash-attn auto|on|off  --kv-quant Q  --backend B
  remove <preset>              uninstall + reclaim disk
  connect <url> [model]        connect external server (custom source)
  start | stop | restart       managed runtime lifecycle
  status                       config sources + runtime status

`atlas switch` remains the central provider/model picker.
"""


def _load_theme():
    """Shared theme (theme.py beside this file), however this module
    was imported; loaded by path if a foreign ``theme`` shadows it."""
    try:
        import theme as _t
        if hasattr(_t, "section"):
            return _t
    except ImportError:
        pass
    import importlib.util
    path = Path(__file__).resolve().parent / "theme.py"
    spec = importlib.util.spec_from_file_location("atlas_theme", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_theme = _load_theme()


class LocalModelsUnavailable(RuntimeError):
    """localmodels/<module> not present (partial install / not built yet)."""


# ---------------------------------------------------------------------------
# Locations + lazy imports
# ---------------------------------------------------------------------------

def _repo_root() -> Path:
    here = Path(__file__).resolve().parent  # atlas/bin
    candidate = here.parent.parent
    if (candidate / "proxy" / "main.py").is_file():
        return candidate
    cwd = Path.cwd().resolve()
    if (cwd / "proxy" / "main.py").is_file():
        return cwd
    raise RuntimeError("Could not locate proxy repo root")


def _data_dir() -> Path:
    override = os.environ.get("ATLAS_DATA_DIR")
    return Path(override) if override else _repo_root() / "data"


def _import_localmodels(name: str):
    """Lazy-import localmodels.<name> with a clear error if absent."""
    bin_dir = str(Path(__file__).resolve().parent)
    root = str(_repo_root())
    for p in (bin_dir, root):
        if p not in sys.path:
            sys.path.insert(0, p)
    errors = []
    for mod_name in (f"localmodels.{name}", f"atlas.bin.localmodels.{name}"):
        try:
            __import__(mod_name)
            return sys.modules[mod_name]
        except ImportError as e:
            errors.append(f"{mod_name}: {e}")
    raise LocalModelsUnavailable(
        f"localmodels.{name} is unavailable — managed local models are "
        f"not installed in this build ({'; '.join(errors)}). "
        "Custom-URL local models still work via `atlas switch --local`.")


def _providers():
    root = str(_repo_root())
    if root not in sys.path:
        sys.path.insert(0, root)
    from proxy import providers
    return providers


def _runtime_manager():
    mod = _import_localmodels("runtime_manager")
    return mod.RuntimeManager(str(_data_dir()))


def _hardware() -> dict:
    """Best-effort host profile for estimates/summary (never fatal)."""
    try:
        hardware = _import_localmodels("hardware")
        return _call(hardware.detect_hardware, (str(_data_dir()),), ()) or {}
    except Exception:  # noqa: BLE001 — estimates degrade, install proceeds
        return {}


def _ProgressRenderer(stages=None):
    """In-place stage list + download bar (localmodels.progress).

    Pure-stdlib ANSI: TTY redraws one block, non-TTY prints stage
    transitions + periodic progress only.  ``stages=None`` = full
    install (runtime/download/verify/register)."""
    progress = _import_localmodels("progress")
    return progress.InstallProgress(stages or progress.DEFAULT_STAGES)


_ADVANCED_FLAGS = {
    "--gpu-layers": "gpu_layers", "--threads": "cpu_threads",
    "--batch": "batch_size", "--flash-attn": "flash_attention",
    "--kv-quant": "kv_quant", "--backend": "backend",
}


# ---------------------------------------------------------------------------
# Defensive call/format helpers (localmodels interfaces are duck-typed)
# ---------------------------------------------------------------------------

def _call(fn, *arg_variants, **kwargs):
    """Call fn with the first arg variant its signature accepts.

    Lets the CLI tolerate small signature differences in localmodels
    (e.g. detect_hardware() vs detect_hardware(data_dir)) without
    masking TypeErrors raised inside the callee.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*arg_variants[0], **kwargs) if arg_variants else fn(**kwargs)
    for args in arg_variants or ((),):
        try:
            sig.bind(*args, **kwargs)
        except TypeError:
            continue
        return fn(*args, **kwargs)
    # Nothing bound cleanly — try kwargs filtered to accepted names.
    params = sig.parameters
    if not any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in params.values()):
        kwargs = {k: v for k, v in kwargs.items() if k in params}
    return fn(**kwargs)


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, dict) and obj.get(name) not in (None, ""):
            return obj[name]
        value = getattr(obj, name, None)
        if value not in (None, "") and not callable(value):
            return value
    return default


def _fmt_bytes(n: Any) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return str(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


def _print_kv(obj: Any, indent: str = "") -> None:
    """Minimal key: value rendering for dicts/dataclass-like objects."""
    if obj is None:
        return
    if isinstance(obj, str):
        for line in obj.splitlines():
            print(f"{indent}{line}")
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _print_kv(item, indent)
        return
    items = obj.items() if isinstance(obj, dict) else vars(obj).items() \
        if hasattr(obj, "__dict__") else []
    for key, value in items:
        if value in (None, "", [], {}):
            continue
        if isinstance(value, (dict, list, tuple)) or hasattr(value, "__dict__"):
            print(f"{indent}{key}:")
            _print_kv(value, indent + "  ")
        elif "bytes" in str(key) and isinstance(value, (int, float)):
            print(f"{indent}{key}: {_fmt_bytes(value)}")
        else:
            print(f"{indent}{key}: {value}")


def _env_warning(env_overrides: dict) -> None:
    if not env_overrides:
        return
    parts = [f"{name}={value}" if value != "********" else f"{name}=********"
             for name, value in sorted(env_overrides.items())]
    print(f"warning: env override active: {', '.join(parts)} "
          "(stored config ignored for overridden fields; "
          "saves will not take effect until unset)", file=sys.stderr)


def _print_config_sources() -> dict:
    cfg = _providers().load_local_config(str(_data_dir()))
    _env_warning(cfg["env_overrides"])
    print(f"active source: {cfg['active_source']}")
    for source in ("custom", "managed"):
        slot = cfg[source]
        marker = " (active)" if cfg["active_source"] == source else ""
        if source == "managed" and not slot["base_url"]:
            print(f"managed: not configured{marker}")
            continue
        extra = ""
        if source == "managed" and slot.get("runtime_version"):
            extra = f" · runtime {slot['runtime_version']}"
        print(f"{source}: {slot['base_url']} · {slot['model'] or '-'}{extra}{marker}")
    return cfg


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_hardware() -> int:
    hardware = _import_localmodels("hardware")
    profile = _call(hardware.detect_hardware, (str(_data_dir()),), ())
    width = _theme.terminal_width()
    th = _theme.Theme.for_stream()
    for line in _theme.title("Local models — this machine", width, th):
        print(line)
    for line in _theme.section("Hardware", width, th)[1:]:
        print(line)
    summarize = getattr(hardware, "summarize", None)
    if callable(summarize):
        summary = _call(summarize, (profile,))
        if summary:
            if isinstance(summary, (list, tuple)):
                for line in _theme.align_free_lines(
                        list(summary), width, th):
                    print(line)
            else:
                _print_kv(summary, "  ")
            return 0
    _print_kv(profile, "  ")
    return 0


def _catalogue_entries(catalogue_mod) -> list:
    raw = _call(catalogue_mod.load_catalogue, (), (str(_data_dir()),))
    if isinstance(raw, dict):
        for key in ("models", "entries", "catalogue", "items"):
            if isinstance(raw.get(key), list):
                return raw[key]
        return list(raw.values())
    return list(raw or [])


def _rate(entries: list, profile: Any) -> list:
    estimator = _import_localmodels("estimator")
    fn = estimator.rate_catalogue
    try:
        names = set(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        names = set()
    kwargs = {}
    if "show_all" in names:
        kwargs["show_all"] = True  # CLI filters; --all must see everything
    for alias in ("catalogue", "entries", "models", "catalogue_entries"):
        if alias in names:
            kwargs[alias] = entries
    for alias in ("hardware", "profile", "hardware_profile", "hw"):
        if alias in names:
            kwargs[alias] = profile
    if kwargs:
        return list(_call(fn, (), **kwargs) or [])
    return list(_call(fn, (entries, profile), (profile, entries)) or [])


def _rated_parts(item: Any) -> tuple[Any, Any]:
    """(entry, rating-info) from a rated catalogue item, any shape.
    Real estimator rows: {entry, quant, estimate{rating, ...}}."""
    entry = _get(item, "entry", "model", "catalogue_entry", default=item)
    info = _get(item, "estimate", "estimation", default=item)
    return entry, info


def _tok_s(info: Any, *names: str) -> str:
    value = _get(info, *names)
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, (int, float)) and value > 0:
        return f"~{value:.0f} tok/s"
    return ""


def cmd_catalogue(show_all: bool = False) -> int:
    catalogue_mod = _import_localmodels("catalogue")
    hardware = _import_localmodels("hardware")
    try:
        entries = _catalogue_entries(catalogue_mod)
    except OSError as e:
        print(f"error: local catalogue unavailable ({e})", file=sys.stderr)
        return 1
    profile = _call(hardware.detect_hardware, (str(_data_dir()),), ())
    rated = _rate(entries, profile)
    width = _theme.terminal_width()
    th = _theme.Theme.for_stream()
    for line in _theme.title("Local models rated for this machine",
                             width, th):
        print(line)
    for line in _theme.note(
            "Speeds are estimates (est.) for this hardware.", width, th):
        print(line)
    hidden = 0
    for item in rated:
        entry, info = _rated_parts(item)
        rating = str(_get(info, "rating", "verdict", default="") or "")
        if not show_all and rating in ("too_big", "not_recommended"):
            hidden += 1
            continue
        mid = _get(entry, "id", "catalogue_id", default="?")
        name = _get(entry, "display_name", "name", default="")
        bits = [str(mid)]
        quant = _get(item, "quant")
        if quant:
            bits.append(str(_get(quant, "name", default=quant)))
        if rating:
            bits.append(rating)
        decode = _tok_s(info, "est_decode_tok_s", "decode_tok_s")
        if decode:
            bits.append(f"decode {decode} (est.)")
        prefill = _tok_s(info, "est_prefill_tok_s", "prefill_tok_s")
        if prefill:
            bits.append(f"prefill {prefill} (est.)")
        if _get(info, "agent_ready") is False:
            bits.append("not agent-ready")
        if name and str(name) != str(mid):
            bits.append(str(name))
        for line in _theme.wrap("  ".join(bits), width,
                                hanging="      "):
            print(line)
        for warning in _get(info, "warnings", default=[]) or []:
            for line in _theme.warning(f"warning: {warning}",
                                       width, th):
                print(line)
    if hidden:
        for line in _theme.note(
                f"({hidden} model(s) hidden — "
                "`atlas local catalogue --all` to show)", width, th):
            print(line)
    return 0


def _licence_warnings(entry: Any) -> None:
    licence = _get(entry, "licence", "license", default={}) or {}
    if isinstance(licence, dict):
        if licence.get("gated"):
            print("warning: gated model — licence acceptance / HF token "
                  "may be required to download", file=sys.stderr)
        threshold = licence.get("commercial_threshold")
        if threshold:
            text = _get(threshold, "warning_text", default="") or threshold
            print(f"warning: licence restriction: {text}", file=sys.stderr)


def _default_quant(entry: Any) -> str:
    quants = _get(entry, "quants", default=[]) or []
    for q in quants:
        name = _get(q, "name", "quant", default=q if isinstance(q, str) else "")
        if name:
            return str(name)
    return "Q4_K_M"


def _cmd_install_legacy(model_id: str, quant: str | None = None,
                        context: int | None = None,
                        include_mmproj: bool = False) -> int:
    """Pre-deployment-flow install for partial installs whose runtime
    manager has no install_configured (kept for compatibility)."""
    catalogue_mod = _import_localmodels("catalogue")
    get_entry = getattr(catalogue_mod, "get_entry", None)
    entry = None
    if callable(get_entry):
        entry = _call(get_entry, (model_id,),
                      (_catalogue_entries(catalogue_mod), model_id))
    if entry is None:
        print(f"error: unknown catalogue model: {model_id}", file=sys.stderr)
        return 1
    _licence_warnings(entry)
    mgr = _runtime_manager()
    # One-click means runtime too: without it the managed slot would be
    # registered against a port nothing will ever listen on.
    _reg = mgr.installed() if callable(getattr(mgr, "installed", None)) else {}
    renderer = _ProgressRenderer()
    runtime_result = None
    try:
        if not (isinstance(_reg, dict) and _reg.get("runtime")):
            hardware = _import_localmodels("hardware")
            profile = _call(hardware.detect_hardware,
                            (str(_data_dir()),), ())
            runtime_result = _call(mgr.install_runtime, (),
                                   hardware=profile,
                                   progress_cb=renderer)
        else:
            renderer({"state": "skipped", "stage": "runtime",
                      "detail": "already installed"})
        kwargs: dict[str, Any] = {}
        if context:
            kwargs["context"] = context
        if include_mmproj:
            kwargs["include_mmproj"] = True
        # Real interface: install_model(entry, quant, context=...).
        # Tolerate an id-based variant if the manager ever changes.
        try:
            sig_params = inspect.signature(mgr.install_model).parameters
            params = list(sig_params)
        except (TypeError, ValueError):
            sig_params, params = {}, []
        if "progress_cb" in sig_params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD
                for p in sig_params.values()):
            kwargs["progress_cb"] = renderer
        if params and params[0] in ("entry", "catalogue_entry",
                                    "model_entry"):
            result = _call(mgr.install_model,
                           (entry, quant or _default_quant(entry)),
                           **kwargs)
        else:
            if quant:
                kwargs["quant"] = quant
            result = _call(mgr.install_model, (model_id,), **kwargs)
    except BaseException as e:
        if type(e).__name__ == "Cancelled" or \
                isinstance(e, KeyboardInterrupt):
            renderer.cancelled()
        else:
            renderer.fail(str(e))
        raise
    renderer.finish()
    if runtime_result is not None:
        _print_kv(runtime_result)
    _print_kv(result)
    # Write the managed slot (not active — select via `atlas switch
    # --local`) so the installed model is selectable.
    preset = _get(result, "preset_name", "model", "id", default=model_id)
    base_url = _get(result, "base_url", default="")
    if not base_url and callable(getattr(mgr, "base_url", None)):
        try:
            base_url = mgr.base_url()
        except Exception:  # noqa: BLE001 — registration is best-effort here
            base_url = ""
    if base_url:
        cfg = _providers().save_managed_local_config(
            str(_data_dir()), str(base_url), str(preset))
        _env_warning(cfg["env_overrides"])
    # Bring the service up so select/load/probe work immediately; the
    # model itself loads on select (router preset, models-max 1).
    try:
        started = _call(mgr.start, ())
        if isinstance(started, dict) and not started.get("ok", True):
            print(f"warning: runtime start: {started.get('message')}",
                  file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"warning: runtime start failed ({e})", file=sys.stderr)
    print(f"✓ installed {preset} — select it with "
          f"`atlas local select {preset}` or `atlas switch --local`")
    return 0


def _resolve_install_model(opts: dict):
    """Catalogue id / --hf / --descriptor / --url / --path -> model dict.

    Resolution/configure download nothing; only deploy() transfers."""
    deployment = _import_localmodels("deployment")
    if opts.get("descriptor_file"):
        raw = json.loads(Path(opts["descriptor_file"]).read_text(
            encoding="utf-8"))
        return deployment.normalize_descriptor(raw)
    if opts.get("hf_repo"):
        if not opts.get("files"):
            raise ValueError("--hf needs at least one --file F.gguf "
                             "(list every shard of a split GGUF)")
        return deployment.normalize_descriptor({
            "source": "hf", "repo_id": opts["hf_repo"],
            "filenames": opts["files"], "quant": opts.get("quant"),
            "revision": opts.get("revision"),
            "context_max": opts.get("context_max"),
            "size": opts.get("size_bytes")})
    if opts.get("url"):
        filename = opts["url"].split("?")[0].rstrip("/").split("/")[-1]
        return deployment.normalize_descriptor({
            "source": "url", "download_url": opts["url"],
            "filename": filename, "quant": opts.get("quant"),
            "context_max": opts.get("context_max")})
    if opts.get("path"):
        return deployment.normalize_descriptor({
            "source": "path", "local_path": opts["path"],
            "filename": Path(opts["path"]).name,
            "quant": opts.get("quant"),
            "context_max": opts.get("context_max")})
    model_id = opts.get("model_id")
    catalogue_mod = _import_localmodels("catalogue")
    get_entry = getattr(catalogue_mod, "get_entry", None)
    entry = None
    if callable(get_entry):
        entry = _call(get_entry, (model_id,),
                      (_catalogue_entries(catalogue_mod), model_id))
    if entry is None:
        raise LookupError(f"unknown catalogue model: {model_id} "
                          "(see `atlas local catalogue --all`)")
    _licence_warnings(entry)
    return deployment.normalize_descriptor(entry)


def cmd_install(opts: dict) -> int:
    """Configure -> summary (Install/Back) -> download. No download
    happens before the summary is accepted / --yes / non-TTY script use."""
    mgr = _runtime_manager()
    if not callable(getattr(mgr, "install_configured", None)):
        if not opts.get("model_id"):
            print("error: this build's runtime manager only supports "
                  "catalogue installs", file=sys.stderr)
            return 1
        return _cmd_install_legacy(opts["model_id"], opts.get("quant"),
                                   opts.get("context"),
                                   bool(opts.get("include_mmproj")))
    deployment = _import_localmodels("deployment")
    try:
        model = _resolve_install_model(opts)
    except LookupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    hardware = _hardware()
    defaults = {"quant": opts.get("quant"), "context": opts.get("context"),
                "advanced": opts.get("advanced") or {}}
    interactive = sys.stdin.isatty() and sys.stdout.isatty() \
        and not opts.get("yes") and not opts.get("dry_run")
    if interactive:
        runtime = (mgr.installed() or {}).get("runtime")
        config = deployment.configure_interactively(
            model, hardware=hardware, defaults=defaults, runtime=runtime)
        if config is None:
            print("cancelled — nothing downloaded")
            return 130
    else:
        try:
            config = deployment.build_config(
                model, quant=opts.get("quant"),
                context=opts.get("context"),
                advanced=opts.get("advanced") or {}, hardware=hardware,
                include_mmproj=opts.get("include_mmproj") is not False)
        except deployment.ConfigError as e:
            for err in e.errors:
                print(f"error: {err}", file=sys.stderr)
            return 2
        runtime = (mgr.installed() or {}).get("runtime")
        print(deployment.render_summary(model, config, hardware, runtime))
        if opts.get("dry_run"):
            print("dry run — nothing downloaded")
            return 0
        if not opts.get("yes"):
            print("error: non-interactive install needs --yes to confirm "
                  "the summary above (or --dry-run to preview only); "
                  "nothing downloaded", file=sys.stderr)
            return 2
    cancel_event = threading.Event()
    stages = (("install", "Connect to existing server"),) \
        if model.get("source") == "existing" else None
    renderer = _ProgressRenderer(stages)
    previous_handler = None
    if threading.current_thread() is threading.main_thread():
        def _sigint(_signum, _frame):
            if cancel_event.is_set():
                raise KeyboardInterrupt
            cancel_event.set()
            renderer.note("cancelling… (partial download kept for "
                          "resume; Ctrl-C again to force)")
        try:
            previous_handler = signal.signal(signal.SIGINT, _sigint)
        except (ValueError, OSError):
            previous_handler = None
    try:
        result = deployment.deploy(
            model, config, str(_data_dir()), manager=mgr,
            hardware=hardware, progress_cb=renderer,
            cancel_event=cancel_event, start_runtime=True,
            activate=bool(opts.get("activate")))
    except KeyboardInterrupt:
        renderer.cancelled()
        print("cancelled — partial download kept; re-run install to resume",
              file=sys.stderr)
        return 130
    except Exception as e:  # noqa: BLE001 — meaningful installer errors
        if type(e).__name__ == "Cancelled":
            renderer.cancelled()
            print(f"cancelled: {e}", file=sys.stderr)
            return 130
        renderer.fail(str(e))
        if os.environ.get("ATLAS_DEBUG"):
            raise
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if previous_handler is not None:
            signal.signal(signal.SIGINT, previous_handler)
    renderer.finish()
    for warning in result.get("warnings") or []:
        print(f"warning: {warning}", file=sys.stderr)
    preset = result.get("preset_name")
    if result.get("source") == "existing":
        print(f"✓ connected {preset} at {result.get('base_url')}")
        return 0
    cfg = _providers().load_local_config(str(_data_dir()))
    _env_warning(cfg["env_overrides"])
    if opts.get("activate"):
        print(f"✓ installed and selected {preset} "
              f"(ctx {result.get('context')}, {result.get('quant')})")
    else:
        print(f"✓ installed {preset} — select it with "
              f"`atlas models switch {preset}` or `atlas switch --local`")
    return 0


def cmd_select(preset: str) -> int:
    mgr = _runtime_manager()
    result = _call(mgr.select, (preset,))
    _print_kv(result)
    if isinstance(result, dict) and result.get("registered") is False:
        print(f"error: managed registration failed: {result.get('note')}",
              file=sys.stderr)
        return 1
    print(f"✓ selected {preset} (managed source active; "
          "custom slot untouched)")
    return 0


def cmd_probe(preset: str) -> int:
    mgr = _runtime_manager()
    result = _call(mgr.probe, (preset,))
    _print_kv(result)
    passed = isinstance(result, dict) and result.get("passed")
    print(f"{'✓' if passed else '✗'} tool-call probe "
          f"{'passed' if passed else 'FAILED'} for {preset}")
    return 0 if passed else 1


def cmd_benchmark(preset: str) -> int:
    mgr = _runtime_manager()
    result = _call(mgr.benchmark, (preset,))
    _print_kv(result)
    if isinstance(result, dict) and result.get("error"):
        print(f"error: benchmark failed: {result['error']}",
              file=sys.stderr)
        return 1
    return 0


def cmd_catalogue_update(url: str) -> int:
    mod = _import_localmodels("catalogue_update")
    result = mod.fetch_catalogue_update(url, str(_data_dir()), force=True)
    view = {k: v for k, v in result.items() if k != "catalogue"}
    _print_kv(view)
    return 0 if result.get("status") in (
        "updated", "not_modified", "cache_fresh",
        "kept_shipped_newer") else 1


def cmd_list() -> int:
    mgr = _runtime_manager()
    if callable(getattr(mgr, "list_models", None)):
        installed = mgr.list_models()
    else:
        installed = _call(mgr.installed, ()) or []
        if isinstance(installed, dict):
            installed = installed.get("models") or []
    if not installed:
        print("no managed models installed — "
              "`atlas local catalogue` to browse, "
              "`atlas models install <id>` to install")
        return 0
    total = 0
    for item in installed:
        name = _get(item, "preset_name", "id", "catalogue_id", "model",
                    default="?")
        bits = [("* " if _get(item, "active") else "  ") + str(name)]
        quant = _get(item, "quant")
        if quant:
            bits.append(str(quant))
        size = _get(item, "size_on_disk_bytes", "size_bytes", "size")
        if size:
            bits.append(_fmt_bytes(size))
            total += int(size)
        ctx = _get(item, "context", "context_length")
        if ctx:
            bits.append(f"ctx {ctx}")
        if _get(item, "active"):
            bits.append("(active)")
        print("  ".join(bits))
    if total:
        print(f"total: {_fmt_bytes(total)} across {len(installed)} model(s)")
    return 0


def cmd_config(preset: str, opts: dict) -> int:
    """Show a model's config, or change context/advanced in place."""
    mgr = _runtime_manager()
    changes = {k: v for k, v in (opts.get("advanced") or {}).items()}
    if not opts.get("context") and not changes and not opts.get("quant"):
        for item in (mgr.list_models() if callable(
                getattr(mgr, "list_models", None)) else []):
            if _get(item, "preset_name") == preset:
                _print_kv({k: item.get(k) for k in (
                    "preset_name", "display_name", "quant", "context",
                    "context_max", "size_bytes", "advanced", "active")
                    if item.get(k) is not None})
                return 0
        print(f"error: model not installed: {preset}", file=sys.stderr)
        return 1
    if not callable(getattr(mgr, "reconfigure", None)):
        print("error: reconfigure unavailable in this build",
              file=sys.stderr)
        return 1
    result = mgr.reconfigure(preset, context=opts.get("context"),
                             advanced=changes or None,
                             quant=opts.get("quant"))
    for warning in result.get("warnings") or []:
        print(f"warning: {warning}", file=sys.stderr)
    print(f"✓ {preset}: ctx {result.get('context')}, "
          f"quant {result.get('quant')} — {result.get('note')}")
    return 0


def cmd_connect(url: str, model: str | None = None,
                api_key_env: str | None = None,
                activate: bool = True) -> int:
    """Connect an external OpenAI-compatible server (custom source)."""
    api_key = os.environ.get(api_key_env, "") if api_key_env else ""
    if api_key_env and not api_key:
        print(f"warning: ${api_key_env} is empty/unset", file=sys.stderr)
    mgr = _runtime_manager()
    if callable(getattr(mgr, "connect_external", None)):
        result = mgr.connect_external(url, model or "local-model",
                                      api_key=api_key, activate=activate)
    else:
        cfg = _providers().save_custom_local_config(
            str(_data_dir()), url, model or "local-model", api_key,
            activate=activate)
        result = {"base_url": cfg["custom"]["base_url"],
                  "model": cfg["custom"]["model"],
                  "env_overrides": cfg["env_overrides"]}
    _env_warning(result.get("env_overrides") or {})
    print(f"✓ connected {result['model']} at {result['base_url']} "
          "(custom source; managed models untouched)")
    return 0


def cmd_load(preset: str) -> int:
    mgr = _runtime_manager()
    _print_kv(_call(mgr.load, (preset,)))
    print(f"✓ loaded {preset}")
    return 0


def cmd_unload(preset: str | None = None) -> int:
    mgr = _runtime_manager()
    if not preset:
        try:
            status = _call(mgr.status, ()) or {}
        except Exception:  # noqa: BLE001
            status = {}
        preset = _get(status, "loaded", "loaded_model", "current_model",
                      "current")
        if not preset:
            for item in _get(status, "router_models", default=[]) or []:
                state = _get(_get(item, "status", default={}), "value")
                if state == "loaded":
                    preset = _get(item, "id")
                    break
    if not preset:
        print("usage: atlas local unload <preset> "
              "(no loaded model detected)", file=sys.stderr)
        return 2
    _print_kv(_call(mgr.unload, (preset,)))
    print(f"✓ unloaded {preset}")
    return 0


def cmd_remove(preset: str) -> int:
    mgr = _runtime_manager()
    result = _call(mgr.remove, (preset,))
    reclaimed = _get(result, "reclaimed_bytes")
    suffix = f" — reclaimed {_fmt_bytes(reclaimed)}" if reclaimed else ""
    if _get(result, "external_file_kept"):
        suffix += " (your GGUF file kept; only registration removed)"
    if _get(result, "was_active"):
        suffix += " (was active; managed slot cleared)"
    print(f"✓ removed {preset}{suffix}")
    return 0


def cmd_status() -> int:
    _print_config_sources()
    mgr = _runtime_manager()
    status = _call(mgr.status, ())
    if status:
        _print_kv(status)
    else:
        print("managed runtime: stopped / not installed")
    return 0


def cmd_runtime(action: str) -> int:
    mgr = _runtime_manager()
    if action == "install":
        fn = next((getattr(mgr, n) for n in
                   ("install_runtime", "ensure_runtime", "install")
                   if callable(getattr(mgr, n, None))), None)
        if fn is None:
            print("error: runtime manager has no runtime install method",
                  file=sys.stderr)
            return 1
        progress = _import_localmodels("progress")
        renderer = _ProgressRenderer(progress.RUNTIME_STAGES)
        try:
            result = _call(fn, (), progress_cb=renderer)
        except BaseException as e:
            if type(e).__name__ == "Cancelled" or \
                    isinstance(e, KeyboardInterrupt):
                renderer.cancelled()
            else:
                renderer.fail(str(e))
            raise
        renderer.finish()
        _print_kv(result)
        print("✓ managed runtime installed")
    elif action == "start":
        _print_kv(_call(mgr.start, ()))
        print("✓ managed runtime started")
    elif action == "stop":
        _print_kv(_call(mgr.stop, ()))
        print("✓ managed runtime stopped")
    elif action == "restart":
        _print_kv(_call(mgr.restart, ()))
        print("✓ managed runtime restarted")
    else:
        print(USAGE, file=sys.stderr)
        return 2
    return 0


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def _parse_config_args(rest: list[str], *, install: bool = False) -> dict:
    """Shared install/config flags -> opts dict (ValueError on misuse)."""
    opts: dict[str, Any] = {"advanced": {}, "files": [],
                            "include_mmproj": None}
    value_flags = {"--quant": "quant", "--context": "context",
                   "--hf": "hf_repo", "--descriptor": "descriptor_file",
                   "--url": "url", "--path": "path",
                   "--revision": "revision",
                   "--context-max": "context_max", "--size": "size_bytes",
                   "--api-key-env": "api_key_env"}
    i = 0
    while i < len(rest):
        arg = rest[i]
        flag, eq, inline = arg.partition("=")
        if flag in value_flags or flag in _ADVANCED_FLAGS \
                or flag == "--file":
            if eq:
                value, i = inline, i + 1
            elif i + 1 < len(rest):
                value, i = rest[i + 1], i + 2
            else:
                raise ValueError(f"{flag} needs a value")
            if flag == "--file":
                opts["files"].append(value)
            elif flag in _ADVANCED_FLAGS:
                opts["advanced"][_ADVANCED_FLAGS[flag]] = value
            elif flag == "--context":
                deployment = _import_localmodels("deployment")
                opts["context"] = deployment.parse_context(value)
            elif flag in ("--context-max", "--size"):
                opts[value_flags[flag]] = int(value)
            else:
                opts[value_flags[flag]] = value
        elif arg == "--mmproj":
            opts["include_mmproj"] = True
            i += 1
        elif arg == "--no-mmproj":
            opts["include_mmproj"] = False
            i += 1
        elif arg in ("--yes", "-y"):
            opts["yes"] = True
            i += 1
        elif arg == "--dry-run":
            opts["dry_run"] = True
            i += 1
        elif arg == "--activate":
            opts["activate"] = True
            i += 1
        elif arg == "--no-activate":
            opts["activate"] = False
            i += 1
        elif not arg.startswith("-") and "model_id" not in opts:
            opts["model_id"] = arg
            i += 1
        elif not arg.startswith("-") and "model" not in opts:
            opts["model"] = arg
            i += 1
        else:
            raise ValueError(f"unknown argument: {arg}")
    return opts


def _argv_of(args: Any, attr: str) -> list[str]:
    if args is None:
        return []
    if isinstance(args, (list, tuple)):
        return [str(a) for a in args]
    return [str(a) for a in (getattr(args, attr, None) or [])]


def _dispatch_common(cmd: str, rest: list[str]) -> int | None:
    """Commands shared by `atlas local` and `atlas models`."""
    if cmd == "install":
        opts = _parse_config_args(rest, install=True)
        if not (opts.get("model_id") or opts.get("hf_repo")
                or opts.get("descriptor_file") or opts.get("url")
                or opts.get("path")):
            print("usage: atlas local install <id> [options] "
                  "(or --hf ORG/REPO --file F.gguf)", file=sys.stderr)
            return 2
        return cmd_install(opts)
    if cmd == "list":
        return cmd_list()
    if cmd in ("select", "switch"):
        if not rest:
            print("usage: atlas models switch <preset>", file=sys.stderr)
            return 2
        return cmd_select(rest[0])
    if cmd == "config":
        if not rest:
            print("usage: atlas models config <preset> [--context N] …",
                  file=sys.stderr)
            return 2
        return cmd_config(rest[0], _parse_config_args(rest[1:]))
    if cmd == "connect":
        if not rest:
            print("usage: atlas models connect <url> [model]",
                  file=sys.stderr)
            return 2
        opts = _parse_config_args(rest[1:])
        return cmd_connect(rest[0], opts.get("model_id"),
                           api_key_env=opts.get("api_key_env"),
                           activate=opts.get("activate", True))
    if cmd == "remove":
        if not rest:
            print("usage: atlas models remove <preset>", file=sys.stderr)
            return 2
        return cmd_remove(rest[0])
    if cmd == "status":
        return cmd_status()
    return None


def _guarded(fn) -> int:
    try:
        return fn()
    except LocalModelsUnavailable as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("cancelled", file=sys.stderr)
        return 130
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 — CLI surface, minimal output
        if os.environ.get("ATLAS_DEBUG"):
            raise
        print(f"error: {e}", file=sys.stderr)
        return 1


def dispatch(args: Any = None) -> int:
    """``atlas local`` entry (args.local_args or a raw list)."""
    argv = _argv_of(args, "local_args")
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE, end="")
        return 0
    cmd, rest = argv[0], argv[1:]

    def run() -> int:
        common = _dispatch_common(cmd, rest)
        if common is not None:
            return common
        if cmd == "hardware":
            return cmd_hardware()
        if cmd == "catalogue":
            return cmd_catalogue(show_all="--all" in rest)
        if cmd in ("probe", "benchmark"):
            if not rest:
                print(f"usage: atlas local {cmd} <preset>",
                      file=sys.stderr)
                return 2
            return {"probe": cmd_probe,
                    "benchmark": cmd_benchmark}[cmd](rest[0])
        if cmd == "catalogue-update":
            if not rest:
                print("usage: atlas local catalogue-update <https-url>",
                      file=sys.stderr)
                return 2
            return cmd_catalogue_update(rest[0])
        if cmd == "load":
            if not rest:
                print("usage: atlas local load <preset>", file=sys.stderr)
                return 2
            return cmd_load(rest[0])
        if cmd == "unload":
            return cmd_unload(rest[0] if rest else None)
        if cmd == "runtime":
            if not rest:
                print("usage: atlas local runtime "
                      "install|start|stop|restart", file=sys.stderr)
                return 2
            return cmd_runtime(rest[0])
        print(f"error: unknown local command: {cmd}\n\n{USAGE}",
              file=sys.stderr)
        return 2

    return _guarded(run)


def dispatch_models(args: Any = None) -> int:
    """``atlas models`` entry (args.models_args or a raw list)."""
    argv = _argv_of(args, "models_args")
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(MODELS_USAGE, end="")
        return 0
    cmd, rest = argv[0], argv[1:]

    def run() -> int:
        common = _dispatch_common(cmd, rest)
        if common is not None:
            return common
        if cmd in ("start", "stop", "restart"):
            return cmd_runtime(cmd)
        if cmd == "load":
            if not rest:
                print("usage: atlas models load <preset>", file=sys.stderr)
                return 2
            return cmd_load(rest[0])
        if cmd == "unload":
            return cmd_unload(rest[0] if rest else None)
        print(f"error: unknown models command: {cmd}\n\n{MODELS_USAGE}",
              file=sys.stderr)
        return 2

    return _guarded(run)
