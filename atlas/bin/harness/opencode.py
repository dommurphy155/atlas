"""OpenCode adapter (anomalyco/opencode).

Mechanism: OpenCode reads ``~/.config/opencode/opencode.json`` (or
``$XDG_CONFIG_HOME/opencode/opencode.json``). A custom OpenAI-compatible
provider block routes it at the Atlas proxy::

    {
      "provider": {
        "atlas": {
          "npm": "@ai-sdk/openai-compatible",
          "name": "Atlas",
          "options": {"baseURL": "http://127.0.0.1:8788/v1",
                      "apiKey": "atlas"},
          "models": {"anthropic/claude-sonnet-4": {"name": "Atlas"}}
        }
      },
      "model": "atlas/anthropic/claude-sonnet-4"
    }

Models are referenced as ``atlas/<atlas-model-id>``; the model id itself
may contain slashes (``atlas/kilo-auto/free``). The dashboard chat
injects the selected model via ``OPENCODE_CONFIG_CONTENT`` per turn, so
the models map here only needs a sane default for CLI use; existing
entries are preserved and merged, never replaced.

The edit is a JSON read-modify-write preserving every other key
(providers, agents, permissions, MCP, plugins). A malformed file aborts
loudly rather than being overwritten. If only ``opencode.jsonc`` exists
we still write ``opencode.json`` — OpenCode merges both, and rewriting
JSONC would destroy comments. The orchestrator backs up + writes
atomically and rolls back on failure.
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
_DEFAULT_MODEL = "anthropic/claude-sonnet-4"


def _config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "opencode"
    if os.name == "nt":
        base = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(base) / ".config" / "opencode"
    return Path.home() / ".config" / "opencode"


def _config_path() -> Path:
    return _config_dir() / "opencode.json"


def _openai_base() -> str:
    return f"{get_atlas_base_url()}/v1"


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments outside strings (for reading .jsonc)."""
    out, i, in_str = [], 0, False
    while i < len(text):
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < len(text):
                out.append(text[i + 1]); i += 2; continue
            if c == '"':
                in_str = False
            i += 1; continue
        if c == '"':
            in_str = True; out.append(c); i += 1; continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = len(text) if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = len(text) if j < 0 else j + 2
            continue
        out.append(c); i += 1
    return "".join(out)


def _read_config(path: Path) -> dict | None:
    try:
        data = json.loads(_strip_jsonc(path.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _atlas_base(data: dict | None) -> str:
    if not data:
        return ""
    atlas = (data.get("provider") or {}).get("atlas") or {}
    options = atlas.get("options") or {}
    return str(options.get("baseURL") or "").strip()


class OpenCodeAdapter(HarnessAdapter):
    name = "opencode"
    display = "OpenCode"
    verify_cmd = 'opencode run "say OpenCode configured and working"'

    def config_path(self) -> Path:
        return _config_path()

    def executables(self) -> list[str]:
        return ["opencode"]

    # -- detection ---------------------------------------------------------
    def detect(self) -> tuple[bool, str]:
        exe = shutil.which("opencode")
        if exe:
            ver = self._version_probe(exe)
            return True, f"found {exe} {ver}".strip()
        local = Path.home() / ".opencode" / "bin" / "opencode"
        if local.exists():
            return True, f"found {local} (not on PATH)"
        if _config_dir().is_dir():
            return True, f"opencode config present at {_config_dir()} (binary not on PATH)"
        return False, (
            "opencode binary not found on PATH and no ~/.config/opencode. "
            "Install via `curl -fsSL https://opencode.ai/install | bash`, "
            "`npm i -g opencode-ai`, or `brew install anomalyco/tap/opencode`."
        )

    # -- installation ------------------------------------------------------
    def _install_methods(self) -> list[tuple[str, list[str]]]:
        import platform
        system = platform.system().lower()
        has = shutil.which
        candidates: list[tuple[str, list[str]]] = []
        if system in ("linux", "darwin") and has("curl") and has("bash"):
            candidates.append(("native installer",
                               ["bash", "-c",
                                "curl -fsSL https://opencode.ai/install | bash"]))
        if has("npm"):
            candidates.append(("npm", ["npm", "install", "-g", "opencode-ai"]))
        if system == "darwin" and has("brew"):
            candidates.append(("homebrew",
                               ["brew", "install", "anomalyco/tap/opencode"]))
        return candidates

    # -- planning ----------------------------------------------------------
    def inspect_and_plan(self) -> AdapterResult:
        cfg = _config_path()
        jsonc = _config_dir() / "opencode.jsonc"
        if not cfg.is_file() and jsonc.is_file():
            base = _atlas_base(_read_config(jsonc))
            if base and _same_base(base, _openai_base()):
                return AdapterResult(
                    changes=[], env_notes=[],
                    summary=[f"already configured in {jsonc}"],
                    verify_hint=self.verify_cmd)
        original = cfg.read_text(encoding="utf-8") if cfg.is_file() else None
        if original is None:
            data: dict = {}
        else:
            try:
                data = json.loads(original)
            except Exception as e:
                raise SetupError(
                    f"{cfg} is not valid JSON ({e}). Fix or back it up first; "
                    "Atlas will not overwrite a malformed config file."
                ) from e
            if not isinstance(data, dict):
                raise SetupError(f"{cfg} is not a JSON object — refusing to edit it.")

        provider = data.get("provider")
        if provider is None:
            provider = {}
        elif not isinstance(provider, dict):
            raise SetupError(f"{cfg}: 'provider' is not an object — refusing to edit it.")
        atlas = provider.get("atlas")
        if atlas is not None and not isinstance(atlas, dict):
            raise SetupError(f"{cfg}: 'provider.atlas' is not an object — refusing to edit it.")
        atlas = dict(atlas or {})
        options = atlas.get("options")
        options = dict(options) if isinstance(options, dict) else {}
        models = atlas.get("models")
        models = dict(models) if isinstance(models, dict) else {}

        before = json.dumps(data, sort_keys=True)
        options["baseURL"] = _openai_base()
        options.setdefault("apiKey", ATLAS_LOCAL_KEY)
        atlas["npm"] = "@ai-sdk/openai-compatible"
        atlas.setdefault("name", "Atlas")
        atlas["options"] = options
        models.setdefault(_DEFAULT_MODEL, {"name": "Atlas (default)"})
        atlas["models"] = models
        new_provider = dict(provider)
        new_provider["atlas"] = atlas
        new_data = dict(data)
        new_data["provider"] = new_provider
        new_data.setdefault("$schema", "https://opencode.ai/config.json")
        # Only claim the default model when the user has none; never
        # override an existing preference.
        if not new_data.get("model"):
            new_data["model"] = f"atlas/{_DEFAULT_MODEL}"

        if json.dumps(new_data, sort_keys=True) == before and original is not None:
            return AdapterResult(
                changes=[], env_notes=[],
                summary=[f"already configured in {cfg}"],
                verify_hint=self.verify_cmd,
            )

        summary = [f"edit {cfg}",
                   f"  • provider.atlas → {_openai_base()}"]
        if (_config_dir() / "opencode.jsonc").is_file() and original is None:
            summary.append("  • opencode.jsonc left untouched (OpenCode merges both)")
        preserved = [k for k in data if k != "provider"]
        if preserved:
            summary.append(f"  • preserved {len(preserved)} existing top-level setting(s)")
        mode = (os.stat(cfg).st_mode & 0o777) if cfg.exists() else 0o600
        change = FileChange(
            path=cfg, original_content=original,
            new_content=json.dumps(new_data, indent=2) + "\n", mode=mode,
        )
        return AdapterResult(changes=[change], env_notes=[], summary=summary,
                             verify_hint=self.verify_cmd)

    # -- routing -----------------------------------------------------------
    def config_state(self) -> dict[str, Any]:
        cfg = _config_path()
        out: dict[str, Any] = {"points_at_proxy": False, "endpoint": "",
                               "expected": _openai_base(), "warnings": [],
                               "exists": cfg.is_file(), "path": str(cfg)}
        if not cfg.is_file():
            jsonc = _config_dir() / "opencode.jsonc"
            if jsonc.is_file():
                base = _atlas_base(_read_config(jsonc))
                out.update({"exists": True, "path": str(jsonc),
                            "endpoint": base,
                            "points_at_proxy": bool(base) and _same_base(base, _openai_base())})
                if base and not out["points_at_proxy"]:
                    out["warnings"].append(f"baseURL is {base}")
                return out
            out["warnings"].append("no opencode.json yet")
            return out
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            out["warnings"].append(f"opencode.json is not valid JSON: {exc}")
            return out
        atlas = (data.get("provider") or {}).get("atlas") or {}
        options = atlas.get("options") or {}
        base = str(options.get("baseURL") or "").strip()
        out["endpoint"] = base
        # _same_base compares scheme/host/port; the /v1 suffix is expected.
        out["points_at_proxy"] = _same_base(base, _openai_base())
        if base and not out["points_at_proxy"]:
            out["warnings"].append(f"baseURL is {base}")
        return out

    # -- verification ------------------------------------------------------
    def _verify_static(self) -> tuple[bool, str]:
        state = self.config_state()
        if state["points_at_proxy"]:
            return True, f"opencode.json provider.atlas → {state['endpoint']}"
        return False, "opencode.json does not point provider.atlas at Atlas"
