"""Claude Code adapter.

Mechanism (CONFIRMED against code.claude.com/docs and verified on 2.1.332):
two env vars in the ``env`` block of the USER settings file
(``~/.claude/settings.json``, or ``$CLAUDE_CONFIG_DIR/settings.json``):

    env.ANTHROPIC_BASE_URL   = http://127.0.0.1:8788
    env.ANTHROPIC_AUTH_TOKEN = sk-or-v1-atlas-dummy-key

That is the entire change. ANTHROPIC_AUTH_TOKEN → Authorization: Bearer
(verified: the Atlas proxy accepts Bearer and returns 200). Nothing else in
the file is touched — permissions, hooks, plugins, marketplaces, model
preferences, availableModels, ~/.claude.json etc. are all preserved verbatim.

The edit is a JSON read-modify-write that preserves every other key. The file
is strict JSON (no comments); a malformed file aborts with a clear error rather
than being overwritten. The orchestrator backs up and writes atomically.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .core import (
    AdapterResult,
    ATLAS_DUMMY_KEY,
    FileChange,
    HarnessAdapter,
    SetupError,
    _same_base,
    get_atlas_base_url,
)

# The model Atlas serves for Claude Code by default. Kept as a note only —
# we do NOT write `model` (that would override the user's preference).
_DEFAULT_MODEL_HINT = "anthropic/claude-sonnet-4"


def _claude_config_dir() -> Path:
    """Resolve the Claude config dir. CLAUDE_CONFIG_DIR wins, else ~/.claude."""
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude"


def _settings_path(config_dir: Path) -> Path:
    return config_dir / "settings.json"


class ClaudeAdapter(HarnessAdapter):
    name = "claude"
    display = "Claude Code"
    verify_cmd = 'claude -p "say Claude Code configured and working"'

    def config_path(self) -> Path:
        return _settings_path(_claude_config_dir())

    # -- detection ---------------------------------------------------------
    def detect(self) -> tuple[bool, str]:
        claude = shutil.which("claude")
        if claude:
            ver = ""
            try:
                import subprocess
                r = subprocess.run([claude, "--version"], capture_output=True,
                                   text=True, timeout=10)
                first = (r.stdout or r.stderr or "").strip().splitlines()
                ver = first[0] if first else ""
            except Exception:
                ver = "(version unknown)"
            return True, f"found {claude} {ver}".strip()
        # Config dir present even if binary not on PATH (e.g. native install
        # not yet linked) — still counts as installed for setup purposes.
        cfg = _settings_path(_claude_config_dir())
        if cfg.is_file() or _claude_config_dir().is_dir():
            return True, f"claude config present at {_claude_config_dir()} (binary not on PATH)"
        return False, (
            "claude binary not found on PATH and no ~/.claude. "
            "Install via the native installer (curl -fsSL https://claude.ai/install.sh | bash), "
            "`npm i -g @anthropic-ai/claude-code`, or `brew install --cask claude-code`."
        )

    # -- installation ------------------------------------------------------
    def install(self) -> tuple[bool, str]:
        """Install Claude Code after user approval. Never prompts again."""
        import subprocess

        if shutil.which("claude"):
            return True, "claude already present on PATH"

        method = self._pick_install_method()
        if method is None:
            return False, (
                "no supported installer found. Install manually via the native "
                "installer (curl -fsSL https://claude.ai/install.sh | bash), "
                "`npm i -g @anthropic-ai/claude-code`, or `brew install --cask claude-code`."
            )
        label, cmd = method
        from .core import CONSOLE  # noqa: WPS433
        CONSOLE.print(f"  [dim]installing via {label}: {' '.join(cmd)}[/dim]")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        except FileNotFoundError:
            return False, f"{label} not found after selection"
        except subprocess.TimeoutExpired:
            return False, f"{label} timed out"
        except Exception as e:
            return False, f"{label} failed to run: {e}"

        if r.returncode != 0:
            lines = (r.stderr or r.stdout or "").strip().splitlines()
            tail = lines[-1] if lines else f"exit {r.returncode}"
            return False, f"{label} exited {r.returncode}: {tail}"

        # The native installer may place claude in ~/.local/bin, not on PATH
        # for the current process. Accept either an updated PATH or the
        # canonical install location.
        if shutil.which("claude"):
            return True, "installed"
        native = Path.home() / ".local" / "bin" / "claude"
        if native.exists():
            return True, "installed (in ~/.local/bin — open a new shell if not on PATH)"
        return False, (
            f"{label} reported success but 'claude' is not on PATH. "
            "Open a new shell or add the install dir to PATH."
        )

    def _pick_install_method(self):
        """Return (label, argv) for the best install method, or None.

        Prefers the official native installer (works on all platforms with a
        shell), then npm, then Homebrew. Cross-platform.
        """
        import platform
        system = platform.system().lower()
        has = shutil.which

        candidates = []
        # Native installer: POSIX shells only (curl + bash).
        if system in ("linux", "darwin") and has("curl") and has("bash"):
            candidates.append(("native installer",
                               ["bash", "-c",
                                "curl -fsSL https://claude.ai/install.sh | bash"]))
        if system == "darwin" and has("brew"):
            candidates.append(("homebrew", ["brew", "install", "--cask", "claude-code"]))
        if has("npm"):
            candidates.append(("npm", ["npm", "install", "-g", "@anthropic-ai/claude-code"]))
        return candidates[0] if candidates else None

    # -- planning ----------------------------------------------------------
    def inspect_and_plan(self) -> AdapterResult:
        cfg = _settings_path(_claude_config_dir())
        original = cfg.read_text(encoding="utf-8") if cfg.is_file() else None

        if original is None:
            data: dict = {}
        else:
            try:
                data = json.loads(original)
            except Exception as e:
                # Strict JSON: never destroy a malformed file — abort loudly.
                raise SetupError(
                    f"{cfg} is not valid JSON ({e}). Fix or back it up first; "
                    "Atlas will not overwrite a malformed settings file."
                )
            if not isinstance(data, dict):
                raise SetupError(f"{cfg} is not a JSON object — refusing to edit it.")

        env = data.get("env")
        if env is None:
            env = {}
        elif not isinstance(env, dict):
            raise SetupError(f"{cfg}: 'env' is not an object — refusing to edit it.")

        before = dict(env)
        new_env = dict(env)  # immutable-style copy
        new_env["ANTHROPIC_BASE_URL"] = get_atlas_base_url()
        new_env["ANTHROPIC_AUTH_TOKEN"] = ATLAS_DUMMY_KEY

        # Idempotent: if nothing actually changes, no write needed.
        if new_env == before and original is not None:
            return AdapterResult(
                changes=[],
                env_notes=[],
                summary=[f"already configured in {cfg}"],
                verify_hint="claude auth status --text",
            )

        new_data = dict(data)  # preserve all other top-level keys
        new_data["env"] = new_env
        new_content = json.dumps(new_data, indent=2) + "\n"

        mode = None
        if cfg.exists():
            mode = os.stat(cfg).st_mode & 0o777

        # Build a precise "what changes" summary.
        summary = [f"edit {cfg}"]
        for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
            old = before.get(k)
            new = new_env[k]
            if old != new:
                shown_old = "(unset)" if old is None else (old[:12] + "…" if k.endswith("TOKEN") and old else old)
                summary.append(f"  • env.{k}: {shown_old} → {new[:12] + '…' if k.endswith('TOKEN') else new}")
        preserved = [k for k in data if k != "env"]
        if preserved:
            summary.append(f"  • preserved {len(preserved)} existing top-level setting(s)")

        change = FileChange(
            path=cfg,
            original_content=original,
            new_content=new_content,
            mode=mode if mode is not None else 0o600,
        )
        return AdapterResult(
            changes=[change],
            env_notes=[],
            summary=summary,
            verify_hint="claude auth status --text",
        )

    # -- routing -----------------------------------------------------------
    def config_state(self) -> dict:
        """Read the live settings file and judge routing, not formatting.

        Configured means: the file exists and ``env.ANTHROPIC_BASE_URL`` points
        at the Atlas proxy. The token is deliberately NOT required to equal the
        dummy — a real Anthropic key or any other value routes fine, and the
        proxy accepts Bearer regardless.
        """
        cfg = _settings_path(_claude_config_dir())
        out = {"points_at_proxy": False, "endpoint": "", "expected": get_atlas_base_url(),
               "warnings": [], "exists": cfg.is_file(), "path": str(cfg)}
        if not cfg.is_file():
            out["warnings"].append("no settings.json yet")
            return out
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            out["warnings"].append(f"settings.json is not valid JSON: {exc}")
            return out
        env = data.get("env") if isinstance(data.get("env"), dict) else {}
        base = str(env.get("ANTHROPIC_BASE_URL") or "").strip()
        out["endpoint"] = base
        out["points_at_proxy"] = _same_base(base, get_atlas_base_url())
        if base and not out["points_at_proxy"]:
            out["warnings"].append(f"base URL is {base}")
        if not env.get("ANTHROPIC_AUTH_TOKEN"):
            out["warnings"].append("no ANTHROPIC_AUTH_TOKEN set")
        return out

    # -- verification ------------------------------------------------------
    def check_proxy(self) -> tuple[bool, str]:
        """Probe the Atlas proxy /health endpoint. Never raises."""
        import urllib.request
        url = f"{get_atlas_base_url()}/health"
        try:
            with urllib.request.build_opener(
                urllib.request.ProxyHandler({})
            ).open(url, timeout=3) as resp:
                return True, f"{resp.status} {resp.reason}"
        except Exception as e:
            return False, str(e)

    def verify(self) -> tuple[bool, str]:
        claude = shutil.which("claude")
        if not claude:
            # Can't run the probe; fall back to a static check of the file.
            return self._verify_static()
        try:
            import subprocess
            r = subprocess.run([claude, "auth", "status", "--text"],
                               capture_output=True, text=True, timeout=20)
            out = (r.stdout or "") + (r.stderr or "")
            if get_atlas_base_url() in out:
                return True, "claude auth status shows the Atlas base URL"
            # Fall back to static file check if the probe didn't show it.
            return self._verify_static()
        except Exception as e:
            return False, f"verification error: {e}"

    def _verify_static(self) -> tuple[bool, str]:
        cfg = _settings_path(_claude_config_dir())
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            env = data.get("env", {})
            if env.get("ANTHROPIC_BASE_URL") == get_atlas_base_url() and \
               env.get("ANTHROPIC_AUTH_TOKEN") == ATLAS_DUMMY_KEY:
                return True, "settings.json has the Atlas base URL + token"
            return False, "settings.json does not contain the Atlas values"
        except Exception as e:
            return False, f"could not read settings.json: {e}"