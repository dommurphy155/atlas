"""Pi adapter (Earendil Pi coding agent).

Mechanism (CONFIRMED against pi 1.12.0 docs + live run): Pi reads custom
OpenAI-compatible providers from ``~/.pi/agent/models.json``
(``$PI_CODING_AGENT_DIR/models.json`` when set)::

    {"providers": {"atlas": {
        "baseUrl": "http://127.0.0.1:8788/v1",
        "api": "openai-completions",
        "apiKey": "atlas",
        "models": [{"id": "atlas", "name": "Atlas (proxy model)"}]}}}

and ``~/.pi/agent/settings.json`` ``defaultProvider``/``defaultModel`` pick
the startup model. The literal dummy key ``atlas`` is sent to the local
proxy, which ignores it — no real credential, no env var, ``auth.json``
(``/login`` credentials) is never touched.

Edits are JSON read-modify-write preserving every other provider/setting.
A malformed file aborts with a clear error rather than being overwritten.
The orchestrator backs up and writes atomically.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from .core import (
    AdapterResult,
    FileChange,
    HarnessAdapter,
    SetupError,
    _same_base,
    get_atlas_base_url,
)

ATLAS_LOCAL_KEY = "atlas"
PROVIDER_ID = "atlas"
MODEL_ID = "atlas"


def _openai_base() -> str:
    return f"{get_atlas_base_url()}/v1"


def _pi_agent_dir() -> Path:
    override = os.environ.get("PI_CODING_AGENT_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".pi" / "agent"


def _load_json(path: Path) -> tuple[dict[str, Any], str | None]:
    if not path.is_file():
        return {}, None
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}, text
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SetupError(f"{path} is not valid JSON ({exc}); fix it first, "
                         "Atlas will not overwrite it")
    if not isinstance(data, dict):
        raise SetupError(f"{path} must contain a JSON object")
    return data, text


class PiAdapter(HarnessAdapter):
    name = "pi"
    display = "Pi"
    verify_cmd = 'pi -p --model atlas/atlas "say Pi configured and working"'

    def pi_home(self) -> Path:
        return _pi_agent_dir()

    def config_path(self) -> Path:
        return _pi_agent_dir() / "models.json"

    def executables(self) -> list[str]:
        return ["pi"]

    # -- detection ---------------------------------------------------------
    def detect(self) -> tuple[bool, str]:
        pi = self.binary_path()
        if pi:
            ver = self._version_probe(pi)
            return True, f"found {pi} {ver}".strip()
        if _pi_agent_dir().is_dir():
            return True, f"pi config present at {_pi_agent_dir()} (binary not on PATH)"
        return False, (
            "pi binary not found on PATH and no ~/.pi. "
            "Install via `npm install -g --ignore-scripts "
            "@earendil-works/pi-coding-agent` or "
            "`curl -fsSL https://pi.dev/install.sh | sh`."
        )

    # -- installation ------------------------------------------------------
    def _install_methods(self) -> list[tuple[str, list[str]]]:
        methods: list[tuple[str, list[str]]] = []
        npm = shutil.which("npm")
        if npm:
            methods.append(("npm", [npm, "install", "-g", "--ignore-scripts",
                                    "@earendil-works/pi-coding-agent"]))
        if os.name != "nt" and shutil.which("curl") and shutil.which("sh"):
            methods.append(("pi.dev installer",
                            ["sh", "-c", "curl -fsSL https://pi.dev/install.sh | sh"]))
        return methods

    # -- planning ----------------------------------------------------------
    def inspect_and_plan(self) -> AdapterResult:
        changes: list[FileChange] = []
        summary: list[str] = []

        models_path = self.config_path()
        models, models_text = _load_json(models_path)
        providers = models.get("providers")
        if providers is None:
            providers = {}
            models["providers"] = providers
        if not isinstance(providers, dict):
            raise SetupError(f"{models_path}: 'providers' must be an object")
        desired = {
            "baseUrl": _openai_base(),
            "api": "openai-completions",
            "apiKey": ATLAS_LOCAL_KEY,
            "models": [{"id": MODEL_ID, "name": "Atlas (proxy model)",
                        "contextWindow": 200000, "maxTokens": 16384,
                        "reasoning": True}],
        }
        existing = providers.get(PROVIDER_ID)
        if existing != desired:
            providers[PROVIDER_ID] = desired
            changes.append(FileChange(
                path=models_path, original_content=models_text,
                new_content=json.dumps(models, indent=2) + "\n", mode=0o600))
            summary.append(f"edit {models_path}")
            summary.append("  • providers.atlas → Atlas proxy "
                           "(openai-completions, literal key 'atlas')")

        settings_path = _pi_agent_dir() / "settings.json"
        settings, settings_text = _load_json(settings_path)
        # Only claim the default when Pi has none yet — never steal a
        # working default provider/model the user already chose.
        if not settings.get("defaultProvider"):
            settings["defaultProvider"] = PROVIDER_ID
            settings["defaultModel"] = MODEL_ID
            changes.append(FileChange(
                path=settings_path, original_content=settings_text,
                new_content=json.dumps(settings, indent=2) + "\n", mode=0o600))
            summary.append(f"edit {settings_path}")
            summary.append("  • defaultProvider/defaultModel → atlas/atlas "
                           "(no default was set)")

        if not changes:
            return AdapterResult(changes=[], env_notes=[],
                                 summary=[f"already configured in {models_path}"],
                                 verify_hint="pi --list-models atlas")
        return AdapterResult(changes=changes, env_notes=[], summary=summary,
                             verify_hint="pi --list-models atlas")

    # -- routing -----------------------------------------------------------
    def config_state(self) -> dict[str, Any]:
        cfg = self.config_path()
        out: dict[str, Any] = {"points_at_proxy": False, "endpoint": "",
                               "expected": _openai_base(), "warnings": [],
                               "exists": cfg.is_file(), "path": str(cfg),
                               "provider": "", "model": ""}
        if not cfg.is_file():
            out["warnings"].append("no models.json yet")
            return out
        try:
            models, _ = _load_json(cfg)
        except Exception as exc:  # noqa: BLE001
            out["warnings"].append(str(exc))
            return out
        provider = (models.get("providers") or {}).get(PROVIDER_ID)
        if not isinstance(provider, dict):
            out["warnings"].append("no providers.atlas entry")
            return out
        base = str(provider.get("baseUrl") or "")
        out["endpoint"] = base
        out["provider"] = PROVIDER_ID
        entries = provider.get("models") or []
        if entries and isinstance(entries[0], dict):
            out["model"] = str(entries[0].get("id") or "")
        out["points_at_proxy"] = _same_base(base, _openai_base())
        if base and not out["points_at_proxy"]:
            out["warnings"].append(f"baseUrl is {base}")
        if not base:
            out["warnings"].append("no baseUrl in providers.atlas")
        return out

    # -- verification ------------------------------------------------------
    def _probe_verify(self) -> tuple[bool, str] | None:
        pi = self.binary_path()
        if not pi:
            return None
        import subprocess
        try:
            r = subprocess.run([pi, "--offline", "--list-models", PROVIDER_ID],
                               capture_output=True, text=True, timeout=30,
                               stdin=subprocess.DEVNULL)
        except Exception:
            return None
        out = (r.stdout or "") + (r.stderr or "")
        if MODEL_ID in out and r.returncode == 0:
            return True, "pi lists the atlas/atlas model"
        return None

    def _verify_static(self) -> tuple[bool, str]:
        state = self.config_state()
        if state["points_at_proxy"]:
            return True, "models.json providers.atlas points at the Atlas proxy"
        return False, "; ".join(state["warnings"]) or "models.json not routed to Atlas"
