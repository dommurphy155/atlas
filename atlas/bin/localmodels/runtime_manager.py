"""Runtime manager: llama-server as its own service via runtime_pkg (§4.5).

Dashboard/CLI are control planes only — the inference process is owned by
systemd-user/tmux/nohup/launchd/scheduled-task through a ServiceSpec named
atlas-local-llama, loopback-bound, key via --api-key-file (0600, never
--api-key in argv), models via a generated --models-preset INI.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

try:  # package import (atlas.bin.localmodels / localmodels)
    from . import installer as _installer
except ImportError:  # loaded by file path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import installer as _installer  # type: ignore

try:
    from ..runtime_pkg import ServiceSpec, build_runtime, check_health, detect_env, get_runtime, install_runtime as _install_service
except ImportError:
    _bin = Path(__file__).resolve().parent.parent
    if str(_bin) not in sys.path:
        sys.path.insert(0, str(_bin))
    from runtime_pkg import (  # type: ignore
        ServiceSpec, build_runtime, check_health, detect_env, get_runtime,
        install_runtime as _install_service,
    )

SERVICE_NAME = "atlas-local-llama"
# Agent-ready guidance, NOT a floor: the user may configure 8192 and it
# installs exactly as chosen (deployment.validate_config warns honestly).
MIN_AGENT_CONTEXT = 32768
AGENT_READY_CONTEXT = MIN_AGENT_CONTEXT
MIN_CONTEXT = 512
MAX_CONTEXT = 1048576
KV_QUANTS = ("f16", "q8_0", "q5_0", "q5_1", "q4_0", "q4_1")
FLASH_ATTENTION = ("auto", "on", "off")


def filter_router_models(models) -> list:
    """Drop the phantom router `default` entry (llama.cpp #22364) and any
    entry with no model path. Accepts list of dicts or /models payload."""
    if isinstance(models, dict):
        models = models.get("data") or models.get("models") or []
    out = []
    for m in models or []:
        if not isinstance(m, dict):
            continue
        if m.get("id") == "default":
            continue
        # Preset-backed entries carry a path/status; a bare entry with
        # neither is the phantom shape even if renamed upstream.
        if "path" in m and not m.get("path"):
            continue
        out.append(m)
    return out


class RuntimeManager:
    def __init__(self, data_dir, repo_root=None, venv_py=None):
        # data_dir is the Atlas data dir; local state under local_data/.
        self.data_dir = Path(data_dir)
        self.local_dir = self.data_dir / "local_data"
        if repo_root:
            self.repo_root = Path(repo_root)
        else:
            # Derive from this file (atlas/bin/localmodels/ -> repo root),
            # NOT data_dir.parent: with ATLAS_DATA_DIR outside the repo the
            # parent guess breaks proxy.providers registration and the
            # runtime_pkg service paths (audit seam bug).
            derived = Path(__file__).resolve().parents[3]
            self.repo_root = derived if (derived / "proxy" / "providers.py").is_file() \
                else self.data_dir.parent
        self.venv_py = Path(venv_py) if venv_py else Path(sys.executable)
        self._cancel: dict[str, threading.Event] = {}
        self._runtime = None

    # -- paths -------------------------------------------------------------
    @property
    def preset_file(self) -> Path:
        return self.local_dir / "models-preset.ini"

    @property
    def api_key_file(self) -> Path:
        return self.local_dir / "api_keys.txt"

    @property
    def pid_file(self) -> Path:
        return self.local_dir / "run.pid"

    @property
    def log_file(self) -> Path:
        return self.local_dir / "logs" / "llama-server.log"

    # -- registry ----------------------------------------------------------
    def installed(self) -> dict:
        return _installer.load_registry(self.data_dir)

    def jobs(self) -> list:
        return list(self.installed().get("jobs") or [])

    def cancel_job(self, job_id: str) -> dict:
        ev = self._cancel.get(job_id)
        if ev is not None:
            ev.set()
        reg = self.installed()
        for j in reg["jobs"]:
            if j.get("id") == job_id and j.get("state") not in (
                    "ready", "error", "cancelled"):
                j["state"] = "cancelled"
                _installer.save_registry(self.data_dir, reg)
                return dict(j)
        return {"id": job_id, "state": "unknown"}

    # -- port / key ----------------------------------------------------------
    def _port(self) -> int:
        reg = self.installed()
        port = (reg.get("runtime") or {}).get("port") or reg.get("port")
        if port:
            return int(port)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        # Persist even before the runtime is installed: otherwise every
        # base_url() call invents a new ephemeral port and a managed slot
        # registered pre-runtime-install points at a dead port forever.
        reg["port"] = port
        if reg.get("runtime"):
            reg["runtime"]["port"] = port
        _installer.save_registry(self.data_dir, reg)
        return port

    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port()}/v1"

    def _ensure_api_key(self) -> Path:
        self.local_dir.mkdir(parents=True, exist_ok=True)
        if not self.api_key_file.exists() or not self.api_key_file.read_text().strip():
            fd = os.open(self.api_key_file,
                         os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(secrets.token_urlsafe(32) + "\n")
        try:
            self.api_key_file.chmod(0o600)
        except OSError:
            pass
        return self.api_key_file

    def api_key(self) -> str | None:
        try:
            return self.api_key_file.read_text().strip().splitlines()[0]
        except (OSError, IndexError):
            return None

    # -- preset INI ----------------------------------------------------------
    def _write_preset(self) -> Path:
        reg = self.installed()
        lines: list[str] = []
        for m in reg.get("models") or []:
            preset = _installer.safe_id(m["preset_name"], "preset_name")
            files = m.get("files") or []
            if not files:
                continue
            models_root = (self.local_dir / "models").resolve()
            if m.get("external_path"):
                # User's own GGUF registered in place (source=path):
                # absolute path recorded at registration, never copied
                # or deleted by Atlas.
                model_path = Path(m["external_path"]).resolve()
            else:
                model_path = (self.local_dir / files[0]).resolve()
                if models_root not in model_path.parents:
                    raise _installer.InstallError(
                        f"model path escapes models dir: {files[0]}")
            if any(c in str(model_path) for c in "\r\n"):
                raise _installer.InstallError(
                    "model path contains a newline; refusing to write "
                    "preset INI")
            # Context exactly as configured (8192 stays 8192); only
            # sanity-clamped. Agent-ready >=32768 is guidance surfaced
            # at configure time, never silently imposed here.
            ctx = max(MIN_CONTEXT,
                      min(int(m.get("context") or MIN_AGENT_CONTEXT),
                          MAX_CONTEXT))
            # Registry values are interpolated into an INI the server
            # parses: allowlist/clamp every advanced value so a tampered
            # registry cannot inject extra preset keys (e.g. a second
            # model= line) via newline smuggling.
            adv = m.get("advanced") or {}
            kv = str(adv.get("kv_quant") or m.get("kv_quant")
                      or "q8_0").lower()
            if kv not in KV_QUANTS:
                raise _installer.InstallError(f"bad kv_quant in registry: {kv!r}")
            lines += [f"[{preset}]",
                      f"model = {model_path}",
                      f"ctx-size = {ctx}"]
            ngl = adv.get("gpu_layers", m.get("n_gpu_layers", 999))
            if ngl != "auto":  # auto = omit; llama.cpp decides offload
                lines.append(f"n-gpu-layers = "
                             f"{max(0, min(999, int(ngl)))}")
            lines += [f"cache-type-k = {kv}",
                      f"cache-type-v = {kv}"]
            threads = adv.get("cpu_threads")
            if threads:
                lines.append(f"threads = {max(1, min(256, int(threads)))}")
            batch = adv.get("batch_size")
            if batch:
                lines.append(f"batch-size = {max(32, min(8192, int(batch)))}")
            flash = str(adv.get("flash_attention") or "auto").lower()
            if flash not in FLASH_ATTENTION:
                raise _installer.InstallError(
                    f"bad flash_attention in registry: {flash!r}")
            if flash != "auto":
                lines.append(f"flash-attn = {flash}")
            lines.append("parallel = 1")
            mmproj = m.get("mmproj_file")
            if mmproj:
                mm_path = (self.local_dir / mmproj).resolve()
                if models_root not in mm_path.parents:
                    raise _installer.InstallError(
                        f"mmproj path escapes models dir: {mmproj}")
                if any(c in str(mm_path) for c in "\r\n"):
                    raise _installer.InstallError(
                        "mmproj path contains a newline; refusing to "
                        "write preset INI")
                lines.append(f"mmproj = {mm_path}")
            lines.append("")
        self.local_dir.mkdir(parents=True, exist_ok=True)
        self.preset_file.write_text("\n".join(lines), encoding="utf-8")
        return self.preset_file

    # -- service -------------------------------------------------------------
    def service_spec(self) -> ServiceSpec:
        reg = self.installed()
        runtime = reg.get("runtime") or {}
        binary = runtime.get("binary")
        if not binary:
            raise _installer.InstallError(
                "llama.cpp runtime not installed — install_runtime() first")
        self._write_preset()
        self._ensure_api_key()
        port = self._port()
        argv = (str(binary), "--host", "127.0.0.1", "--port", str(port),
                "--models-preset", str(self.preset_file),
                "--models-max", "1",
                "--api-key-file", str(self.api_key_file))
        assert "--api-key" not in argv  # key material never in argv/ps
        return ServiceSpec(
            name=SERVICE_NAME, argv=argv, cwd=Path(runtime["path"]),
            pid_file=self.pid_file, log_file=self.log_file,
            health_url=f"http://127.0.0.1:{port}/health",
            description="Atlas Local Llama",
            identity_markers=("llama-server",),
            choice_file=self.local_dir / "runtime_choice.json",
            manual_hint=f"Run llama-server manually: {' '.join(argv)}")

    def _service(self):
        spec = self.service_spec()
        return get_runtime(self.repo_root, self.venv_py,
                           f"{SERVICE_NAME}.service", spec=spec)

    def start(self) -> dict:
        spec = self.service_spec()
        mode, ok, msg = _install_service(
            self.repo_root, self.venv_py, f"{SERVICE_NAME}.service", spec=spec)
        return {"ok": ok, "mode": mode, "message": msg,
                "base_url": self.base_url(), "port": self._port()}

    def stop(self) -> dict:
        ok, msg = self._service().stop()
        return {"ok": ok, "message": msg}

    def restart(self) -> dict:
        self.stop()
        return self.start()

    def health(self, timeout_s: float = 2.0) -> dict:
        try:
            spec = self.service_spec()
        except Exception as exc:
            return {"healthy": False, "message": str(exc)}
        ok, msg = check_health(timeout_s=timeout_s, url=spec.health_url)
        return {"healthy": ok, "message": msg, "url": spec.health_url}

    def logs(self, lines: int = 40) -> str:
        try:
            return "\n".join(
                self.log_file.read_text(encoding="utf-8",
                                        errors="replace").splitlines()[-lines:])
        except OSError:
            return ""

    def status(self) -> dict:
        reg = self.installed()
        runtime = reg.get("runtime")
        out = {"runtime": runtime, "models": reg.get("models") or [],
               "active_preset": reg.get("active_preset"),
               "jobs": reg.get("jobs") or [], "running": False,
               "healthy": False, "base_url": None, "port": None}
        if not runtime:
            out["message"] = "runtime not installed"
            return out
        out["port"] = self._port()
        out["base_url"] = self.base_url()
        try:
            running, msg = self._service().status()
            out["running"], out["message"] = running, msg
        except Exception as exc:
            out["message"] = str(exc)
        out["healthy"] = self.health(timeout_s=0.6)["healthy"]
        if out["healthy"]:
            out["router_models"] = filter_router_models(
                self._router_get("/models"))
        return out

    # -- router API ------------------------------------------------------------
    def _router(self, method: str, path: str, body: dict | None = None):
        url = f"http://127.0.0.1:{self._port()}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {self.api_key()}"}
               if self.api_key() else {})})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=120) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}

    def _router_get(self, path: str):
        try:
            return self._router("GET", path)
        except Exception:
            return {}

    def _preset_or_raise(self, preset: str) -> dict:
        preset = _installer.safe_id(preset, "preset_name")
        for m in self.installed().get("models") or []:
            if m.get("preset_name") == preset:
                return m
        raise _installer.InstallError(f"model not installed: {preset}")

    def load(self, preset: str) -> dict:
        self._preset_or_raise(preset)
        return self._router("POST", "/models/load", {"model": preset})

    def unload(self, preset: str) -> dict:
        self._preset_or_raise(preset)
        return self._router("POST", "/models/unload", {"model": preset})

    # -- install ---------------------------------------------------------------
    def install_runtime(self, hardware: dict | None = None,
                        progress_cb=None, cancel_event=None,
                        backend: str | None = None) -> dict:
        # cancel_event is the caller's (dashboard job) event — previously
        # a private event was created and never settable, so dashboard
        # cancel could only abort via a progress-callback exception,
        # which the installer's backend-fallback loop then retried.
        record = _installer.install_runtime(
            self.data_dir, hardware=hardware, progress_cb=progress_cb,
            cancel_event=cancel_event or threading.Event(),
            backend=backend)
        self._port()  # persist chosen port now
        return record

    def _preset_name(self, model: dict, quant: str) -> str:
        suggested = model.get("suggested_preset")
        option = next((o for o in model.get("quants") or []
                       if o["name"] == quant), {})
        desc = option.get("descriptor") or {}
        base = desc.get("suggested_preset") or suggested or \
            f"{model.get('id') or 'model'}-{quant.lower()}"
        preset = _installer.safe_id(
            re.sub(r"[^a-z0-9._-]+", "-", str(base).lower()).strip("-")
            or f"model-{quant.lower()}", "preset_name")
        # Same preset name from a different model must not clobber it:
        # suffix deterministically from repo/id.
        origin = model.get("download_url") or model.get("local_path") \
            or model.get("repo_id") or model.get("catalogue_id")
        for m in self.installed().get("models") or []:
            if m.get("preset_name") != preset:
                continue
            existing_origin = m.get("origin") or m.get("external_path") \
                or m.get("repo_id") or m.get("catalogue_id")
            if existing_origin and origin and existing_origin != origin:
                import hashlib
                digest = hashlib.sha256(str(origin).encode()).hexdigest()[:6]
                return _installer.safe_id(f"{preset}-{digest}",
                                          "preset_name")
        return preset

    def install_configured(self, model: dict, config: dict,
                           progress_cb=None, cancel_event=None,
                           opener=None, hf_token: str | None = None) -> dict:
        """Download + register a configured model (deployment.deploy).

        ``model`` is deployment.normalize_descriptor() output; ``config``
        is deployment.build_config() output.  Catalogue files go through
        the verified pinned path; HF/URL descriptor files verify
        checksum/size when known.  source=path registers in place.
        """
        try:
            from . import deployment as _deploy
        except ImportError:
            import deployment as _deploy  # type: ignore
        result = _deploy.validate_config(model, config)
        if not result["ok"]:
            raise _installer.InstallError("; ".join(result["errors"]))
        cfg, adv = result["config"], result["config"]["advanced"]
        quant = cfg["quant"]
        if model.get("source") == "path":
            return self._register_local_path(model, cfg)
        option = _deploy.quant_option(model, quant)
        preset = self._preset_name(model, quant)
        # Catalogue models share their catalogue dir (all quants);
        # other sources get a per-preset dir so same-named files from
        # different origins cannot overwrite each other.
        model_dir_id = _installer.safe_id(
            str(model.get("catalogue_id") or preset), "model_id")
        job = _installer.Job(self.data_dir, "install_model")
        ev = cancel_event or threading.Event()
        self._cancel[job.id] = ev
        try:
            job.update("downloading", 0.0, preset_name=preset)

            def _progress(event):
                job.update(progress=event.get("fraction", 0))
                if progress_cb:
                    progress_cb(event)

            entry = model.get("catalogue_entry")
            if entry is not None:
                files = _installer.download_model(
                    entry, quant, self.data_dir, progress_cb=_progress,
                    cancel_event=ev, hf_token=hf_token,
                    include_mmproj=cfg["include_mmproj"])
            else:
                wanted = [f for f in option["files"]
                          if cfg["include_mmproj"] or not f["mmproj"]]
                files = _installer.download_descriptor_files(
                    wanted,
                    self.local_dir / "models" / model_dir_id,
                    require_verified=model.get("source") == "catalogue",
                    progress_cb=_progress, cancel_event=ev,
                    hf_token=hf_token, opener=opener)
            job.update("verifying", 0.97)
            if progress_cb:
                # Checksums were verified per file during download;
                # this stage is the final registry/preset gate.
                progress_cb({"state": "verifying", "stage": "verify"})
            rel = [str(p.relative_to(self.local_dir)) for p in files]
            mmproj_rel = rel[-1] if len(rel) > 1 and \
                "mmproj" in Path(rel[-1]).name.lower() else None
            if mmproj_rel:
                rel = rel[:-1]
            record = {
                "catalogue_id": model.get("catalogue_id"),
                "model_id": model.get("id"),
                "display_name": model.get("display_name"),
                "source_kind": model.get("source"),
                "repo_id": model.get("repo_id"),
                "revision": model.get("revision"),
                "context_max": model.get("context_max"),
                "quant": quant, "files": rel, "mmproj_file": mmproj_rel,
                "external_path": None,
                "size_bytes": sum(p.stat().st_size for p in files),
                "preset_name": preset, "context": cfg["context"],
                "kv_quant": adv["kv_quant"],
                "n_gpu_layers": adv["gpu_layers"],
                "advanced": adv, "installed_at": int(time.time()),
                "origin": model.get("download_url")
                or model.get("repo_id") or model.get("catalogue_id"),
                "descriptor": (option.get("descriptor")
                               or model.get("descriptor")),
                "source": {"repo": model.get("repo_id"),
                           "revision": model.get("revision")},
                "measured": {"decode_tok_s": None, "conditions": None},
            }
            reg = self.installed()
            reg["models"] = [m for m in reg["models"]
                             if m.get("preset_name") != preset] + [record]
            _installer.save_registry(self.data_dir, reg)
            job.update("installing", 0.99)
            if progress_cb:
                progress_cb({"state": "registering", "stage": "install",
                             "detail": preset})
            self._write_preset()
            job.update("ready", 1.0)
            if progress_cb:
                progress_cb({"state": "stage_done", "stage": "install",
                             "detail": preset})
            return record
        except _installer.Cancelled:
            job.update("cancelled")
            raise
        except Exception as exc:
            job.update("error", error=str(exc))
            raise
        finally:
            self._cancel.pop(job.id, None)

    def _register_local_path(self, model: dict, cfg: dict) -> dict:
        """source=path: register the user's GGUF in place, no copy."""
        path = Path(model.get("local_path") or "").expanduser()
        if not path.is_file():
            raise _installer.InstallError(
                f"local model file not found: {path}")
        # Split GGUF: llama.cpp must be pointed at shard 00001.
        import re as _re
        shard = _re.search(r"-(\d{5})-of-(\d{5})\.gguf$", path.name,
                           _re.IGNORECASE)
        if shard and int(shard.group(1)) != 1:
            first = path.with_name(path.name.replace(
                f"-{shard.group(1)}-of-{shard.group(2)}",
                f"-00001-of-{shard.group(2)}"))
            if not first.is_file():
                raise _installer.InstallError(
                    f"split GGUF shard 1 not found beside {path.name}: "
                    f"{first.name}")
            path = first
        with open(path, "rb") as fh:
            if fh.read(4) != b"GGUF":
                raise _installer.InstallError(
                    f"not a GGUF file (bad magic): {path}")
        preset = self._preset_name(model, cfg["quant"])
        record = {
            "catalogue_id": None, "model_id": model.get("id"),
            "display_name": model.get("display_name"),
            "source_kind": "path", "repo_id": None, "revision": None,
            "context_max": model.get("context_max"),
            "quant": cfg["quant"], "files": [str(path)],
            "mmproj_file": None, "external_path": str(path.resolve()),
            "size_bytes": path.stat().st_size, "preset_name": preset,
            "context": cfg["context"],
            "kv_quant": cfg["advanced"]["kv_quant"],
            "n_gpu_layers": cfg["advanced"]["gpu_layers"],
            "advanced": cfg["advanced"],
            "installed_at": int(time.time()),
            "descriptor": model.get("descriptor"),
            "source": {"repo": None, "revision": None},
            "measured": {"decode_tok_s": None, "conditions": None},
        }
        reg = self.installed()
        reg["models"] = [m for m in reg["models"]
                         if m.get("preset_name") != preset] + [record]
        _installer.save_registry(self.data_dir, reg)
        self._write_preset()
        return record

    def install_model(self, entry: dict, quant: str,
                      context: int = MIN_AGENT_CONTEXT,
                      kv_quant: str = "q8_0", progress_cb=None,
                      hf_token: str | None = None,
                      n_gpu_layers: int = 999, cancel_event=None,
                      include_mmproj: bool = False) -> dict:
        """Catalogue install (compat wrapper over install_configured).

        Context is honoured as given (8192 stays 8192), clamped only to
        [512, native/1M] for legacy callers that pass blind defaults.
        """
        try:
            from . import deployment as _deploy
        except ImportError:
            import deployment as _deploy  # type: ignore
        model = _deploy.normalize_descriptor(entry)
        ctx_max = model.get("context_max") or MAX_CONTEXT
        context = min(max(int(context), MIN_CONTEXT), MAX_CONTEXT, ctx_max)
        config = {"quant": quant, "context": context,
                  "advanced": {"kv_quant": kv_quant,
                               "gpu_layers": n_gpu_layers},
                  "include_mmproj": include_mmproj}
        return self.install_configured(
            model, config, progress_cb=progress_cb,
            cancel_event=cancel_event, hf_token=hf_token)

    # -- select / register -------------------------------------------------------
    def register_managed(self, preset: str, activate: bool = True) -> dict:
        """Write the managed slot (two-source config); custom untouched.

        ``activate=False`` registers without switching the active
        source — install != select.  The registry also records
        ``active_preset`` so list/status can mark the live model."""
        self._preset_or_raise(preset)
        self._ensure_api_key()
        payload = {"base_url": self.base_url(), "model": preset,
                   "api_key_ref": "api_keys.txt",
                   "runtime_version": (self.installed().get("runtime")
                                       or {}).get("version")}
        try:
            sys.path.insert(0, str(self.repo_root))
            from proxy import providers  # type: ignore
            save = getattr(providers, "save_managed_local_config", None)
            activate_fn = getattr(providers, "set_active_local_source", None)
            if save is None:
                return {"registered": False, "payload": payload,
                        "note": "proxy.providers.save_managed_local_config "
                                "not available yet (Builder D); managed "
                                "payload returned for caller to persist"}
            try:
                save(self.data_dir, payload)
            except TypeError:
                save(payload)
            if activate and activate_fn is not None:
                try:
                    activate_fn(self.data_dir, "managed")
                except TypeError:
                    activate_fn("managed")
            if activate:
                reg = self.installed()
                reg["active_preset"] = preset
                _installer.save_registry(self.data_dir, reg)
            return {"registered": True, "activated": bool(activate),
                    "payload": payload}
        except Exception as exc:
            return {"registered": False, "payload": payload,
                    "note": f"registration unavailable: {exc}"}

    def select(self, preset: str, load: bool = True) -> dict:
        self._preset_or_raise(preset)
        result = {"preset_name": preset, "base_url": self.base_url()}
        if load and not self.health(timeout_s=0.6)["healthy"]:
            # One-click select must not point the proxy at a dead port:
            # bring the managed service up first (its own service, §4.5).
            try:
                result["start"] = self.start()
            except Exception as exc:
                result["start_error"] = str(exc)
        if load:
            try:
                result["load"] = self.load(preset)
            except Exception as exc:
                result["load_error"] = str(exc)
        result.update(self.register_managed(preset))
        return result


    # -- multi-model management ------------------------------------------------
    def list_models(self) -> list[dict]:
        """Installed models with on-disk sizes + active marker."""
        reg = self.installed()
        active = reg.get("active_preset")
        out = []
        for m in reg.get("models") or []:
            on_disk = 0
            if m.get("external_path"):
                ep = Path(m["external_path"])
                on_disk = ep.stat().st_size if ep.exists() else 0
            else:
                for rel in list(m.get("files") or []) + \
                        ([m["mmproj_file"]] if m.get("mmproj_file") else []):
                    p = self.local_dir / rel
                    if p.exists():
                        on_disk += p.stat().st_size
            out.append({**m, "size_on_disk_bytes": on_disk,
                        "active": m.get("preset_name") == active})
        return out

    def switch_model(self, preset: str, load: bool = True) -> dict:
        """Make an installed model the active managed model."""
        return self.select(preset, load=load)

    def reconfigure(self, preset: str, context: int | None = None,
                    advanced: dict | None = None,
                    quant: str | None = None) -> dict:
        """Change context/advanced in place; preset regenerated.

        Quant change means different weights: refused here with the
        install command that does it (the old quant stays until the
        new one is installed, then remove it to reclaim space).
        Takes effect on next load; reloads if currently loaded.
        """
        record = self._preset_or_raise(preset)
        if quant and quant.upper() != str(record.get("quant")).upper():
            ident = record.get("catalogue_id") or record.get("repo_id") \
                or preset
            raise _installer.InstallError(
                f"quant change {record.get('quant')} -> {quant} needs new "
                f"weights: run `atlas models install {ident} --quant "
                f"{quant}`, then `atlas models remove {preset}` to "
                "reclaim the old quant")
        try:
            from . import deployment as _deploy
        except ImportError:
            import deployment as _deploy  # type: ignore
        adv = {**(record.get("advanced") or {}), **(advanced or {})}
        if "kv_quant" in adv:
            record["kv_quant"] = adv["kv_quant"]
        model = {"source": record.get("source_kind") or "catalogue",
                 "id": record.get("model_id"),
                 "catalogue_id": record.get("catalogue_id"),
                 "display_name": record.get("display_name"),
                 "context_max": record.get("context_max"),
                 "quants": [{"name": record.get("quant"),
                             "files": [], "size_bytes":
                             record.get("size_bytes")}],
                 "warnings": []}
        result = _deploy.validate_config(
            model, {"quant": record.get("quant"),
                    "context": context or record.get("context"),
                    "advanced": adv})
        if not result["ok"]:
            raise _installer.InstallError("; ".join(result["errors"]))
        cfg = result["config"]
        reg = self.installed()
        for m in reg["models"]:
            if m.get("preset_name") == preset:
                m["context"] = cfg["context"]
                m["advanced"] = cfg["advanced"]
                m["kv_quant"] = cfg["advanced"]["kv_quant"]
                m["n_gpu_layers"] = cfg["advanced"]["gpu_layers"]
                record = m
        _installer.save_registry(self.data_dir, reg)
        self._write_preset()
        warnings = list(result["warnings"])
        backend = cfg["advanced"].get("backend")
        runtime = self.installed().get("runtime") or {}
        if backend and backend != "auto" and runtime.get("backend") \
                and not str(runtime["backend"]).startswith(backend):
            warnings.append(
                f"backend {backend} differs from installed runtime "
                f"({runtime['backend']}): reinstall the runtime with "
                f"`atlas local runtime install` after removing it, or "
                "re-run install with --backend to switch")
        out = {**record, "warnings": warnings,
               "note": "takes effect on next load"}
        # Reload in place if it is the loaded model, so config is live.
        try:
            if self.health(timeout_s=0.6)["healthy"]:
                loaded = [m.get("id") for m in filter_router_models(
                    self._router_get("/models"))
                    if (m.get("status") or {}).get("value") == "loaded"]
                if preset in loaded:
                    self.unload(preset)
                    out["load"] = self.load(preset)
                    out["note"] = "reloaded with new configuration"
        except Exception as exc:  # noqa: BLE001
            out["reload_error"] = str(exc)
        return out

    def connect_external(self, base_url: str, model: str,
                         api_key: str = "", activate: bool = True) -> dict:
        """Connect an external OpenAI-compatible server (custom slot).

        Managed models/runtime are untouched; ``atlas switch`` remains
        the central picker across sources.
        """
        sys.path.insert(0, str(self.repo_root))
        from proxy import providers  # type: ignore
        cfg = providers.save_custom_local_config(
            str(self.data_dir), base_url, model, api_key,
            activate=activate)
        return {"connected": True, "source": "custom",
                "base_url": cfg["custom"]["base_url"],
                "model": cfg["custom"]["model"],
                "active_source": cfg["active_source"],
                "env_overrides": cfg["env_overrides"]}

    # -- uninstall ---------------------------------------------------------------
    def remove(self, preset: str) -> dict:
        record = self._preset_or_raise(preset)
        try:
            self.unload(preset)
        except Exception:
            pass
        reclaimed = 0
        external = bool(record.get("external_path"))
        if not external:
            all_files = list(record.get("files") or []) + \
                ([record["mmproj_file"]] if record.get("mmproj_file")
                 else [])
            # Files shared with another installed preset (e.g. the
            # catalogue mmproj across quants) must survive this remove.
            shared = set()
            for m in self.installed().get("models") or []:
                if m.get("preset_name") == preset:
                    continue
                shared.update(m.get("files") or [])
                if m.get("mmproj_file"):
                    shared.add(m["mmproj_file"])
            all_files = [r for r in all_files if r not in shared]
            for rel in all_files:
                p = (self.local_dir / rel).resolve()
                # Models dir only: a tampered registry must not turn
                # remove() into a delete of api_keys.txt / config /
                # the runtime.
                if (self.local_dir / "models").resolve() not in p.parents:
                    raise _installer.InstallError(
                        f"refusing delete outside models dir: {rel}")
                for victim in (p, p.with_name(p.name + ".part")):
                    if victim.exists():
                        reclaimed += victim.stat().st_size
                        victim.unlink()
        reg = self.installed()
        reg["models"] = [m for m in reg["models"]
                         if m.get("preset_name") != preset]
        was_active = reg.get("active_preset") == preset
        if was_active:
            reg["active_preset"] = None
        _installer.save_registry(self.data_dir, reg)
        self._write_preset()
        cleared = False
        if was_active:
            # Don't leave the proxy pointed at a removed model.
            try:
                sys.path.insert(0, str(self.repo_root))
                from proxy import providers  # type: ignore
                cfg = providers.load_local_config(str(self.data_dir))
                if cfg["managed"]["model"] == preset:
                    providers.save_managed_local_config(
                        str(self.data_dir), cfg["managed"]["base_url"], "")
                    if cfg["active_source"] == "managed":
                        providers.set_active_local_source(
                            str(self.data_dir), "custom")
                    cleared = True
            except Exception:
                pass
        return {"removed": preset, "reclaimed_bytes": reclaimed,
                "external_file_kept": external,
                "was_active": was_active, "managed_slot_cleared": cleared}

    def uninstall_all(self, include_runtime: bool = True) -> dict:
        reclaimed = 0
        for m in list(self.installed().get("models") or []):
            reclaimed += self.remove(m["preset_name"])["reclaimed_bytes"]
        if include_runtime:
            try:
                self.stop()
            except Exception:
                pass
            runtime_dir = self.local_dir / "runtime"
            if runtime_dir.exists():
                reclaimed += sum(p.stat().st_size
                                 for p in runtime_dir.rglob("*") if p.is_file())
                shutil.rmtree(runtime_dir)
            reg = self.installed()
            reg["runtime"] = None
            _installer.save_registry(self.data_dir, reg)
        return {"reclaimed_bytes": reclaimed}

    def benchmark(self, preset: str, estimate=None,
                  max_tokens: int = 128) -> dict:
        """Measured tok/s via benchmark.py against the running server,
        recorded beside the estimate in installed.json (plan §4.3).
        Starts/loads the model first if needed; never fabricates."""
        record = self._preset_or_raise(preset)
        try:
            from . import benchmark as _bench
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import benchmark as _bench  # type: ignore
        if not self.health(timeout_s=0.6)["healthy"]:
            started = self.start()
            if not started.get("ok"):
                return {"preset_name": preset, "decode_tok_s": None,
                        "error": f"runtime failed to start: {started}"}
        try:
            self.load(preset)
        except Exception:
            pass  # already loaded / router auto-loads on request
        if estimate is None:
            estimate = self._estimate_for(record)
        result = _bench.benchmark_and_record(
            self.data_dir, self.base_url(), preset,
            api_key=self.api_key(), estimate=estimate,
            preset_name=preset, max_tokens=max_tokens,
            conditions={"context": record.get("context"),
                        "kv_quant": record.get("kv_quant"),
                        "quant": record.get("quant")})
        result["preset_name"] = preset
        return result

    def _estimate_for(self, record: dict):
        """Estimator decode figure for this installed model, or None."""
        try:
            try:
                from . import catalogue as _cat
                from . import estimator as _est
                from . import hardware as _hw
            except ImportError:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                import catalogue as _cat  # type: ignore
                import estimator as _est  # type: ignore
                import hardware as _hw  # type: ignore
            entry = _cat.get_entry(record.get("catalogue_id") or "")
            if not entry:
                return None
            quant = next((q for q in entry.get("quants") or []
                          if q.get("name") == record.get("quant")), None)
            if quant is None:
                return None
            profile = _hw.detect_hardware(str(self.data_dir))
            est = _est.estimate(entry, quant, profile,
                                context=int(record.get("context")
                                            or MIN_AGENT_CONTEXT),
                                kv_quant=record.get("kv_quant") or "q8_0")
            return est.get("est_decode_tok_s")
        except Exception:
            return None

    def probe(self, preset: str, timeout: float = 300.0) -> dict:
        """Tool-call probe suite (probes.py) against the managed server."""
        self._preset_or_raise(preset)
        try:
            from . import probes as _probes
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import probes as _probes  # type: ignore
        if not self.health(timeout_s=0.6)["healthy"]:
            started = self.start()
            if not started.get("ok"):
                return {"preset_name": preset, "passed": False,
                        "error": f"runtime failed to start: {started}"}
        try:
            self.load(preset)
        except Exception:
            pass
        result = _probes.run_tool_call_probe(
            self.base_url(), preset, api_key=self.api_key(),
            timeout=timeout)
        result["preset_name"] = preset
        return result
