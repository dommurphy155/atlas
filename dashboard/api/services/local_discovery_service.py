"""Local model discovery service — dashboard view of managed local models.

Thin wrapper over the shared ``localmodels`` package (hardware detection,
catalogue, estimator, runtime manager; plan §4/§6) plus the two-source
local config in ``proxy.providers`` (§5.4). Everything is imported lazily
and defensively: the dashboard must boot and the Models page must render
even when ``localmodels`` (or the managed-config split in providers.py)
has not landed yet — absence surfaces as a clear ``ok: False`` payload /
``LocalDiscoveryError``, never an import crash.

Process ownership (plan §4.5): llama-server is its own service managed by
``RuntimeManager`` through ``runtime_pkg``. This module never spawns it.
The only threads here are dashboard-side *job runners* that call into the
service layer for long installs/benchmarks and record progress for
polling; killing the dashboard does not kill inference.
"""
from __future__ import annotations

import dataclasses
import importlib
import inspect
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ..config import REPO_ROOT


class LocalDiscoveryError(Exception):
    """User-facing failure with an HTTP status for the router to map."""

    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Lazy imports (parallel builders; plan interfaces)
# ---------------------------------------------------------------------------
def _ensure_paths() -> None:
    for p in (REPO_ROOT, REPO_ROOT / "atlas" / "bin", REPO_ROOT / "atlas"):
        s = str(p)
        if s not in sys.path:
            sys.path.insert(0, s)


def _load(short: str):
    """Import ``localmodels.<short>`` or return None when absent/broken.

    Import errors inside the module are reported the same as absence for
    GET payloads, but the message is kept so the UI can show *why*.
    """
    _ensure_paths()
    last: Exception | None = None
    for name in (f"localmodels.{short}", f"bin.localmodels.{short}",
                 f"atlas.bin.localmodels.{short}"):
        try:
            return importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 — defensive by design
            last = exc
    _load.last_error = f"{type(last).__name__}: {last}" if last else "not found"
    return None


_load.last_error = ""  # type: ignore[attr-defined]


def _providers():
    _ensure_paths()
    try:
        return importlib.import_module("proxy.providers")
    except Exception:  # noqa: BLE001
        return None


def _first_attr(obj: Any, names: tuple[str, ...]):
    for n in names:
        fn = getattr(obj, n, None)
        if callable(fn):
            return fn
    return None


def _call(fn: Callable, *arg_variants: tuple[tuple, dict]):
    """Try call shapes in order; only TypeError moves to the next shape."""
    last: TypeError | None = None
    for args, kwargs in arg_variants:
        try:
            return fn(*args, **kwargs)
        except TypeError as exc:
            last = exc
    raise last  # type: ignore[misc]


def _plain(obj: Any) -> Any:
    """Dataclass / pydantic / object-with-to_dict -> JSON-plain data."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_plain(v) for v in obj]
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _plain(dataclasses.asdict(obj))
    for meth in ("model_dump", "to_dict", "as_dict", "dict"):
        fn = getattr(obj, meth, None)
        if callable(fn):
            try:
                return _plain(fn())
            except Exception:  # noqa: BLE001
                pass
    if hasattr(obj, "__dict__"):
        return {k: _plain(v) for k, v in vars(obj).items()
                if not k.startswith("_")}
    return str(obj)


def data_dir() -> Path:
    env = os.environ.get("ATLAS_DATA_DIR")
    return Path(env) if env else REPO_ROOT / "data"


# ---------------------------------------------------------------------------
# Env overrides + two-source config (§5.4)
# ---------------------------------------------------------------------------
_ENV_VARS = ("ATLAS_LOCAL_BASE_URL", "ATLAS_LOCAL_MODEL", "ATLAS_LOCAL_API_KEY")


def env_overrides() -> dict[str, Any]:
    """ATLAS_LOCAL_* overrides, surfaced instead of silently winning.

    The API key value is never echoed — presence only.
    """
    active: dict[str, Any] = {}
    for name in _ENV_VARS:
        val = os.environ.get(name)
        if val:
            active[name] = True if name.endswith("API_KEY") else val
    return {
        "active": bool(active),
        "vars": active,
        "warning": (
            "Env override active: " + ", ".join(sorted(active))
            + " — stored local config is ignored until the env var is unset."
        ) if active else "",
    }


def _sanitise_slot(slot: Any) -> dict[str, Any]:
    slot = _plain(slot) if isinstance(slot, dict) else {}
    if not isinstance(slot, dict):
        slot = {}
    return {
        "base_url": str(slot.get("base_url") or ""),
        "model": str(slot.get("model") or ""),
        # api_key_ref defaults to "api_keys.txt" even when unconfigured;
        # only report a key when the slot is actually configured.
        "has_api_key": bool(slot.get("api_key"))
        or bool(slot.get("base_url") and slot.get("api_key_ref")),
        "runtime_version": slot.get("runtime_version"),
    }


def local_config() -> dict[str, Any]:
    """Two-source local config, sanitised (no key values), old-shape safe."""
    prov = _providers()
    raw: Any = {}
    if prov is not None:
        fn = _first_attr(prov, ("load_local_config",))
        if fn is not None:
            try:
                raw = _plain(_call(fn, ((str(data_dir()),), {}),
                                   ((data_dir(),), {})))
            except Exception:  # noqa: BLE001
                raw = {}
    if not isinstance(raw, dict):
        raw = {}
    if "custom" in raw or "managed" in raw or "active_source" in raw:
        custom = _sanitise_slot(raw.get("custom"))
        managed = _sanitise_slot(raw.get("managed"))
        active_source = raw.get("active_source")
        if active_source not in ("custom", "managed"):
            active_source = "custom"
    else:  # legacy flat {base_url, model, api_key} -> custom slot
        custom = _sanitise_slot(raw)
        managed = _sanitise_slot({})
        active_source = "custom"
    active = managed if active_source == "managed" else custom
    return {
        "active_source": active_source,
        "custom": custom,
        "managed": managed,
        "base_url": active["base_url"],
        "model": active["model"],
        "has_api_key": active["has_api_key"],
        "env_overrides": env_overrides(),
    }


def _save_slot(kind: str, base_url: str, model: str,
               api_key: str | None = None,
               runtime_version: str | None = None) -> dict[str, Any]:
    """Write one config slot via providers.py; never clobber the other.

    ``kind`` is "custom" or "managed". When the §5.4 split has not landed
    yet, custom falls back to the legacy flat save (today's behaviour);
    managed refuses rather than overwriting the user's custom server.
    """
    prov = _providers()
    if prov is None:
        raise LocalDiscoveryError("proxy.providers is unavailable")
    names = ((f"save_{kind}_local_config", f"save_{kind}"))
    fn = _first_attr(prov, names)
    dd = str(data_dir())
    if fn is None:
        if kind == "custom":
            legacy = _first_attr(prov, ("save_local_config",))
            if legacy is not None:
                saved = _plain(legacy(dd, base_url, model, api_key or ""))
                return _sanitise_slot(saved if isinstance(saved, dict)
                                      else {"base_url": base_url,
                                            "model": model,
                                            "api_key": api_key})
        raise LocalDiscoveryError(
            f"Managed local config is not available yet "
            f"(proxy.providers has no save_{kind}_local_config) — "
            f"the local-discovery backend is still being built.")
    variants: list[tuple[tuple, dict]] = [
        ((dd, base_url, model, api_key or ""), {}),
        ((dd,), {"base_url": base_url, "model": model,
                 "api_key": api_key or ""}),
        ((dd, {"base_url": base_url, "model": model,
               "api_key": api_key or "",
               "runtime_version": runtime_version}), {}),
        ((dd, base_url, model), {}),
    ]
    if runtime_version:
        variants.insert(0, ((dd, base_url, model, api_key or ""),
                            {"runtime_version": runtime_version}))
    saved = _plain(_call(fn, *variants))
    if isinstance(saved, dict) and ("custom" in saved or "managed" in saved):
        return _sanitise_slot(saved.get(kind))
    if isinstance(saved, dict) and saved:
        return _sanitise_slot(saved)
    return {"base_url": base_url, "model": model,
            "has_api_key": bool(api_key), "runtime_version": runtime_version}


def save_custom(base_url: str, model: str,
                api_key: str | None = None) -> dict[str, Any]:
    return _save_slot("custom", base_url, model, api_key)


def save_managed(base_url: str, model: str,
                 runtime_version: str | None = None) -> dict[str, Any]:
    # Managed key lives in api_keys.txt (0600, --api-key-file); config
    # stores a reference, so no key value passes through here.
    return _save_slot("managed", base_url, model, None, runtime_version)


def set_active(source: str) -> None:
    prov = _providers()
    fn = _first_attr(prov, ("set_active_local_source", "set_active")) \
        if prov is not None else None
    if fn is None:
        raise LocalDiscoveryError(
            "Managed local config is not available yet "
            "(proxy.providers has no set_active_local_source) — "
            "the local-discovery backend is still being built.")
    _call(fn, ((str(data_dir()), source), {}), ((source,), {}),
          ((str(data_dir()),), {"source": source}))


# ---------------------------------------------------------------------------
# Hardware (§4.1)
# ---------------------------------------------------------------------------
_hw_cache: dict[str, Any] = {"at": 0.0, "payload": None}
_HW_TTL = 3600.0


def hardware(refresh: bool = False) -> dict[str, Any]:
    now = time.time()
    if not refresh and _hw_cache["payload"] is not None \
            and now - _hw_cache["at"] < _HW_TTL:
        return _hw_cache["payload"]
    mod = _load("hardware")
    if mod is None:
        return {"ok": False, "available": False,
                "error": "Hardware detection is not available yet "
                         f"(localmodels.hardware: {_load.last_error}).",
                "hardware": None, "summary": None,
                "env_overrides": env_overrides()}
    detect = _first_attr(mod, ("detect_hardware", "detect", "probe"))
    if detect is None:
        return {"ok": False, "available": False,
                "error": "localmodels.hardware has no detect_hardware().",
                "hardware": None, "summary": None,
                "env_overrides": env_overrides()}
    try:
        profile = _call(
            detect,
            ((), {"data_dir": str(data_dir()), "refresh": refresh}),
            ((str(data_dir()),), {"refresh": refresh}),
            ((), {"refresh": refresh}),
            ((), {}),
        )
    except Exception as exc:  # noqa: BLE001 — surface, never crash page
        return {"ok": False, "available": True,
                "error": f"Hardware detection failed: {exc}",
                "hardware": None, "summary": None,
                "env_overrides": env_overrides()}
    plain = _plain(profile)
    summary = None
    summarise = _first_attr(mod, ("summarize", "summarise", "summary"))
    if summarise is not None:
        try:
            summary = _plain(_call(summarise, ((profile,), {}),
                                   ((plain,), {})))
        except Exception:  # noqa: BLE001
            summary = None
    payload = {"ok": True, "available": True, "hardware": plain,
               "summary": summary, "env_overrides": env_overrides()}
    _hw_cache.update(at=now, payload=payload)
    return payload


# ---------------------------------------------------------------------------
# Catalogue + estimator (§4.2/§4.3)
# ---------------------------------------------------------------------------
def _entry_id(e: dict) -> str:
    return str(e.get("catalogue_id") or e.get("id") or e.get("name") or "")


def _normalise_entry(e: Any) -> dict[str, Any]:
    e = _plain(e)
    if not isinstance(e, dict):
        return {"id": str(e), "name": str(e), "quants": []}
    out = dict(e)
    out["id"] = _entry_id(e)
    out["catalogue_id"] = out["id"]
    out["name"] = str(e.get("display_name") or e.get("name") or out["id"])
    params = e.get("params") if isinstance(e.get("params"), dict) else {}
    out["params_total"] = e.get("params_total") or params.get("total") \
        or e.get("total_params")
    out["params_active"] = e.get("params_active") or params.get("active") \
        or e.get("active_params")
    ctx = e.get("context") if isinstance(e.get("context"), dict) else {}
    out["context_native"] = e.get("context_native") or ctx.get("native")
    out["context_recommended"] = e.get("context_recommended") \
        or ctx.get("recommended")
    licence = e.get("licence") or e.get("license") or {}
    if isinstance(licence, str):
        licence = {"name": licence}
    out["licence"] = licence if isinstance(licence, dict) else {}
    out["gated"] = bool(e.get("gated") or out["licence"].get("gated"))
    quants = []
    for q in e.get("quants") or []:
        q = _plain(q)
        if isinstance(q, str):
            q = {"name": q}
        if not isinstance(q, dict):
            continue
        q = dict(q)
        q["name"] = str(q.get("name") or q.get("quant") or "")
        if not q.get("size_bytes"):
            files = q.get("files") or []
            total = sum(int(f.get("size_bytes") or 0) for f in files
                        if isinstance(f, dict))
            q["size_bytes"] = total or q.get("download_size_bytes")
        quants.append(q)
    out["quants"] = quants
    return out


def _merge_verdicts(entries: list[dict], verdicts: Any) -> list[dict]:
    """Fold estimator output into entries, whatever shape it arrived in.

    Accepted: already-enriched entries; flat verdicts keyed by
    (catalogue_id, quant); {id: verdict} / {id: {quant: verdict}} maps.
    """
    verdicts = _plain(verdicts)
    if isinstance(verdicts, dict):
        # Enriched catalogue dict or id->verdict map.
        inner = verdicts.get("models") or verdicts.get("entries") \
            or verdicts.get("catalogue")
        if isinstance(inner, list):
            verdicts = inner
        else:
            flat = []
            for cid, v in verdicts.items():
                if isinstance(v, dict) and v and all(
                        isinstance(x, dict) for x in v.values()) \
                        and "rating" not in v:
                    for quant, vv in v.items():
                        flat.append({"catalogue_id": cid, "quant": quant,
                                     **vv})
                elif isinstance(v, dict):
                    flat.append({"catalogue_id": cid, **v})
            verdicts = flat
    if not isinstance(verdicts, list) or not verdicts:
        return entries
    if all(isinstance(v, dict) and "estimate" in v for v in verdicts):
        # estimator.rate_catalogue rows: best quant per entry.
        flat = []
        for v in verdicts:
            est = v.get("estimate") if isinstance(v.get("estimate"), dict) else {}
            entry = v.get("entry") if isinstance(v.get("entry"), dict) else {}
            quant = v.get("quant")
            flat.append({
                "catalogue_id": est.get("catalogue_id") or _entry_id(entry),
                "quant": est.get("quant") or (
                    quant.get("name") if isinstance(quant, dict) else quant),
                **est})
        verdicts = flat
    # Enriched entries: they carry quants/name of their own.
    if all(isinstance(v, dict) and ("quants" in v or "display_name" in v)
           for v in verdicts):
        by_id = {_entry_id(_plain(v)): v for v in verdicts}
        merged = []
        for e in entries:
            v = by_id.get(e["id"])
            merged.append(_normalise_entry({**e, **_plain(v)})
                          if v else e)
        return merged
    by_key: dict[tuple[str, str], dict] = {}
    by_id_only: dict[str, dict] = {}
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        cid = _entry_id(v)
        quant = str(v.get("quant") or "")
        if quant:
            by_key[(cid, quant)] = v
        else:
            by_id_only[cid] = v
    for e in entries:
        for q in e["quants"]:
            v = by_key.get((e["id"], q["name"])) or by_id_only.get(e["id"])
            if v:
                for k, val in v.items():
                    if k not in ("catalogue_id", "id", "quant", "name"):
                        q[k] = val  # estimator verdict wins over catalogue
        v = by_id_only.get(e["id"])
        if v:
            for k in ("rating", "agent_ready", "recommended_context",
                      "warnings"):
                if k in v and k not in e:
                    e[k] = v[k]
    return entries


_GOOD_RATINGS = {"runs_well", "limitations", "runs_with_limitations"}


def _entry_recommended(e: dict) -> bool:
    if e.get("agent_ready"):
        return True
    ratings = [q.get("rating") for q in e.get("quants") or []]
    if e.get("rating"):
        ratings.append(e["rating"])
    if not any(ratings):
        return True  # unrated (estimator absent) — do not hide the catalogue
    return any(r in _GOOD_RATINGS for r in ratings) or any(
        q.get("agent_ready") for q in e.get("quants") or [])


def catalogue(show_all: bool = False, context: int = 32768,
              kv_quant: str = "q8_0") -> dict[str, Any]:
    cat_mod = _load("catalogue")
    if cat_mod is None:
        return {"ok": False, "available": False, "models": [], "count": 0,
                "error": "Local model catalogue is not available yet "
                         f"(localmodels.catalogue: {_load.last_error}).",
                "context": context, "kv_quant": kv_quant,
                "show_all": show_all, "env_overrides": env_overrides()}
    load = _first_attr(cat_mod, ("load_catalogue", "load", "catalogue"))
    if load is None:
        return {"ok": False, "available": False, "models": [], "count": 0,
                "error": "localmodels.catalogue has no load_catalogue().",
                "context": context, "kv_quant": kv_quant,
                "show_all": show_all, "env_overrides": env_overrides()}
    try:
        raw = _plain(_call(load, ((), {}), ((str(data_dir()),), {})))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "available": True, "models": [], "count": 0,
                "error": f"Catalogue failed to load: {exc}",
                "context": context, "kv_quant": kv_quant,
                "show_all": show_all, "env_overrides": env_overrides()}
    meta: dict[str, Any] = {}
    if isinstance(raw, dict):
        meta = {k: raw.get(k) for k in
                ("schema_version", "catalogue_version", "generated_at",
                 "version") if raw.get(k) is not None}
        items = raw.get("models") or raw.get("entries") \
            or raw.get("catalogue") or []
    else:
        items = raw or []
    entries = [_normalise_entry(e) for e in items]

    est_error = ""
    est_mod = _load("estimator")
    hw = hardware()
    profile = hw.get("hardware")
    if est_mod is not None and profile is not None:
        rate = _first_attr(est_mod, ("rate_catalogue", "rate"))
        estimate = _first_attr(est_mod, ("estimate",))
        try:
            if estimate is not None:
                # Per-quant verdicts: the quant picker must not show the
                # best quant's rating beside a different quant.
                verdicts = []
                for raw_entry, e in zip(items, entries):
                    raw_quants = (raw_entry.get("quants")
                                  if isinstance(raw_entry, dict) else None) \
                        or e["quants"] or [{"name": ""}]
                    for raw_q in raw_quants:
                        v = _call(
                            estimate,
                            ((raw_entry, raw_q, profile),
                             {"context": context, "kv_quant": kv_quant}),
                            ((e, raw_q, profile),
                             {"context": context, "kv_quant": kv_quant}),
                        )
                        v = _plain(v)
                        if isinstance(v, dict) and v:
                            qname = v.get("quant") or (
                                raw_q.get("name")
                                if isinstance(raw_q, dict) else "")
                            verdicts.append({"catalogue_id": e["id"],
                                             "quant": qname, **v})
                entries = _merge_verdicts(entries, verdicts)
            if rate is not None:
                # Ranking only (tool/coding -> fit -> speed); show_all so
                # browse-all keeps estimator order too.
                try:
                    rows = _plain(_call(
                        rate,
                        ((items, profile),
                         {"context": context, "kv_quant": kv_quant,
                          "show_all": True}),
                        ((items, profile),
                         {"context": context, "kv_quant": kv_quant}),
                    ))
                    order = {}
                    if isinstance(rows, list):
                        for i, row in enumerate(rows):
                            if isinstance(row, dict):
                                entry = row.get("entry") or row
                                if isinstance(entry, dict):
                                    order[_entry_id(entry)] = i
                    if order:
                        entries.sort(key=lambda e: order.get(e["id"],
                                                             len(order)))
                        if estimate is None:
                            entries = _merge_verdicts(entries, rows)
                except Exception:  # noqa: BLE001 — ranking is cosmetic
                    pass
        except Exception as exc:  # noqa: BLE001 — unrated beats broken
            est_error = f"Estimator unavailable: {exc}"
    elif est_mod is None:
        est_error = ("Estimator not available yet "
                     f"(localmodels.estimator: {_load.last_error}); "
                     "showing catalogue without ratings.")

    total = len(entries)
    if not show_all:
        entries = [e for e in entries if _entry_recommended(e)]
    return {"ok": True, "available": True, "models": entries,
            "count": len(entries), "total": total, "context": context,
            "kv_quant": kv_quant, "show_all": show_all,
            "estimator_error": est_error, "hardware_ok": bool(hw.get("ok")),
            **meta, "env_overrides": env_overrides()}


# ---------------------------------------------------------------------------
# Runtime manager (§4.5) + installed registry
# ---------------------------------------------------------------------------
def _manager():
    mod = _load("runtime_manager")
    if mod is None:
        raise LocalDiscoveryError(
            "Managed runtime is not available yet "
            f"(localmodels.runtime_manager: {_load.last_error}).")
    cls = getattr(mod, "RuntimeManager", None)
    if cls is None:
        raise LocalDiscoveryError(
            "localmodels.runtime_manager has no RuntimeManager.")
    try:
        return _call(cls, ((data_dir(),), {}), ((str(data_dir()),), {}),
                     ((), {"data_dir": str(data_dir())}), ((), {}))
    except LocalDiscoveryError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LocalDiscoveryError(f"Runtime manager failed: {exc}") from exc


def _mgr_call(names: tuple[str, ...], *variants: tuple[tuple, dict],
              mgr: Any = None) -> Any:
    mgr = mgr if mgr is not None else _manager()
    fn = _first_attr(mgr, names)
    if fn is None:
        raise LocalDiscoveryError(
            f"Runtime manager does not support {names[0]} yet.")
    return _plain(_call(fn, *variants))


def _registry_from_disk() -> dict[str, Any]:
    path = data_dir() / "local_data" / "installed.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _normalise_installed(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        items = raw.get("models") or raw.get("installed") or []
    else:
        items = raw or []
    out = []
    for m in items:
        m = _plain(m)
        if not isinstance(m, dict):
            continue
        preset = str(m.get("preset_name") or m.get("preset")
                     or m.get("name") or m.get("id") or "")
        # Phantom router `default` entry (plan §4.5): never installed.
        if not preset or preset == "default":
            continue
        out.append({**m, "preset_name": preset})
    return out


def installed() -> dict[str, Any]:
    """Registry + runtime status + disk usage; renders even pre-backend."""
    registry = _registry_from_disk()
    models = _normalise_installed(registry)
    runtime: dict[str, Any] = {}
    if isinstance(registry.get("runtime"), dict):
        runtime = dict(registry["runtime"])
    error = ""
    try:
        mgr = _manager()
    except LocalDiscoveryError as exc:
        mgr, error = None, str(exc)
    if mgr is not None:
        for names, key in ((("installed", "list_installed", "registry",
                             "list_models"), "models"),
                           (("status", "runtime_status"), "runtime")):
            fn = _first_attr(mgr, names)
            if fn is None:
                continue
            try:
                got = _plain(_call(fn, ((), {})))
            except Exception as exc:  # noqa: BLE001
                error = error or f"{names[0]} failed: {exc}"
                continue
            if key == "models" and got:
                models = _normalise_installed(got)
                if isinstance(got, dict) and isinstance(
                        got.get("runtime"), dict):
                    runtime = {**runtime, **got["runtime"]}
            elif key == "runtime" and isinstance(got, dict):
                nested = got.get("runtime")
                flat = {**(nested if isinstance(nested, dict) else {}),
                        **{k: v for k, v in got.items()
                           if k not in ("runtime", "models", "jobs")}}
                runtime = {**runtime, **flat}
    disk_total = sum(int(m.get("size_bytes") or 0) for m in models)
    return {"ok": True, "available": mgr is not None, "error": error,
            "models": models, "count": len(models),
            "disk_total_bytes": disk_total, "runtime": runtime,
            "config": local_config(), "env_overrides": env_overrides()}


def runtime_status() -> dict[str, Any]:
    return installed()["runtime"]


def _log_excerpt(mgr: Any = None) -> str:
    try:
        mgr = mgr if mgr is not None else _manager()
    except LocalDiscoveryError:
        return ""
    fn = _first_attr(mgr, ("log_excerpt", "logs", "recent_logs"))
    if fn is None:
        return ""
    try:
        got = _plain(_call(fn, ((), {}), ((50,), {}),
                           ((), {"lines": 50})))
    except Exception:  # noqa: BLE001
        return ""
    if isinstance(got, list):
        return "\n".join(str(x) for x in got[-50:])
    return str(got or "")[-4000:]


def runtime_action(action: str) -> dict[str, Any]:
    """start|stop|restart the managed llama-server *service*."""
    if action not in ("start", "stop", "restart"):
        raise LocalDiscoveryError(f"Unknown runtime action: {action}", 400)
    mgr = _manager()
    names = (f"{action}_runtime", action, f"runtime_{action}")
    try:
        result = _mgr_call(names, ((), {}), mgr=mgr)
    except LocalDiscoveryError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": action, "error": str(exc),
                "runtime": runtime_status(), "log_excerpt": _log_excerpt(mgr)}
    if isinstance(result, dict):
        ok = bool(result.get("ok", True))
        out = {"ok": ok, "action": action, **result}
    else:
        out = {"ok": True, "action": action, "result": result}
    out["runtime"] = runtime_status()
    if not out["ok"]:
        out["log_excerpt"] = _log_excerpt(mgr)
    return out


def load_model(preset: str, load: bool = True) -> dict[str, Any]:
    names = ("load_model", "load") if load else ("unload_model", "unload")
    try:
        result = _mgr_call(names, ((preset,), {}),
                           ((), {"preset_name": preset}))
    except LocalDiscoveryError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "preset_name": preset, "error": str(exc),
                "log_excerpt": _log_excerpt()}
    if isinstance(result, dict):
        return {"ok": bool(result.get("ok", True)),
                "preset_name": preset, **result}
    return {"ok": True, "preset_name": preset}


def delete_model(preset: str) -> dict[str, Any]:
    try:
        result = _mgr_call(
            ("uninstall_model", "remove_model", "delete_model",
             "uninstall", "remove", "delete"),
            ((preset,), {}), ((), {"preset_name": preset}))
    except LocalDiscoveryError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LocalDiscoveryError(
            f"Could not delete {preset}: {exc}", 502) from exc
    if isinstance(result, dict) and result.get("ok") is False:
        raise LocalDiscoveryError(
            str(result.get("error") or f"Could not delete {preset}"), 502)
    return {"ok": True, "preset_name": preset,
            "result": result if isinstance(result, dict) else None,
            "installed": installed()}


def select_model(preset: str) -> dict[str, Any]:
    """Register managed model as the active local provider + switch.

    Writes the managed slot only (custom server untouched, §5.4), sets
    active_source=managed, then the existing switch flow (routing file +
    proxy restart). Env overrides still win at runtime — say so.
    """
    info = installed()
    match = next((m for m in info["models"]
                   if m["preset_name"] == preset), None)
    if match is None:
        raise LocalDiscoveryError(
            f"{preset} is not installed as a managed model.", 404)
    runtime = info.get("runtime") or {}
    base_url = str(runtime.get("base_url") or "")
    if not base_url and runtime.get("port"):
        base_url = f"http://127.0.0.1:{int(runtime['port'])}/v1"
    if not base_url:
        cfg = local_config()
        base_url = cfg["managed"]["base_url"]
    if not base_url:
        raise LocalDiscoveryError(
            "Managed runtime has no known port yet — install/start the "
            "runtime first, then select the model.")
    load_note = ""
    try:
        mgr = _manager()
        fn = _first_attr(mgr, ("select",))
        if fn is not None:
            got = _plain(_call(fn, ((preset,), {})))
            if isinstance(got, dict) and got.get("load_error"):
                load_note = f"Load failed: {got['load_error']}"
    except Exception as exc:  # noqa: BLE001 — registration still proceeds
        load_note = f"Load failed: {exc}"
    save_managed(base_url, preset,
                 runtime_version=runtime.get("version"))
    set_active("managed")
    from . import model_service
    switch = model_service.switch("local", preset)
    env = env_overrides()
    return {"ok": bool(switch.get("ok")), "preset_name": preset,
            "active_source": "managed", "base_url": base_url,
            "switch": switch, "env_overrides": env,
            "warning": env["warning"] or load_note}


# ---------------------------------------------------------------------------
# Jobs — dashboard-side runner calling the service layer (plan §4.4/§6).
# llama-server itself is never a dashboard child (§4.5).
# ---------------------------------------------------------------------------
_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()
_TERMINAL = {"ready", "done", "error", "cancelled", "failed"}


def _job_view(job: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def _start_job(kind: str, label: str,
               fn: Callable[[Callable[[float, str], None],
                             threading.Event], Any]) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:16]
    cancel = threading.Event()
    job: dict[str, Any] = {
        "id": job_id, "kind": kind, "label": label, "state": "queued",
        "progress": 0.0, "message": "", "error": "",
        "created_at": time.time(), "updated_at": time.time(),
        "result": None, "_cancel": cancel,
    }
    with _jobs_lock:
        _jobs[job_id] = job

    def progress(p: Any, message: str = "") -> None:
        # Manager progress callbacks may pass an event dict
        # ({fraction|progress, message|state}) instead of a float.
        if isinstance(p, dict):
            message = message or str(p.get("message") or p.get("state") or "")
            p = p.get("fraction", p.get("progress", 0.0))
        if cancel.is_set():
            # Cooperative cancel: the manager's own cancel_event is not
            # shared with us, so abort from inside its progress hook.
            raise RuntimeError("cancelled")
        with _jobs_lock:
            if job["state"] in _TERMINAL:
                return
            job["state"] = "running"
            try:
                job["progress"] = max(0.0, min(1.0, float(p)))
            except (TypeError, ValueError):
                pass
            if message:
                job["message"] = str(message)
            job["updated_at"] = time.time()

    def run() -> None:
        with _jobs_lock:
            if cancel.is_set():
                job.update(state="cancelled", updated_at=time.time())
                return
            job.update(state="running", updated_at=time.time())
        try:
            result = fn(progress, cancel)
        except Exception as exc:  # noqa: BLE001 — job error, not a crash
            with _jobs_lock:
                job.update(state="cancelled" if cancel.is_set() else "error",
                           error=str(exc), updated_at=time.time(),
                           log_excerpt=_log_excerpt())
            return
        with _jobs_lock:
            if cancel.is_set() and job["state"] not in _TERMINAL:
                job.update(state="cancelled", updated_at=time.time())
            else:
                result = _plain(result)
                failed = isinstance(result, dict) \
                    and result.get("ok") is False
                if isinstance(result, dict) and (
                        result.get("note") or result.get("message")):
                    job["message"] = str(result.get("note")
                                         or result.get("message"))
                job.update(
                    state="error" if failed else "ready",
                    progress=1.0, result=result,
                    error=str(result.get("error") or "") if failed else "",
                    updated_at=time.time())
                if failed:
                    job["log_excerpt"] = _log_excerpt()

    threading.Thread(target=run, name=f"local-job-{job_id}",
                     daemon=True).start()
    return _job_view(job)


def _with_progress(fn: Callable, progress, cancel, *variants):
    """Call a manager method, passing progress/cancel when it accepts them."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    extra: dict[str, Any] = {}
    for key, val in (("progress", progress), ("progress_cb", progress),
                     ("on_progress", progress), ("cancel_event", cancel),
                     ("cancel", cancel)):
        if key in params:
            extra[key] = val
    shaped = tuple((args, {**kwargs, **extra}) for args, kwargs in variants)
    return _call(fn, *shaped)


def install_runtime_job() -> dict[str, Any]:
    mgr = _manager()  # fail fast (503) before creating a doomed job
    fn = _first_attr(mgr, ("install_runtime", "install",
                           "ensure_runtime", "update_runtime"))
    if fn is None:
        raise LocalDiscoveryError(
            "Runtime manager does not support install_runtime yet.")

    profile = hardware().get("hardware")

    def run(progress, cancel):
        return _with_progress(fn, progress, cancel,
                              ((), {"hardware": profile}), ((), {}))

    return _start_job("install_runtime", "Install managed runtime", run)


def install_model_job(catalogue_id: str, quant: str, context: int,
                      kv_quant: str) -> dict[str, Any]:
    mgr = _manager()
    fn = _first_attr(mgr, ("install_model", "install", "download_model"))
    if fn is None:
        raise LocalDiscoveryError(
            "Runtime manager does not support install_model yet.")

    entry: Any = {"id": catalogue_id}
    cat_mod = _load("catalogue")
    if cat_mod is not None:
        get_entry = _first_attr(cat_mod, ("get_entry",))
        if get_entry is not None:
            try:
                found = _call(get_entry, ((catalogue_id,), {}))
                if isinstance(found, dict) and found:
                    entry = found
            except Exception:  # noqa: BLE001 — manager errors clearly
                pass

    def run(progress, cancel):
        # One-click install includes the runtime: a model registered
        # against a port with no llama-server behind it is a dead end.
        registry = _registry_from_disk()
        if not registry.get("runtime"):
            rt_fn = _first_attr(mgr, ("install_runtime",))
            if rt_fn is not None:
                progress(0.0, "installing managed runtime")
                _with_progress(rt_fn, progress, cancel,
                               ((), {"hardware":
                                     hardware().get("hardware")}),
                               ((), {}))
        return _with_progress(
            fn, progress, cancel,
            ((entry, quant), {"context": context, "kv_quant": kv_quant}),
            ((catalogue_id, quant),
             {"context": context, "kv_quant": kv_quant}),
            ((), {"catalogue_id": catalogue_id, "quant": quant,
                  "context": context, "kv_quant": kv_quant}),
        )

    return _start_job("install_model",
                      f"Install {catalogue_id} ({quant})", run)


def benchmark_job(preset: str) -> dict[str, Any]:
    mgr = _manager()
    fn = _first_attr(mgr, ("benchmark", "run_benchmark", "bench"))
    if fn is None:
        raise LocalDiscoveryError(
            "Runtime manager does not support benchmark yet.")

    def run(progress, cancel):
        return _with_progress(fn, progress, cancel, ((preset,), {}),
                              ((), {"preset_name": preset}))

    return _start_job("benchmark", f"Benchmark {preset}", run)


def probe_model(preset: str) -> dict[str, Any]:
    """Tool-call probe suite against the managed server (probes.py via
    RuntimeManager.probe). Measured result only; never upgrades a
    catalogue claim on a partial pass."""
    mgr = _manager()
    fn = _first_attr(mgr, ("probe",))
    if fn is None:
        raise LocalDiscoveryError(
            "Runtime manager does not support probe yet.")
    try:
        result = _plain(_call(fn, ((preset,), {})))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "preset_name": preset, "passed": False,
                "error": str(exc), "log_excerpt": _log_excerpt(mgr)}
    if isinstance(result, dict):
        return {"ok": bool(result.get("passed")), **result}
    return {"ok": False, "preset_name": preset, "passed": False,
            "error": "probe returned no result"}


def catalogue_update(url: str) -> dict[str, Any]:
    """Verified remote catalogue refresh (fail-closed; see
    catalogue_update.py). The verified cache is what catalogue() then
    serves via catalogue.load_catalogue."""
    mod = _load("catalogue_update")
    if mod is None:
        raise LocalDiscoveryError(
            "Catalogue update is not available yet "
            f"(localmodels.catalogue_update: {_load.last_error}).")
    result = mod.fetch_catalogue_update(url, str(data_dir()), force=True)
    view = {k: v for k, v in result.items() if k != "catalogue"}
    view["ok"] = result.get("status") in (
        "updated", "not_modified", "cache_fresh", "kept_shipped_newer")
    return view


def get_job(job_id: str) -> dict[str, Any]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            return _job_view(job)
    # Fall back to a manager-persisted job (survives dashboard restart).
    try:
        got = _mgr_call(("get_job", "job_status", "job"),
                        ((job_id,), {}))
    except LocalDiscoveryError:
        got = None
    if isinstance(got, dict) and got:
        return {"id": job_id, **got}
    try:
        jobs = _mgr_call(("jobs",), ((), {}))
    except LocalDiscoveryError:
        jobs = None
    if isinstance(jobs, list):
        for j in jobs:
            if isinstance(j, dict) and str(j.get("id")) == job_id:
                return {"id": job_id, **j}
    raise LocalDiscoveryError(f"Unknown job: {job_id}", 404)


def cancel_job(job_id: str) -> dict[str, Any]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise LocalDiscoveryError(f"Unknown job: {job_id}", 404)
        if job["state"] in _TERMINAL:
            return _job_view(job)
        job["_cancel"].set()
        job["state"] = "cancelling"
        job["updated_at"] = time.time()
        view = _job_view(job)
    # Best effort: tell the manager too (download cancel hooks).
    try:
        mgr = _manager()
        fn = _first_attr(mgr, ("cancel_job", "cancel"))
        if fn is not None:
            _call(fn, ((job_id,), {}), ((), {}))
    except Exception:  # noqa: BLE001 — local cancel flag already set
        pass
    return view
