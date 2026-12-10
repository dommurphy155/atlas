"""Codex CLI adapter.

Mechanism (CONFIRMED against developers.openai.com/codex/config-advanced and
verified on codex-cli 0.172.0): a custom provider in the USER-layer
``$CODEX_HOME/config.toml`` (default ``~/.codex/config.toml``) plus a dummy
key in ``$CODEX_HOME/auth.json``.

Edits, all in the user layer (project layer ignores provider keys):
  1. top-level ``model_provider = "atlas"``
  2. a ``[model_providers.atlas]`` table pointing base_url at the proxy,
     with NO ``env_key`` (see below)
  3. ``~/.codex/auth.json`` = {"auth_mode":"apikey","OPENAI_API_KEY":<dummy>}

Why no env_key: on 0.172.0, a provider with ``env_key`` reads the key ONLY
from that env var and ignores auth.json — a fresh shell with nothing exported
fails "Missing environment variable: OPENAI_API_KEY". Omitting env_key makes
Codex authenticate from auth.json, so no manual export is ever required.

TOML is edited surgically (text-level) to preserve comments, key order, and
every unrelated table ([projects.*], [tui*], [notice.*], other providers).
Machine-specific settings (sandbox_mode, approval_policy, model, trust) are
never copied or altered.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

from .core import (
    ATLAS_DUMMY_KEY,
    AdapterResult,
    FileChange,
    HarnessAdapter,
    _same_base,
    get_atlas_base_url,
)

# Reserved provider ids that cannot be redefined (CONFIRMED).
_RESERVED_IDS = {
    "openai", "ollama", "lmstudio",
    "amazon-bedrock", "amazon-bedrock-runtime", "gcp",
}

# Our provider id — chosen to avoid the reserved set.
_PROVIDER_ID = "atlas"
_PROVIDER_DISPLAY = "Atlas Local Proxy"


def _provider_base_url() -> str:
    """The OpenAI-compatible base URL for the Atlas proxy, resolved at call time.

    base_url MUST include the /v1 suffix; Codex appends /responses. (CONFIRMED)
    """
    return f"{get_atlas_base_url()}/v1"


def _codex_home() -> Path:
    """Resolve CODEX_HOME (CONFIRMED env var), default ~/.codex. Cross-platform."""
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".codex"


def _config_path(home: Path) -> Path:
    return home / "config.toml"


def _provider_block(pid: str) -> str:
    """The TOML table to append for our provider.

    NOTE: deliberately NO ``env_key``. On codex-cli 0.172.0, setting env_key
    makes Codex read the key ONLY from that environment variable and ignore
    ``~/.codex/auth.json`` — so a fresh shell with nothing exported fails with
    "Missing environment variable: OPENAI_API_KEY". Omitting env_key makes
    Codex fall back to auth.json, which we populate via
    ``codex login --with-api-key`` so no manual export is ever required.
    """
    return (
        f"[model_providers.{pid}]\n"
        f'name = "{_PROVIDER_DISPLAY}"\n'
        f'base_url = "{_provider_base_url()}"\n'
        f'wire_api = "responses"\n'
        f"requires_openai_auth = false\n"
    )


def _has_provider_table(text: str, pid: str) -> bool:
    """True if a [model_providers.<pid>] table header already exists."""
    pat = re.compile(rf"^\s*\[model_providers\.{re.escape(pid)}\]\s*$", re.MULTILINE)
    return bool(pat.search(text))


def _set_top_level_model_provider(text: str, pid: str) -> str:
    """Set/replace the top-level ``model_provider = "..."`` line, preserving the rest.

    Only a line at column 0 (not inside a table) is treated as top-level.
    If absent, it is inserted after the last top-level key / before the first
    table header.
    """
    lines = text.splitlines(keepends=True)
    # Find an existing top-level model_provider line (no leading whitespace,
    # before any [table] header).
    in_table = False
    target_idx = None
    first_table_idx = None
    last_toplevel_idx = None
    for i, ln in enumerate(lines):
        stripped = ln.strip()
        if stripped.startswith("["):
            if not in_table and first_table_idx is None:
                first_table_idx = i
            in_table = True
            continue
        if not in_table:
            last_toplevel_idx = i
            if re.match(r'^model_provider\s*=', ln):
                target_idx = i
    if target_idx is not None:
        lines[target_idx] = f'model_provider = "{pid}"\n'
        return "".join(lines)
    # Insert a new line in the top-level region.
    new_line = f'model_provider = "{pid}"\n'
    if last_toplevel_idx is not None:
        lines.insert(last_toplevel_idx + 1, new_line)
        # If the next line is a table header, add a blank separator.
        nxt = last_toplevel_idx + 2
        if nxt < len(lines) and lines[nxt].strip().startswith("["):
            lines.insert(last_toplevel_idx + 2, "\n")
    elif first_table_idx is not None:
        # Insert before the first table, with a blank line so the top-level
        # key doesn't butt against the table header.
        lines.insert(first_table_idx, new_line)
        lines.insert(first_table_idx + 1, "\n")
    else:
        lines.insert(0, new_line)
    return "".join(lines)


def _append_provider_table(text: str, pid: str) -> str:
    """Append the provider table at end of file, separated by a blank line."""
    if text and not text.endswith("\n"):
        text += "\n"
    block = "\n" + _provider_block(pid)
    return text + block


def _provider_table_body(text: str, pid: str) -> str | None:
    """Body of [model_providers.<pid>] (up to next header/EOF), or None."""
    pat = re.compile(
        rf"(?ms)^\[model_providers\.{re.escape(pid)}\]\s*\n(.*?)(?=^\[|\Z)"
    )
    m = pat.search(text)
    return m.group(1) if m else None


def _provider_url_current(text: str, pid: str) -> bool:
    """True when the provider table's base_url already matches the proxy."""
    body = _provider_table_body(text, pid)
    if body is None:
        return False
    m = re.search(r'(?m)^\s*base_url\s*=\s*"([^"]+)"', body)
    return bool(m) and _same_base(m.group(1), _provider_base_url())


def _rewrite_provider_table(text: str, pid: str) -> str:
    """Replace an existing provider table in place with the canonical block.

    Used when the table exists but is stale (wrong base_url after a port
    change, or missing wire_api after an old write). Rewriting in place —
    never appending a second [model_providers.<pid>] header — keeps the
    TOML valid. No-op when the table is already current.
    """
    if _provider_url_current(text, pid):
        return text
    pat = re.compile(
        rf"(?ms)^\[model_providers\.{re.escape(pid)}\]\s*\n.*?(?=^\[|\Z)"
    )
    new_text, n = pat.subn(_provider_block(pid), text, count=1)
    return new_text if n else _append_provider_table(text, pid)


class CodexAdapter(HarnessAdapter):
    name = "codex"
    display = "Codex CLI"
    verify_cmd = 'codex exec "working"'

    def codex_home(self) -> Path:
        return _codex_home()

    def config_path(self) -> Path:
        return _config_path(self.codex_home())

    # -- detection ---------------------------------------------------------
    def detect(self) -> tuple[bool, str]:
        # 1. binary on PATH
        codex = shutil.which("codex")
        home = self.codex_home()
        if codex:
            ver = self._version_probe(codex)
            return True, f"found {codex} {ver}".strip()
        # 2/3. state dir or config present even if not on PATH
        if _config_path(home).is_file() or home.is_dir():
            return True, f"codex home present at {home} (binary not on PATH)"
        return False, (
            "codex binary not found on PATH and no ~/.codex. "
            "Install via `npm i -g @openai/codex`, `brew install codex`, "
            "or the GitHub releases binary."
        )

    # -- installation ------------------------------------------------------
    def install(self) -> tuple[bool, str]:
        """Install Codex CLI: npm first, then the official install script.

        Runs only after the user approved. Never prompts again. Primary method
        is ``npm i -g @openai/codex``; if that fails (or npm is absent) it
        falls back to the official curl/PowerShell installer for the platform.
        Verifies the binary afterwards.
        """
        import subprocess

        # Guard: never clobber an existing install that detect() might have
        # missed (e.g. present but not on PATH).
        if shutil.which("codex"):
            return True, "codex already present on PATH"

        methods = self._install_methods()
        if not methods:
            return False, (
                "no supported installer found. Install manually via "
                "`npm i -g @openai/codex` or the official script "
                "(curl …chatgpt.com/codex/install.sh | bash / "
                "irm https://chatgpt.com/codex/install.ps1 | iex)."
            )

        from .core import CONSOLE  # noqa: WPS433
        last_err = "no method succeeded"
        for label, cmd in methods:
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=900,
                                   env=self._install_env())
            except FileNotFoundError:
                CONSOLE.print(f"  {label} ❌ not found")
                last_err = f"{label} not found"
                continue
            except subprocess.TimeoutExpired:
                CONSOLE.print(f"  {label} ❌ timed out")
                last_err = f"{label} timed out"
                continue
            except Exception as e:
                CONSOLE.print(f"  {label} ❌ {e}")
                last_err = f"{label} failed to run: {e}"
                continue

            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip().splitlines()
                tail = err[-1] if err else "unknown"
                CONSOLE.print(f"  {label} ❌ Failed")
                last_err = f"{label} exited {r.returncode}: {tail}"
                continue

            # Verify the binary is now available (don't assume success).
            if not self._codex_on_path():
                CONSOLE.print(f"  {label} ⚠ installed but not on PATH")
                last_err = (f"{label} reported success but 'codex' is not on PATH. "
                            "Open a new shell or add the install dir to PATH.")
                continue
            CONSOLE.print(f"  {label} ✔ Success")
            return True, "installed"

        return False, last_err

    @staticmethod
    def _codex_on_path() -> bool:
        """True if codex is on PATH or in a well-known install location.

        On Windows an npm global install lands in %APPDATA%\\npm, which may not
        be on PATH in the current (pre-login) process — check it explicitly so
        a successful install isn't reported as a failure.
        """
        if shutil.which("codex"):
            return True
        if os.name == "nt":
            for base in (os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")):
                if base and (Path(base) / "npm" / "codex.cmd").exists():
                    return True
                if base and (Path(base) / "codex" / "bin" / "codex.exe").exists():
                    return True
        local = Path.home() / ".local" / "bin" / "codex"
        return local.exists()

    @staticmethod
    def _install_env() -> dict:
        """Env for the installers. CODEX_NON_INTERACTIVE stops the official
        script prompting on a non-TTY (the wizard has no controlling terminal),
        which otherwise fails with 'stdin is not a terminal'."""
        env = dict(os.environ)
        env["CODEX_NON_INTERACTIVE"] = "1"
        return env

    def _install_methods(self) -> list[tuple[str, list[str]]]:
        """Ordered install methods: npm first, official script as fallback.

        - npm: ``npm i -g @openai/codex`` (primary, all platforms).
        - POSIX: ``curl -fsSL https://chatgpt.com/codex/install.sh | bash``.
        - Windows: ``irm https://chatgpt.com/codex/install.ps1 | iex``.
        """
        import platform
        system = platform.system().lower()
        has = shutil.which
        methods: list[tuple[str, list[str]]] = []

        if has("npm"):
            methods.append(("npm install -g @openai/codex",
                            ["npm", "install", "-g", "@openai/codex"]))

        if system == "windows":
            if has("powershell") or has("pwsh"):
                ps = has("pwsh") or has("powershell")
                assert ps is not None
                methods.append(("irm https://chatgpt.com/codex/install.ps1 | iex",
                                [ps, "-NoProfile", "-Command",
                                 "irm https://chatgpt.com/codex/install.ps1 | iex"]))
        else:
            if has("curl") and has("bash"):
                methods.append(("curl -fsSL https://chatgpt.com/codex/install.sh | bash",
                                ["bash", "-c",
                                 "curl -fsSL https://chatgpt.com/codex/install.sh | bash"]))
        return methods

    # -- planning ----------------------------------------------------------
    def inspect_and_plan(self) -> AdapterResult:
        home = self.codex_home()
        cfg = _config_path(home)
        original = cfg.read_text(encoding="utf-8") if cfg.is_file() else None

        # Preserve 0600 if the file already exists with tight perms.
        mode = None
        if cfg.exists():
            mode = os.stat(cfg).st_mode & 0o777

        text = original if original is not None else ""

        # The auth file Codex reads when the provider has no env_key. Writing
        # this is what removes the "export OPENAI_API_KEY" requirement: a fresh
        # shell with nothing exported still authenticates from auth.json.
        auth_path = home / "auth.json"
        auth_change = self._auth_change(auth_path)

        # Already configured? Table + pointer AND the table must carry the
        # current proxy base_url — a port change leaves a stale base_url in
        # an otherwise-correct table, and early-returning here is exactly
        # how `atlas ports` silently failed to propagate to Codex.
        if _has_provider_table(text, _PROVIDER_ID) and re.search(
            rf'(?m)^model_provider\s*=\s*"{re.escape(_PROVIDER_ID)}"', text
        ) and _provider_url_current(text, _PROVIDER_ID):
            changes = [auth_change] if auth_change else []
            return AdapterResult(
                changes=changes,
                env_notes=[],
                summary=(["  • write ~/.codex/auth.json (dummy key)"] if auth_change else []),
                verify_hint="codex doctor",
            )

        new_text = _set_top_level_model_provider(text, _PROVIDER_ID)
        # Avoid duplicating the table if a stale one exists without the
        # pointer; an existing table with a stale base_url is rewritten
        # in place (never duplicated).
        if not _has_provider_table(new_text, _PROVIDER_ID):
            new_text = _append_provider_table(new_text, _PROVIDER_ID)
        else:
            new_text = _rewrite_provider_table(new_text, _PROVIDER_ID)

        change = FileChange(
            path=cfg,
            original_content=original,
            new_content=new_text,
            mode=mode if mode is not None else 0o600,
        )
        summary = [
            f"edit {cfg}",
            f"  • set model_provider = \"{_PROVIDER_ID}\"",
            f"  • add [model_providers.{_PROVIDER_ID}] → {_provider_base_url()} "
            f"(wire_api=responses, no env_key)",
        ]
        changes = [change]
        if auth_change:
            summary.append("  • write ~/.codex/auth.json (dummy key, no export needed)")
            changes.append(auth_change)
        return AdapterResult(
            changes=changes,
            env_notes=[],
            summary=summary,
            verify_hint="codex doctor",
        )

    def _auth_change(self, auth_path: Path):
        """Build a FileChange that writes the dummy key into auth.json.

        Returns None if auth.json already holds the correct dummy key (no-op).
        Uses the exact schema ``codex login --with-api-key`` produces:
        {"auth_mode": "apikey", "OPENAI_API_KEY": "<key>"}.
        """
        import json
        desired = {"auth_mode": "apikey", "OPENAI_API_KEY": ATLAS_DUMMY_KEY}
        original = auth_path.read_text(encoding="utf-8") if auth_path.is_file() else None
        if original is not None:
            try:
                if json.loads(original) == desired:
                    return None  # already correct
            except Exception:
                pass  # malformed → rewrite
        mode = None
        if auth_path.exists():
            mode = os.stat(auth_path).st_mode & 0o777
        return FileChange(
            path=auth_path,
            original_content=original,
            new_content=json.dumps(desired, indent=2) + "\n",
            mode=mode if mode is not None else 0o600,
        )

    # -- routing -----------------------------------------------------------
    def config_state(self) -> dict[str, Any]:
        """Judge routing from the live config.toml, whatever the provider id.

        The operator's file may name the provider anything (``myprovider``,
        ``atlas``, …) and may authenticate via ``env_key`` or ``auth.json``.
        None of that changes whether requests reach the proxy, so none of it
        counts as unconfigured. Only the resolved ``base_url`` decides.
        """
        home = self.codex_home()
        cfg = _config_path(home)
        out: dict[str, Any] = {"points_at_proxy": False, "endpoint": "", "expected": _provider_base_url(),
               "warnings": [], "exists": cfg.is_file(), "path": str(cfg),
               "provider": "", "auth": ""}
        if not cfg.is_file():
            out["warnings"].append("no config.toml yet")
            return out
        try:
            text = cfg.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            out["warnings"].append(f"could not read config.toml: {exc}")
            return out

        # Which provider is active — any id, top-level only.
        m = re.search(r'(?m)^model_provider\s*=\s*"([^"]+)"', text)
        pid = m.group(1) if m else ""
        out["provider"] = pid
        if not pid:
            out["warnings"].append("no top-level model_provider set")
            return out

        # That provider's base_url. Table header must match the id exactly.
        base = ""
        pat = re.compile(
            rf"(?ms)^\[model_providers\.{re.escape(pid)}\]\s*\n(.*?)(?=^\[|\Z)"
        )
        bm = pat.search(text)
        if bm:
            um = re.search(r'(?m)^\s*base_url\s*=\s*"([^"]+)"', bm.group(1))
            base = um.group(1) if um else ""
            em = re.search(r'(?m)^\s*env_key\s*=\s*"([^"]+)"', bm.group(1))
            out["auth"] = f"env_key {em.group(1)}" if em else "auth.json"
        else:
            out["warnings"].append(f"no [model_providers.{pid}] table")
            return out

        out["endpoint"] = base
        out["points_at_proxy"] = _same_base(base, _provider_base_url())
        if base and not out["points_at_proxy"]:
            out["warnings"].append(f"base URL is {base}")
        # A missing auth source is a real fault even when the URL is right.
        if out["auth"] == "auth.json" and not (home / "auth.json").is_file():
            out["warnings"].append("no auth.json and no env_key")
        return out

    # -- verification ------------------------------------------------------
    def verify(self) -> tuple[bool, str]:
        codex = shutil.which("codex")
        if not codex:
            return False, "codex not on PATH; run `codex doctor` manually"
        try:
            import subprocess
            r = subprocess.run([codex, "doctor"], capture_output=True, text=True,
                               timeout=20)
            out = (r.stdout or "") + (r.stderr or "")
            if "could not be loaded" in out.lower() or "invalid data" in out.lower():
                return False, "config failed to load — run `codex doctor`"
            if _PROVIDER_ID in out and "responses" in out.lower():
                return True, "doctor shows the atlas provider + responses wire api"
            return False, "run `codex doctor` to confirm routing"
        except Exception as e:
            return False, f"verification error: {e}"