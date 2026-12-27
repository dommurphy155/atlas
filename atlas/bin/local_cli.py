"""``atlas local`` — managed local models (plan §6 CLI parity).

    atlas local hardware              detected host hardware + summary
    atlas local catalogue [--all]     catalogue rated for this host
    atlas local install <id> [--quant Q] [--context N] [--mmproj]
    atlas local list                  installed managed models
    atlas local load <preset>         load a model in the managed runtime
    atlas local unload [preset]       unload (default: current)
    atlas local remove <preset>       uninstall a managed model
    atlas local status                config sources + runtime status
    atlas local select <preset>       start+load+activate managed model
    atlas local probe <preset>        tool-call probe suite
    atlas local benchmark <preset>    measured tok/s vs estimate
    atlas local catalogue-update URL  verified remote catalogue refresh
    atlas local runtime install|start|stop

The heavy lifting lives in ``localmodels/`` (hardware / estimator /
catalogue / runtime_manager), imported lazily per command so a partial
install fails with a clear message instead of breaking the whole CLI.
This module is a thin control plane: minimal output, no supervision —
the managed llama-server runs as its own service (plan §4.5).
"""
from __future__ import annotations

import inspect
import os
import sys
from pathlib import Path
from typing import Any

USAGE = """\
usage: atlas local <command> [args]

  hardware                     detected host hardware
  catalogue [--all]            models rated for this host (--all: show all)
  install <id> [--quant Q] [--context N] [--mmproj]
                               download + register a catalogue model
  list                         installed managed models
  load <preset>                load a model in the managed runtime
  unload [preset]              unload a model (default: current)
  remove <preset>              uninstall a managed model
  status                       config sources + managed runtime status
  select <preset>              start + load + activate managed model
  probe <preset>               tool-call probe suite (measured, not claimed)
  benchmark <preset>           measured tok/s recorded beside estimate
  catalogue-update <url>       fetch verified remote catalogue (fail-closed)
  runtime install|start|stop   managed llama.cpp runtime lifecycle
"""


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
    summarize = getattr(hardware, "summarize", None)
    if callable(summarize):
        summary = _call(summarize, (profile,))
        if summary:
            _print_kv(summary)
            return 0
    _print_kv(profile)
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
        print("  ".join(bits))
        for warning in _get(info, "warnings", default=[]) or []:
            print(f"  warning: {warning}")
    if hidden:
        print(f"({hidden} model(s) hidden — `atlas local catalogue --all` to show)")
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


def cmd_install(model_id: str, quant: str | None = None,
                context: int | None = None,
                include_mmproj: bool = False) -> int:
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
    if not (isinstance(_reg, dict) and _reg.get("runtime")):
        print("installing managed llama.cpp runtime…")
        hardware = _import_localmodels("hardware")
        profile = _call(hardware.detect_hardware, (str(_data_dir()),), ())
        _print_kv(_call(mgr.install_runtime, (), hardware=profile))
    kwargs: dict[str, Any] = {}
    if context:
        kwargs["context"] = context
    if include_mmproj:
        kwargs["include_mmproj"] = True
    # Real interface: install_model(entry, quant, context=...).
    # Tolerate an id-based variant if the manager ever changes.
    try:
        params = list(inspect.signature(mgr.install_model).parameters)
    except (TypeError, ValueError):
        params = []
    if params and params[0] in ("entry", "catalogue_entry", "model_entry"):
        result = _call(mgr.install_model, (entry, quant or _default_quant(entry)),
                       **kwargs)
    else:
        if quant:
            kwargs["quant"] = quant
        result = _call(mgr.install_model, (model_id,), **kwargs)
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
    installed = _call(mgr.installed, ()) or []
    if isinstance(installed, dict):  # registry {runtime, models, jobs}
        installed = installed.get("models") or []
    if not installed:
        print("no managed models installed")
        return 0
    for item in installed:
        name = _get(item, "preset_name", "id", "catalogue_id", "model",
                    default="?")
        bits = [str(name)]
        quant = _get(item, "quant")
        if quant:
            bits.append(str(quant))
        size = _get(item, "size_bytes", "size")
        if size:
            bits.append(_fmt_bytes(size))
        ctx = _get(item, "context", "context_length")
        if ctx:
            bits.append(f"ctx {ctx}")
        print("  ".join(bits))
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
    _print_kv(_call(mgr.remove, (preset,)))
    print(f"✓ removed {preset}")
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
        _print_kv(_call(fn, ()))
        print("✓ managed runtime installed")
    elif action == "start":
        _print_kv(_call(mgr.start, ()))
        print("✓ managed runtime started")
    elif action == "stop":
        _print_kv(_call(mgr.stop, ()))
        print("✓ managed runtime stopped")
    else:
        print(USAGE, file=sys.stderr)
        return 2
    return 0


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def _parse_install_args(rest: list[str]):
    model_id = quant = None
    context = None
    include_mmproj = False
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--quant" and i + 1 < len(rest):
            quant = rest[i + 1]
            i += 2
        elif arg.startswith("--quant="):
            quant = arg.split("=", 1)[1]
            i += 1
        elif arg == "--context" and i + 1 < len(rest):
            context = int(rest[i + 1])
            i += 2
        elif arg.startswith("--context="):
            context = int(arg.split("=", 1)[1])
            i += 1
        elif arg == "--mmproj":
            include_mmproj = True
            i += 1
        elif not arg.startswith("-") and model_id is None:
            model_id = arg
            i += 1
        else:
            raise ValueError(f"unknown install argument: {arg}")
    return model_id, quant, context, include_mmproj


def dispatch(args: Any = None) -> int:
    """Entry point from atlas/bin/atlas (args.local_args) or a raw list."""
    if args is None:
        argv: list[str] = []
    elif isinstance(args, (list, tuple)):
        argv = [str(a) for a in args]
    else:
        argv = [str(a) for a in (getattr(args, "local_args", None) or [])]
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE, end="")
        return 0
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "hardware":
            return cmd_hardware()
        if cmd == "catalogue":
            return cmd_catalogue(show_all="--all" in rest)
        if cmd == "install":
            model_id, quant, context, mmproj = _parse_install_args(rest)
            if not model_id:
                print("usage: atlas local install <id> [--quant Q] "
                      "[--context N] [--mmproj]", file=sys.stderr)
                return 2
            return cmd_install(model_id, quant, context, mmproj)
        if cmd == "list":
            return cmd_list()
        if cmd in ("select", "probe", "benchmark"):
            if not rest:
                print(f"usage: atlas local {cmd} <preset>", file=sys.stderr)
                return 2
            return {"select": cmd_select, "probe": cmd_probe,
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
        if cmd == "remove":
            if not rest:
                print("usage: atlas local remove <preset>", file=sys.stderr)
                return 2
            return cmd_remove(rest[0])
        if cmd == "status":
            return cmd_status()
        if cmd == "runtime":
            if not rest:
                print("usage: atlas local runtime install|start|stop",
                      file=sys.stderr)
                return 2
            return cmd_runtime(rest[0])
    except LocalModelsUnavailable as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 — CLI surface, minimal output
        if os.environ.get("ATLAS_DEBUG"):
            raise
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"error: unknown local command: {cmd}\n\n{USAGE}", file=sys.stderr)
    return 2
