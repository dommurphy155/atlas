"""Model catalogue + one-click switch routes (the `atlas switch` page)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import security
from ..deps import (
    client_ip,
    rate_limit,
    require_csrf,
    require_reauth,
    require_reauth_strict,
    require_session,
)
from ..services import config_service, local_discovery_service, model_service
from ..services.local_discovery_service import LocalDiscoveryError

router = APIRouter(prefix="/api", tags=["models"])


@router.get("/models/providers")
def providers(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {
        "providers": model_service.providers(),
        "active": config_service.read_runtime_provider(),
        "resolved": config_service.resolved(),
    }


@router.get("/models/catalogue")
def catalogue(request: Request, provider: str = "openrouter",
              refresh: bool = False, free_only: bool = True) -> dict:
    require_session(request)
    rate_limit(request, 30, window=60)
    return model_service.catalogue(provider, refresh=refresh,
                                   free_only=free_only)


class LocalBody(BaseModel):
    base_url: str
    model: str = ""
    api_key: str | None = None
    password: str = ""


@router.get("/models/local")
def get_local(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"local": config_service.local_settings()}


@router.post("/models/local/test")
def test_local(body: LocalBody, request: Request) -> dict:
    """Probe a caller-supplied local endpoint — an SSRF-shaped surface.

    Step-up reauth (fresh password, or one proved inside the reauth
    window at login; a passwordless local-session has no stamp and must
    supply the password) plus the loopback/private/configured-only URL
    guard in model_service. Link-local/metadata targets are blocked.
    """
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    if not require_reauth(request, body.password, allow_window=True):
        raise HTTPException(
            403, "Reauthentication failed — enter your dashboard "
                 "password and retry")
    configured = []
    try:
        settings = config_service.local_settings()
        configured = [settings.get("base_url") or ""]
        for slot in ("custom", "managed"):
            if isinstance(settings.get(slot), dict):
                configured.append(settings[slot].get("base_url") or "")
    except Exception:  # noqa: BLE001 — no config: localhost/private only
        configured = []
    try:
        url = model_service.validate_local_base_url(body.base_url, configured)
    except ValueError as exc:
        security.audit("local_model_test_blocked", "", client_ip(request),
                       str(exc))
        raise HTTPException(400, str(exc)) from None
    from urllib.parse import urlparse
    parsed = urlparse(url)
    security.audit("local_model_test", "", client_ip(request),
                   f"{parsed.scheme}://{parsed.hostname}:{parsed.port or ''}")
    return model_service.test_local(url, body.api_key, configured)


@router.post("/models/local")
def save_local(body: LocalBody, request: Request) -> dict:
    """Save local URL/model/key and switch Atlas to it (restart)."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 5, window=60)
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    if not body.base_url.strip() or not body.model.strip():
        raise HTTPException(400, "Local URL and model are required")
    saved = config_service.save_local_settings(
        body.base_url.strip(), body.model.strip(), body.api_key)
    res = model_service.switch("local", saved["model"])
    security.audit("local_model_saved", "", client_ip(request),
                   f"{saved['base_url']} model={saved['model']}")
    return {"ok": bool(res.get("ok")), "local": saved, "switch": res}


class SwitchBody(BaseModel):
    provider: str
    model: str
    password: str


@router.post("/models/switch")
def switch(body: SwitchBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 5, window=60)  # max 5 model switches/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    if not body.model.strip():
        raise HTTPException(400, "Pick a model first")
    res = model_service.switch(body.provider, body.model.strip())
    if not res.get("ok"):
        security.audit("model_switch_failed", "", client_ip(request),
                       f"{body.provider} -> {body.model.strip()}")
        raise HTTPException(502, res.get("restart") or res.get("error") or "restart failed")
    security.audit("model_switched", "", client_ip(request),
                   f"{body.provider} -> {body.model.strip()}")
    return res


# ---------------------------------------------------------------------------
# Local model discovery (plan §6): hardware, catalogue+estimates, managed
# runtime install/load/select/delete. All session-auth; mutations CSRF +
# rate-limit + audit; install/delete/select reauth-strict, matching
# POST /models/local above. Long work runs as jobs (poll GET jobs/{id});
# llama-server itself is its own service, never a dashboard child (§4.5).
# ---------------------------------------------------------------------------
_KV_QUANTS = {"f16", "q8_0", "q4_0"}


def _mutation(request: Request, limit: int = 20) -> None:
    require_session(request)
    require_csrf(request)
    rate_limit(request, limit, window=60)


def _reauth(request: Request, password: str) -> None:
    if not require_reauth_strict(request, password):
        raise HTTPException(403, "Reauthentication failed")


def _run(request: Request, event: str, detail: str, fn) -> dict:
    try:
        res = fn()
    except LocalDiscoveryError as exc:
        security.audit(f"{event}_failed", "", client_ip(request),
                       f"{detail} ({exc})")
        raise HTTPException(exc.status, str(exc)) from exc
    security.audit(event, "", client_ip(request), detail)
    return res


@router.get("/models/local/hardware")
def local_hardware(request: Request, refresh: bool = False) -> dict:
    require_session(request)
    rate_limit(request, 30, window=60)
    return local_discovery_service.hardware(refresh=refresh)


@router.get("/models/local/catalogue")
def local_catalogue(request: Request, show_all: bool = False,
                    context: int = 32768, kv_quant: str = "q8_0") -> dict:
    require_session(request)
    rate_limit(request, 30, window=60)
    if not 1024 <= context <= 1_048_576:
        raise HTTPException(400, "context must be between 1024 and 1048576")
    if kv_quant not in _KV_QUANTS:
        raise HTTPException(400, f"kv_quant must be one of {sorted(_KV_QUANTS)}")
    return local_discovery_service.catalogue(
        show_all=show_all, context=context, kv_quant=kv_quant)


@router.get("/models/local/installed")
def local_installed(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return local_discovery_service.installed()


class PasswordBody(BaseModel):
    password: str = ""


@router.post("/models/local/runtime/install")
def local_runtime_install(body: PasswordBody, request: Request) -> dict:
    _mutation(request, limit=5)
    _reauth(request, body.password)
    return _run(request, "local_runtime_install_started", "llama.cpp",
                local_discovery_service.install_runtime_job)


class InstallBody(BaseModel):
    catalogue_id: str
    quant: str
    context: int = 32768
    kv_quant: str = "q8_0"
    password: str = ""


@router.post("/models/local/install")
def local_install(body: InstallBody, request: Request) -> dict:
    _mutation(request, limit=5)
    _reauth(request, body.password)
    if not body.catalogue_id.strip() or not body.quant.strip():
        raise HTTPException(400, "catalogue_id and quant are required")
    if not 1024 <= body.context <= 1_048_576:
        raise HTTPException(400, "context must be between 1024 and 1048576")
    if body.kv_quant not in _KV_QUANTS:
        raise HTTPException(400, f"kv_quant must be one of {sorted(_KV_QUANTS)}")
    detail = (f"{body.catalogue_id.strip()} {body.quant.strip()} "
              f"ctx={body.context} kv={body.kv_quant}")
    return _run(request, "local_model_install_started", detail,
                lambda: local_discovery_service.install_model_job(
                    body.catalogue_id.strip(), body.quant.strip(),
                    body.context, body.kv_quant))


@router.get("/models/local/jobs/{job_id}")
def local_job(job_id: str, request: Request) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)  # progress polling
    try:
        return {"job": local_discovery_service.get_job(job_id)}
    except LocalDiscoveryError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/models/local/jobs/{job_id}/cancel")
def local_job_cancel(job_id: str, request: Request) -> dict:
    _mutation(request)
    return _run(request, "local_job_cancelled", job_id,
                lambda: {"job": local_discovery_service.cancel_job(job_id)})


class PresetBody(BaseModel):
    preset_name: str
    password: str = ""


def _preset(body: PresetBody) -> str:
    preset = body.preset_name.strip()
    if not preset or preset == "default":
        raise HTTPException(400, "preset_name is required")
    return preset


@router.post("/models/local/load")
def local_load(body: PresetBody, request: Request) -> dict:
    _mutation(request)
    preset = _preset(body)
    return _run(request, "local_model_loaded", preset,
                lambda: local_discovery_service.load_model(preset, True))


@router.post("/models/local/unload")
def local_unload(body: PresetBody, request: Request) -> dict:
    _mutation(request)
    preset = _preset(body)
    return _run(request, "local_model_unloaded", preset,
                lambda: local_discovery_service.load_model(preset, False))


@router.post("/models/local/select")
def local_select(body: PresetBody, request: Request) -> dict:
    _mutation(request, limit=5)
    _reauth(request, body.password)
    preset = _preset(body)
    return _run(request, "local_model_selected", preset,
                lambda: local_discovery_service.select_model(preset))


@router.delete("/models/local/installed/{preset_name}")
def local_delete(preset_name: str, body: PasswordBody,
                 request: Request) -> dict:
    _mutation(request, limit=5)
    _reauth(request, body.password)
    preset = preset_name.strip()
    if not preset or preset == "default":
        raise HTTPException(400, "preset_name is required")
    return _run(request, "local_model_deleted", preset,
                lambda: local_discovery_service.delete_model(preset))


@router.post("/models/local/runtime/{action}")
def local_runtime_action(action: str, request: Request) -> dict:
    _mutation(request, limit=10)
    if action not in ("start", "stop", "restart"):
        raise HTTPException(404, f"Unknown runtime action: {action}")
    return _run(request, f"local_runtime_{action}", "llama.cpp",
                lambda: local_discovery_service.runtime_action(action))


@router.post("/models/local/benchmark")
def local_benchmark(body: PresetBody, request: Request) -> dict:
    _mutation(request, limit=5)
    preset = _preset(body)
    return _run(request, "local_benchmark_started", preset,
                lambda: local_discovery_service.benchmark_job(preset))


@router.post("/models/local/probe")
def local_probe(body: PresetBody, request: Request) -> dict:
    _mutation(request, limit=5)
    preset = _preset(body)
    return _run(request, "local_model_probed", preset,
                lambda: local_discovery_service.probe_model(preset))


class CatalogueUpdateBody(BaseModel):
    url: str
    password: str = ""


@router.post("/models/local/catalogue-update")
def local_catalogue_update(body: CatalogueUpdateBody,
                           request: Request) -> dict:
    # Supply-chain surface: reauth-strict like install/delete.
    _mutation(request, limit=5)
    _reauth(request, body.password)
    if not body.url.strip():
        raise HTTPException(400, "url is required")
    return _run(request, "local_catalogue_update", body.url.strip(),
                lambda: local_discovery_service.catalogue_update(
                    body.url.strip()))
