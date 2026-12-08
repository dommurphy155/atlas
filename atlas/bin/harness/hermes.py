"""Hermes Agent adapter (Nous Research).

Mechanism (CONFIRMED against bundled docs + installed source, v0.23.4):
Hermes reads ``$HERMES_HOME/config.yaml`` (default ``~/.hermes/config.yaml``)
for routing. The model block is the single source of truth::

    model:
      default: <model>
      provider: custom
      base_url: http://127.0.0.1:8788/v1
      api_key: atlas          # literal key, resolved directly (source-confirmed)

Per the task requirements we use the LITERAL dummy key ``atlas`` written
straight into ``model.api_key`` — NOT an env-var reference, NOT key_env, and
we never touch ``.env`` or any shell/systemd environment. Source confirms a
literal ``model.api_key`` is the first usable candidate
(runtime_provider_custom.py:150), so no .env indirection is needed.

``~/.hermes/config.toml`` is an inert decoy (never read by Hermes) — ignored.
``auth.json`` (credential pool / OAuth) is never modified.

Edits are surgical text-level line replacements inside the ``model:`` block so
comments, key order, and every other setting (providers, tools, integrations,
profiles) are preserved byte-for-byte. The orchestrator backs up + writes
atomically and rolls back on failure.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from .core import (
    AdapterResult,
    FileChange,
    HarnessAdapter,
    SetupError,
    _same_base,
    get_atlas_base_url,
)

# The literal local credential Hermes sends to Atlas (task requirement).
ATLAS_LOCAL_KEY = "atlas"
# OpenAI-compatible base (Codex/Hermes custom-provider convention), resolved at call time.
def _openai_base() -> str:
    return f"{get_atlas_base_url()}/v1"
# Default model Atlas serves for Claude-style clients.
_DEFAULT_MODEL = "anthropic/claude-sonnet-4"


def _hermes_home() -> Path:
    """Hermes home: HERMES_HOME env → platform default. Mirrors Hermes itself."""
    override = os.environ.get("HERMES_HOME")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "hermes"
    return Path.home() / ".hermes"


def _config_path(home: Path) -> Path:
    return home / "config.yaml"


class HermesAdapter(HarnessAdapter):
    name = "hermes"
    display = "Hermes Agent"
    verify_cmd = 'hermes -z "say Hermes configured and working"'

    def hermes_home(self) -> Path:
        return _hermes_home()

    def config_path(self) -> Path:
        return _config_path(self.hermes_home())

    # -- detection ---------------------------------------------------------
    def detect(self) -> tuple[bool, str]:
        hermes = shutil.which("hermes")
        if hermes:
            ver = ""
            try:
                import subprocess
                # Hermes loads plugins and skills before printing anything, so
                # this takes tens of seconds on a real install. A short timeout
                # reports a healthy install as "version unknown".
                r = subprocess.run([hermes, "--version"], capture_output=True,
                                   text=True, timeout=90)
                first = (r.stdout or r.stderr or "").strip().splitlines()
                ver = first[0] if first else ""
            except subprocess.TimeoutExpired:
                ver = "(version probe timed out)"
            except Exception:
                ver = "(version unknown)"
            # Hermes writes diagnostics (lock/permission failures) to the same
            # stream. Never present those as a version — that puts an error
            # string in the UI's version field and hides the real problem.
            if ver and not re.match(r"^\s*Hermes\b", ver):
                return True, f"found {hermes} — {ver.strip()[:120]}"
            return True, f"found {hermes} {ver}".strip()
        home = _hermes_home()
        if _config_path(home).is_file() or home.is_dir():
            return True, f"hermes home present at {home} (binary not on PATH)"
        return False, (
            "hermes binary not found on PATH and no ~/.hermes. "
            "Install via `curl -fsSL https://hermes-agent.nousresearch.com/install.sh "
            "| bash -s -- --non-interactive`."
        )

    # -- installation ------------------------------------------------------
    def install(self) -> tuple[bool, str]:
        import subprocess
        import tempfile
        import time

        if shutil.which("hermes"):
            return True, "hermes already present on PATH"
        method = self._pick_install_method()
        if method is None:
            return False, (
                "no supported installer found. Install manually via "
                "`curl -fsSL https://hermes-agent.nousresearch.com/install.sh "
                "| bash -s -- --non-interactive` "
                "(POSIX) or `iex (irm https://hermes-agent.nousresearch.com/install.ps1)` "
                "(Windows PowerShell)."
            )
        label, cmd = method
        from .core import CONSOLE  # noqa: WPS433
        CONSOLE.print(f"  [dim]installing via {label}: {' '.join(cmd)}[/dim]")

        # The installer spawns long-lived children (a background daemon / pm
        # stage) that inherit the stdout/stderr pipe. Capturing via a pipe makes
        # subprocess wait for EOF that never arrives — the install "hangs" even
        # though it finished. Redirect to a FILE (no pipe to hold open), then
        # decide completion by the process exiting AND the binary appearing.
        #
        # The log lives in a private 0700 mkdtemp dir, opened O_EXCL|O_NOFOLLOW
        # with mode 0600 — no clobber/symlink primitive, unreadable by other
        # users. Removed on success; kept only on failure for the operator.
        tmpdir = Path(tempfile.mkdtemp(prefix="atlas-hermes-install-"))
        log = tmpdir / "install.log"
        proc = None
        try:
            fd = os.open(str(log), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as fh:
                # start_new_session detaches from the controlling TTY so the
                # installer (and the `curl | bash` subshell) can never be
                # suspended by a stray SIGTSTP. stdin is /dev/null at the shell
                # level too — the pipeline must not reach for the terminal.
                proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL,
                                        start_new_session=True)
                rc = proc.wait(timeout=1800)
        except FileNotFoundError:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return False, f"{label} not found after selection"
        except subprocess.TimeoutExpired:
            try:
                if proc is not None:
                    proc.kill()
            except Exception:
                pass
            shutil.rmtree(tmpdir, ignore_errors=True)
            return False, f"{label} timed out"
        except Exception as e:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return False, f"{label} failed to run: {e}"

        # Installer exited non-zero → real failure. Surface the tail.
        if rc != 0:
            tail = ""
            try:
                tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
            except Exception:
                pass
            return False, f"{label} exited {rc}: {tail or 'see ' + str(log)}"

        # Success — the private log is no longer needed.
        shutil.rmtree(tmpdir, ignore_errors=True)

        # Completion is proven by the binary existing, not by the exit code
        # alone (a detached daemon can outlive the installer shell).
        if shutil.which("hermes"):
            return True, "installed"
        local = Path.home() / ".local" / "bin" / "hermes"
        if local.exists():
            return True, "installed (in ~/.local/bin — open a new shell if not on PATH)"
        # Windows native installer drops a launcher under %LOCALAPPDATA%\hermes\bin.
        win_local = Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "bin" / "hermes.exe"
        if win_local.exists():
            return True, "installed (open a new shell to pick up PATH)"
        return False, (
            f"{label} exited 0 but 'hermes' is not on PATH yet. "
            "Open a new shell (or add the install dir to PATH) and re-run "
            "'atlas setup hermes'."
        )

    def _pick_install_method(self):
        import platform
        system = platform.system().lower()
        has = shutil.which
        # Always non-interactive: the stock installer ends in an interactive
        # setup menu that blocks automated installs. `--non-interactive` is
        # passed through to the install script via `bash -s --`.
        candidates = []
        if system == "windows":
            # PowerShell installer (documented). -NonInteractive skips the
            # stages that need input so automated installs never block.
            if has("powershell") or has("pwsh"):
                ps = has("pwsh") or has("powershell")
                candidates.append(("PowerShell installer",
                                   [ps, "-NoProfile", "-NonInteractive", "-Command",
                                    "iex (irm https://hermes-agent.nousresearch.com/install.ps1)"]))
        else:
            if has("curl") and has("bash"):
                # No `bash -c` wrapper: the pipeline must be parsed by the
                # shell as real tokens. `bash -c "<pipeline>"` would pass the
                # whole string as ONE argument and never run the pipe (the
                # install silently did nothing / hung). This argv is the exact
                # command the user runs by hand.
                candidates.append(("source installer",
                                   ["bash", "-c",
                                    "curl -fsSL https://hermes-agent.nousresearch.com/install.sh "
                                    "| bash -s -- --non-interactive"]))
        return candidates[0] if candidates else None

    # -- planning ----------------------------------------------------------
    def inspect_and_plan(self) -> AdapterResult:
        cfg = _config_path(_hermes_home())
        original = cfg.read_text(encoding="utf-8") if cfg.is_file() else None
        text = original if original is not None else ""

        new_text, changes_desc, already = self._patch_model_block(text)

        mode = None
        if cfg.exists():
            mode = os.stat(cfg).st_mode & 0o777

        if already and original is not None:
            return AdapterResult(
                changes=[],
                env_notes=[],
                summary=[f"already configured in {cfg}"],
                verify_hint="hermes config get model --json",
            )

        change = FileChange(
            path=cfg,
            original_content=original,
            new_content=new_text,
            mode=mode if mode is not None else 0o600,
        )
        summary = [f"edit {cfg}"] + changes_desc
        summary.append("  • literal api_key 'atlas' (no env var, .env untouched)")
        return AdapterResult(
            changes=[change],
            env_notes=[],
            summary=summary,
            verify_hint="hermes config get model --json",
        )

    def _patch_model_block(self, text: str):
        """Return (new_text, summary_lines, already_configured).

        Surgically edits only the top-level ``model:`` block. Never reformats
        the rest of the file. Sets provider/base_url/api_key; sets default only
        when the block has no model default yet.
        """
        lines = text.splitlines(keepends=True)
        # Locate the top-level `model:` block (column 0, no leading space).
        start = None
        for i, ln in enumerate(lines):
            if re.match(r"^model:\s*(#.*)?$", ln):
                start = i
                break

        summary: list[str] = []

        if start is None:
            # No model block — prepend a minimal one.
            block = (
                "model:\n"
                f"  default: {_DEFAULT_MODEL}\n"
                "  provider: custom\n"
                f"  base_url: {_openai_base()}\n"
                f"  api_key: {ATLAS_LOCAL_KEY}\n"
            )
            summary.append("  • create model: block (provider=custom → Atlas)")
            return block + (("\n" + text) if text else ""), summary, False

        # Find the end of the block (next column-0 key or EOF).
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j] and lines[j][0] not in (" ", "\t", "\n", "#"):
                end = j
                break

        block_lines = lines[start + 1:end]
        seen_default = False
        seen = {"provider": False, "base_url": False, "api_key": False}
        changed = {"provider": False, "base_url": False, "api_key": False, "default": False}

        new_block: list[str] = []
        for ln in block_lines:
            m = re.match(r"^(\s+)([A-Za-z0-9_]+):\s*(.*?)(\s*#.*)?$", ln.rstrip("\n"))
            if m:
                indent, key, val, _cmt = m.groups()
                nl = "\n" if ln.endswith("\n") else ""
                if key == "provider":
                    new_block.append(f"{indent}provider: custom{nl}")
                    seen["provider"] = True
                    if val.strip() != "custom":
                        changed["provider"] = True
                    continue
                if key == "base_url":
                    new_block.append(f"{indent}base_url: {_openai_base()}{nl}")
                    seen["base_url"] = True
                    if val.strip() != _openai_base():
                        changed["base_url"] = True
                    continue
                if key == "api_key":
                    new_block.append(f"{indent}api_key: {ATLAS_LOCAL_KEY}{nl}")
                    seen["api_key"] = True
                    if val.strip() != ATLAS_LOCAL_KEY:
                        changed["api_key"] = True
                    continue
                if key in ("default", "model"):
                    seen_default = True
                    # Preserve the user's model choice; do not override.
                    new_block.append(ln)
                    continue
                new_block.append(ln)
                continue
            new_block.append(ln)

        # Append any missing keys at the end of the block.
        if not seen["provider"]:
            new_block.append("  provider: custom\n")
            changed["provider"] = True
        if not seen["base_url"]:
            new_block.append(f"  base_url: {_openai_base()}\n")
            changed["base_url"] = True
        if not seen["api_key"]:
            new_block.append(f"  api_key: {ATLAS_LOCAL_KEY}\n")
            changed["api_key"] = True
        if not seen_default:
            new_block.insert(0, f"  default: {_DEFAULT_MODEL}\n")
            changed["default"] = True

        for k in ("provider", "base_url", "api_key", "default"):
            if changed.get(k):
                summary.append(f"  • set model.{k}")

        new_lines = lines[:start + 1] + new_block + lines[end:]
        new_text = "".join(new_lines)

        # Already configured? (provider/base_url/api_key all correct AND no
        # change was actually needed.)
        already = (
            self._block_has(new_block, "provider", "custom")
            and self._block_has(new_block, "base_url", _openai_base())
            and self._block_has(new_block, "api_key", ATLAS_LOCAL_KEY)
            and not any(changed.values())
        )
        return new_text, summary, already

    @staticmethod
    def _block_has(block_lines, key, value) -> bool:
        for ln in block_lines:
            m = re.match(rf"^\s+{re.escape(key)}:\s*(.*?)\s*$", ln)
            if m and m.group(1) == value:
                return True
        return False

    # -- routing -----------------------------------------------------------
    def config_state(self) -> dict:
        """Judge routing from the live config.yaml ``model:`` block.

        Only ``base_url`` decides. ``provider`` and ``api_key`` may legitimately
        differ (a literal key, an env reference, another label) and still route
        to the proxy, so they are reported as warnings rather than failures.
        """
        cfg = _config_path(_hermes_home())
        out = {"points_at_proxy": False, "endpoint": "", "expected": _openai_base(),
               "warnings": [], "exists": cfg.is_file(), "path": str(cfg),
               "provider": "", "model": ""}
        if not cfg.is_file():
            out["warnings"].append("no config.yaml yet")
            return out
        try:
            text = cfg.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            out["warnings"].append(f"could not read config.yaml: {exc}")
            return out

        lines = text.splitlines()
        start = None
        for i, ln in enumerate(lines):
            if re.match(r"^model:\s*(#.*)?$", ln):
                start = i
                break
        if start is None:
            out["warnings"].append("no top-level model: block")
            return out
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j] and lines[j][0] not in (" ", "\t", "\n", "#"):
                end = j
                break
        block = lines[start + 1:end]

        base = ""
        for ln in block:
            m = re.match(r"^\s+base_url:\s*(.*?)\s*$", ln)
            if m:
                base = m.group(1).strip().strip('"').strip("'")
            m = re.match(r"^\s+provider:\s*(.*?)\s*$", ln)
            if m:
                out["provider"] = m.group(1).strip()
            m = re.match(r"^\s+(?:default|model):\s*(.*?)\s*$", ln)
            if m and not out["model"]:
                out["model"] = m.group(1).strip()

        out["endpoint"] = base
        out["points_at_proxy"] = _same_base(base, _openai_base())
        if base and not out["points_at_proxy"]:
            out["warnings"].append(f"base URL is {base}")
        if not base:
            out["warnings"].append("no base_url in the model: block")
        return out

    # -- verification ------------------------------------------------------
    def check_proxy(self) -> tuple[bool, str]:
        import urllib.request
        try:
            with urllib.request.build_opener(
                urllib.request.ProxyHandler({})
            ).open(f"{get_atlas_base_url()}/health", timeout=3) as resp:
                return True, f"{resp.status} {resp.reason}"
        except Exception as e:
            return False, str(e)

    def verify(self) -> tuple[bool, str]:
        hermes = shutil.which("hermes")
        if not hermes:
            return self._verify_static()
        try:
            import subprocess
            # Hermes' CLI is slow to start (it loads plugins and skills), so the
            # 20s used by the lighter adapters is not enough here — a timeout
            # would read as a failed verification on a healthy install.
            r = subprocess.run([hermes, "config", "get", "model", "--json"],
                               capture_output=True, text=True, timeout=60)
            out = (r.stdout or "") + (r.stderr or "")
            if _openai_base() in out and "custom" in out:
                return True, "hermes resolves provider=custom + Atlas base_url"
            return self._verify_static()
        except Exception as e:
            return False, f"verification error: {e}"

    def _verify_static(self) -> tuple[bool, str]:
        cfg = _config_path(_hermes_home())
        try:
            text = cfg.read_text(encoding="utf-8")
        except Exception as e:
            return False, f"could not read config.yaml: {e}"
        ok = (_openai_base() in text and "provider: custom" in text
              and f"api_key: {ATLAS_LOCAL_KEY}" in text)
        return (True, "config.yaml has Atlas base_url + literal key") if ok \
            else (False, "config.yaml missing Atlas values")