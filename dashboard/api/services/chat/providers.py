"""Provider adapters — one per agent CLI, behind a single Atlas event model.

Each adapter owns exactly two things: how to invoke its CLI for one turn, and
how to read that CLI's native output. Everything else (process supervision,
persistence, fan-out, cancellation) lives in :mod:`runtime` and is provider
agnostic.

Design rules
------------
* **Provider-native.** The CLI's own machine interface is used as-is
  (``claude --output-format stream-json``, ``codex app-server`` JSON-RPC (``codex exec --json`` fallback),
  ``hermes acp`` JSON-RPC (``hermes chat -q`` fallback)). Nothing here
  reconstructs an agent
  loop.
* **Nothing is lost.** Every provider event becomes at least one
  :class:`Event`; unknown lines become ``raw`` events (logged, not rendered)
  rather than being dropped or dumped into the transcript.
* **Text is text.** Only assistant-authored prose becomes ``text_delta``.
  Tool calls, tool results, system notices and transport envelopes never do.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _extra_paths() -> list[str]:
    """Per-user binary directories worth searching, per platform.

    ``~/.local/bin`` is a Linux convention; macOS Homebrew and Windows npm
    global installs put CLIs elsewhere. Missing a directory only costs a slower
    lookup, so this stays a best-effort list rather than a config surface.
    """
    home = os.path.expanduser("~")
    paths = [os.path.join(home, ".local", "bin"),
             os.path.join(home, ".opencode", "bin"),
             os.path.join(home, ".bun", "bin"),
             os.path.join(home, ".npm-global", "bin"),
             # Hermes' installer clones into ~/.hermes/hermes-agent and
             # the runnable entry point lives in its venv; the
             # ~/.local/bin shim is not always published (gibliz:
             # dashboard reported "Hermes binary not found" while the
             # venv binary existed). Search the real locations too.
             os.path.join(home, ".hermes", "hermes-agent", "venv", "bin"),
             os.path.join(home, ".hermes", "bin"),
             os.path.join(home, "bin"),
             os.path.join(home, ".cargo", "bin")]
    if os.name == "posix":
        # System-wide installs (root Hermes shim lives here) — a user
        # systemd unit's PATH often omits /usr/local/bin.
        paths += ["/usr/local/bin", "/usr/local/lib/hermes-agent/.hermes/bin"]
    if sys.platform == "darwin":
        paths += ["/opt/homebrew/bin"]
    elif os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            paths.append(os.path.join(appdata, "npm"))
    return paths


# Binaries installed to a per-user prefix may not be on this process's PATH.
_EXTRA_PATHS = _extra_paths()

# Environment variables that must never reach an agent process: Atlas's own
# secrets, and the provider credentials the dashboard itself authenticates with.
_STRIPPED_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "DASHBOARD_AUDIT_HMAC_KEY",
    "DASHBOARD_TOTP_KEY",
    "ATLAS_PROXY_KEY",
    "ATLAS_API_KEY",
    "OPENROUTER_API_KEY",
    "NVIDIA_API_KEY",
    "NV_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
)

# A single stdout line longer than this is truncated for storage; the stream
# itself is never truncated.
MAX_TEXT_CHUNK = 64 * 1024

# Atlas dummy key (mirrors harness/core.ATLAS_DUMMY_KEY): the value Codex
# sends to the Atlas proxy, which ignores it. It is NOT a credential.
ATLAS_DUMMY_KEY = "sk-or-v1-atlas-dummy-key"


def codex_env_key_name() -> str:
    """Name of the env var the active Codex provider demands, or "".

    Reads $CODEX_HOME/config.toml (default ~/.codex/config.toml) STRUCTURE
    only: the top-level `model_provider` id and that provider table's
    `env_key` name. Never reads values beyond the variable NAME.
    A provider without env_key authenticates from auth.json instead.
    """
    try:
        codex_home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        cfg = Path(codex_home).expanduser() / "config.toml"
        if not cfg.is_file():
            return ""
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    import re as _re
    m = _re.search(r'^\s*model_provider\s*=\s*"([^"]+)"', text, _re.M)
    if not m:
        return ""
    pid = m.group(1)
    tbl = _re.search(
        r'(?ms)^\s*\[model_providers\.' + _re.escape(pid) + r'\]\s*$'
        r'(.*?)(?=^\s*\[|\Z)', text)
    if not tbl:
        return ""
    ek = _re.search(r'^\s*env_key\s*=\s*"([^"]+)"', tbl.group(1), _re.M)
    return ek.group(1).strip() if ek else ""


def codex_auth_source() -> str:
    """How the dashboard's Codex launch will authenticate (for preflight UI):
    "env_key+dummy" | "env-var" | "auth.json" | "proxy-provider" | "unknown"."""
    key_name = codex_env_key_name()
    if key_name:
        return "env-var" if os.environ.get(key_name) else "env_key+dummy"
    try:
        codex_home = Path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")).expanduser()
        if (codex_home / "auth.json").is_file():
            return "auth.json"
    except OSError:
        pass
    return "no auth found (no env_key, no auth.json)"


def which(name: str) -> str | None:
    p = shutil.which(name)
    if p:
        return p
    # Fresh each call: _EXTRA_PATHS froze HOME at import time, which
    # is wrong if the service env's HOME differs from the install
    # user's home at spawn time.
    for d in _extra_paths():
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def is_root() -> bool:
    """True when the dashboard runs with administrator/root privileges.

    Cross-platform on purpose: this ships to Windows, macOS and Linux, and
    ``os.geteuid`` does not exist on Windows. Only used to decide whether an
    agent CLI needs its root escape hatch — never for authorisation.
    """
    if hasattr(os, "geteuid"):
        return os.geteuid() == 0
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
        return bool(windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001 — non-Windows or no shell32
        return False


def agent_workspace() -> str:
    """Where an agent starts, and the one tree it can always write to.

    The dashboard runs under systemd hardening (``ProtectHome=read-only``), and
    every agent child inherits that — so an agent whose cwd is a read-only path
    fails every write with EROFS. Point this at a directory the unit declares
    writable and agents work; point it at ``/`` only if you have deliberately
    relaxed the unit.

    Override with ``ATLAS_AGENT_WORKSPACE``; defaults to ``~/agent-workspace``.
    """
    env = os.environ.get("ATLAS_AGENT_WORKSPACE", "").strip()
    if env:
        return os.path.expanduser(env)
    return os.path.join(os.path.expanduser("~"), "agent-workspace")


def permission_mode(session_mode: str = "") -> str:
    """Effective permission mode: ``ask`` | ``approve_for_me`` | ``full``.

    A per-session mode wins; an empty/legacy one falls back to the
    operator's global default (approve_for_me unless they set
    otherwise — full is never the shipped default). Legacy global
    values (workspace/readonly) normalise to ``ask``.
    """
    try:
        from . import store

        if (session_mode or "").strip():
            return store.normalize_permission_mode(
                session_mode, store.default_permission_mode())
        return store.default_permission_mode()
    except Exception:  # noqa: BLE001 — settings unavailable at import time
        return "approve_for_me"


def _mode(turn: "Turn") -> str:
    """Normalised mode for one turn (tolerates legacy return values)."""
    try:
        from . import store

        return store.normalize_permission_mode(
            permission_mode(turn.permission_mode))
    except Exception:  # noqa: BLE001
        return "approve_for_me"


def child_env(agent: str = "", mode: str = "", effort: str = "",
              model: str = "", cwd: str = "") -> dict[str, str]:
    """Environment for agent processes.

    Agents need a realistic environment (USER, TMPDIR, XDG_*, TZ, …) — a
    skeletal env made Codex refuse to run. We inherit the dashboard's env (same
    trusted, authenticated admin user) but strip every Atlas secret, so an
    agent turn (or a tool it runs) cannot read the keys that protect this
    dashboard.
    """
    env = dict(os.environ)
    # PWD must name the folder the agent actually spawns in. Inheriting
    # the dashboard's PWD (stale if it was launched from a shell) tells
    # the model/tools a different folder than the process cwd. Unknown
    # cwd: drop it — shells derive PWD from the real directory.
    if cwd:
        env["PWD"] = cwd
    else:
        env.pop("PWD", None)
    path = env.get("PATH", "")
    for d in _extra_paths():
        if d not in path:
            path = d + os.pathsep + path
    env["PATH"] = path
    env["TERM"] = "xterm-256color"
    # Bracketed IPv6 entries in no_proxy ("[::1]") crash httpx-based
    # clients (Hermes: "Invalid port: ':1]'") before they ever reach
    # the proxy. Drop bracketed entries, keep the rest verbatim.
    for key in ("no_proxy", "NO_PROXY"):
        if env.get(key):
            kept = [e for e in env[key].split(",")
                    if e.strip() and "[" not in e and "]" not in e]
            if kept:
                env[key] = ",".join(kept)
            else:
                env.pop(key, None)
    if (agent or "").lower() == "hermes":
        # Per-mode HERMES_HOME overlay: approvals.mode is config-only
        # (no CLI flag), so ask/smart need distinct config.yaml files
        # while sessions/state stay shared via symlinks. A native
        # Nous lane gets its own overlay whose config points at the
        # portal instead of Atlas — the operator's real config (and
        # Atlas routing for every other chat) is never rewritten.
        from . import native_models
        native = native_models.parse_native(model)
        home = ensure_hermes_home(
            mode or permission_mode(), effort,
            native_model=native[1] if native and native[0] == "nous" else "")
        if home:
            env["HERMES_HOME"] = home
    env["CODEX_NON_INTERACTIVE"] = "1"
    # Claude refuses --dangerously-skip-permissions as root/sudo. IS_SANDBOX is
    # its documented escape hatch for a box you already control. Set it ONLY
    # when actually privileged: on a normal Windows/macOS/Linux user account the
    # flag is accepted on its own, and blanket-setting this would tell every
    # agent on every machine that it is in a sandbox when it is not.
    if is_root():
        env["IS_SANDBOX"] = "1"
    # Atlas's own secrets must never be readable from inside an agent turn.
    # Codex auth (complaint B root cause): a custom provider with `env_key`
    # reads its key ONLY from that env var and ignores auth.json. The
    # dashboard runs as a systemd service whose environment is NOT the
    # operator's interactive shell, so the variable is routinely absent and
    # Codex failed with "Missing environment variable" even though the CLI
    # (same config, operator shell with the var exported, or auth.json)
    # worked. Fix: for Codex only, when the active provider declares an
    # env_key and the service env does not already provide a non-empty
    # value, supply the Atlas dummy key (the value the proxy expects and
    # ignores; identical to the installer's own wiring). A real operator
    # value already in the environment always wins and is never printed.
    # Every other agent still gets OPENAI_API_KEY stripped.
    for k in _STRIPPED_ENV:
        env.pop(k, None)
    # Belt-and-braces: any other secret-shaped var in the service env is a
    # deployment secret until proven otherwise - agents get none. Covers
    # *_PASSWORD/*_KEY (not just *_API_KEY), credential/DSN/connection
    # strings, and cookie/session vars. *_URL is deliberately NOT stripped
    # wholesale: ANTHROPIC_BASE_URL etc. point agents at the Atlas proxy.
    _suffixes = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_PASSWD",
                 "_KEY", "_CREDENTIAL", "_CREDENTIALS", "_DSN",
                 "_CONNECTION_STRING", "_COOKIE", "_SESSION",
                 "_SESSION_ID", "_SESSION_TOKEN", "_AUTH")
    _exact = {"DATABASE_URL", "REDIS_URL", "MONGODB_URI", "MONGO_URL",
              "AMQP_URL", "COOKIE", "SESSION_COOKIE", "ATLAS_SESSION"}
    for k in [k for k in env
              if k in _exact or k.endswith(_suffixes)
              or "COOKIE" in k or k.endswith("_DATABASE_URL")]:
        env.pop(k, None)
    if (agent or "").lower() == "codex":
        # Dashboard Codex ALWAYS runs against the Atlas proxy provider, so
        # the env_key slot (when the config declares one) gets the dummy -
        # never the operator's real key, even if the service env carries
        # one. (Earlier code preserved a real value: a prompt-injected tool
        # call could then read it. Evaluator-confirmed.)
        key_name = codex_env_key_name()
        if key_name:
            env[key_name] = ATLAS_DUMMY_KEY
        else:
            env.pop("OPENAI_API_KEY", None)
    else:
        env.pop("OPENAI_API_KEY", None)
    if (agent or "").lower() == "opencode":
        # Per-turn inline config (merged over the user's opencode.json):
        # guarantees the atlas provider + the exact selected model exist
        # even if `atlas setup opencode` was never run or the model was
        # picked in the dashboard after setup. No secrets: dummy key.
        try:
            from ...config import PROXY_BASE
            base = PROXY_BASE.rstrip("/") + "/v1"
        except Exception:  # noqa: BLE001
            base = "http://127.0.0.1:8788/v1"
        # Free models must stay enabled for native lanes; never let a
        # service env switch them off under the user.
        env.pop("OPENCODE_DISABLE_FREE_MODELS", None)
        mid = (model or "").strip()
        if mid.startswith("native:"):
            mid = ""  # native lane: atlas provider present, no model pinned
        if mid.startswith("atlas/"):
            mid = mid[len("atlas/"):]
        models = {mid: {"name": mid}} if mid else {}
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps({
            "provider": {"atlas": {
                "npm": "@ai-sdk/openai-compatible", "name": "Atlas",
                "options": {"baseURL": base, "apiKey": ATLAS_DUMMY_KEY},
                "models": models}}})
    return env


# ---------------------------------------------------------------------------
# Hermes per-mode home overlay
# ---------------------------------------------------------------------------
def ensure_hermes_home(mode: str, effort: str = "",
                       native_model: str = "") -> str:
    """A HERMES_HOME whose config.yaml carries this mode's approvals.

    Hermes has no flag for approvals.mode (manual|smart|off) and no
    config-path env var — config always comes from $HERMES_HOME. So
    each mode gets an overlay directory: every entry of the real
    ~/.hermes symlinked in (sessions, state.db, .env, skills — resume
    and history stay shared across modes) except config.yaml, which is
    a copy of the operator's config plus the approvals block and
    display.show_reasoning=false (the -Q plain-text output otherwise
    embeds a reasoning box in the transcript). Refreshed when the real
    config changes. Returns "" on any failure (caller keeps the real
    home; --yolo still covers full mode there).
    """
    try:
        from . import store

        mode = store.normalize_permission_mode(mode)
        approvals = {"ask": "manual", "approve_for_me": "smart",
                     "full": "off"}[mode]
        real = Path(os.environ.get("HERMES_HOME")
                    or Path.home() / ".hermes").expanduser()
        if not real.is_dir():
            return ""
        # Overlay lives beside the dashboard data when known, else in
        # the agent workspace tree. Never inside the repo checkout.
        base = os.environ.get("DASHBOARD_DATA_DIR", "").strip()
        root = (Path(base) if base
                else Path(agent_workspace()).parent / ".atlas-dashboard")
        suffix = ("-" + effort if effort else "") + ("-nous" if native_model else "")
        overlay = root / "hermes-homes" / (mode + suffix)
        overlay.mkdir(parents=True, exist_ok=True)
        for entry in real.iterdir():
            if entry.name == "config.yaml":
                continue
            link = overlay / entry.name
            if link.is_symlink():
                if os.readlink(link) == str(entry):
                    continue
                link.unlink()
            elif link.exists():
                continue  # a real file Hermes created here; leave it
            try:
                link.symlink_to(entry, target_is_directory=entry.is_dir())
            except OSError:
                pass
        src = real / "config.yaml"
        dst = overlay / "config.yaml"
        stamp = overlay / ".atlas-config-stamp"
        sig = ""
        if src.is_file():
            st = src.stat()
            sig = f"{st.st_mtime_ns}:{st.st_size}:{approvals}:{effort}:{native_model}"
        if not dst.is_file() or not stamp.is_file() \
                or stamp.read_text(errors="replace").strip() != sig:
            text = src.read_text(encoding="utf-8", errors="replace") \
                if src.is_file() else ""
            # Merge, never clobber: the operator's approvals.deny rules
            # and display settings survive; only mode/timeout and
            # show_reasoning are ours. (Appending duplicate top-level
            # keys would silently drop their deny list.)
            try:
                import yaml

                cfg = yaml.safe_load(text) or {}
                if not isinstance(cfg, dict):
                    cfg = {}
                block = cfg.get("approvals")
                if not isinstance(block, dict):
                    block = {}
                block["mode"] = approvals
                block.setdefault("timeout", 30)
                cfg["approvals"] = block
                disp = cfg.get("display")
                if not isinstance(disp, dict):
                    disp = {}
                disp["show_reasoning"] = False
                cfg["display"] = disp
                if native_model:
                    # Native Nous lane: portal provider + the picked
                    # :free model, in the overlay only. auth.json is
                    # symlinked from the real home, so the portal
                    # sign-in coexists with Atlas routing.
                    model_cfg = cfg.get("model")
                    if not isinstance(model_cfg, dict):
                        model_cfg = {}
                    model_cfg["provider"] = "nous"
                    model_cfg["default"] = native_model
                    for k in ("base_url", "api_key"):
                        model_cfg.pop(k, None)
                    cfg["model"] = model_cfg
                if effort in ("low", "medium", "high", "xhigh", "max"):
                    agent_cfg = cfg.get("agent")
                    if not isinstance(agent_cfg, dict):
                        agent_cfg = {}
                    agent_cfg["reasoning_effort"] = effort
                    cfg["agent"] = agent_cfg
                text = yaml.safe_dump(cfg, sort_keys=False)
            except Exception:  # noqa: BLE001 — fall back to append
                if text and not text.endswith("\n"):
                    text += "\n"
                text += (f"approvals:\n  mode: {approvals}\n"
                         "  timeout: 30\n"
                         "display:\n  show_reasoning: false\n")
            dst.write_text(text, encoding="utf-8")
            try:
                dst.chmod(0o600)  # may carry the operator's api_key
            except OSError:
                pass
            stamp.write_text(sig, encoding="utf-8")
        return str(overlay)
    except Exception:  # noqa: BLE001 — overlay is best-effort
        return ""


# ---------------------------------------------------------------------------
# Event model
# ---------------------------------------------------------------------------
@dataclass
class Event:
    """One normalised provider event.

    ``kind`` is one of: ``text_delta``, ``text``, ``tool_use``, ``tool_result``,
    ``status``, ``error``, ``raw``, ``done``, ``approval_request``,
    ``server_request``. ``text``/``meta`` carry the
    display payload; ``name``/``status`` describe activity.
    """

    kind: str
    text: str = ""
    name: str = ""
    status: str = ""
    meta: str = ""
    ref: str = ""          # provider session id, when the event carries one
    turn_status: str = ""  # terminal turn status: done | failed | ""


@dataclass
class Turn:
    """One prompt handed to a provider."""

    prompt: str
    model: str = ""
    ref: str = ""           # provider session id to resume, if any
    session_id: str = ""    # Atlas's own id, used as the provider id at creation
    cwd: str = ""           # working directory for the turn
    fork: bool = False
    permission_mode: str = ""  # ask | approve_for_me | full ('' = default)
    effort: str = ""  # low|medium|high|xhigh|max ('' = harness default)
    # Composer attachments resolved server-side (attachments.delivery_record):
    # [{id, kind, name, mime, path, images: [{path, mime}], note}].
    # Video arrives as extracted frame images; see attachments.py.
    attachments: list[dict[str, Any]] = field(default_factory=list)
    # Pi only: explicit session file to resume (see pi_session_file).
    session_file: str = ""


# Ref/model/session-id values land in provider argv. Anything outside a
# conservative charset (or starting with "-") is flag injection — e.g. a
# stored ref of "--dangerously-skip-permissions" or a model of
# "--mcp-config=..." — so argv builders refuse it (return None).
_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,199}$")


def _safe_arg(value: str) -> bool:
    return bool(value) and bool(_SAFE_ARG_RE.match(value))


# Prompt cap for argv-carried prompts (Codex/Hermes): Linux caps a single
# argv string at MAX_ARG_STRLEN (128KiB incl. NUL); an uncapped prompt
# failed exec outright and was visible in /proc/<pid>/cmdline. Codex
# `exec resume <id> -` stdin prompting is not documented for the resume
# form and Hermes -q has no stdin form, so argv stays, capped + guarded
# with `--` where the CLI takes a positional. Runtime enforces the cap
# before spawn; Claude already receives its prompt on stdin.
MAX_PROMPT_BYTES = 100_000


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------
class Adapter:
    name = "base"
    display = "Agent"
    executable = ""
    # True when the CLI is one-shot per invocation: stdin must be closed at
    # once, or the process waits for an EOF that never comes.
    one_shot = False
    stdin_prompt = False

    def available(self) -> str | None:
        return which(self.executable)

    def argv(self, turn: Turn) -> list[str] | None:
        """Argv for one turn. stdin is a TTY-less pipe the runtime keeps open."""
        raise NotImplementedError

    def parse(self, line: str) -> list[Event]:
        """Turn one stdout line into zero or more events."""
        raise NotImplementedError

    def new_ref(self) -> str:
        """A fresh provider session id, when the CLI accepts one up front."""
        return ""

    def resume_hint(self) -> str:
        return ""


def _json(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line or line[0] != "{":
        return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _clip(text: str) -> str:
    if len(text) <= MAX_TEXT_CHUNK:
        return text
    return text[:MAX_TEXT_CHUNK] + "\n… [truncated]"


def _blocks(content: Any) -> Iterator[dict[str, Any]]:
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                yield block


_DIFF_SIDE_CAP = 12000


def _input_summary(name: str, args: Any) -> str:
    """One-line human summary of a tool call's arguments.

    File-editing calls (Edit/Write/MultiEdit/NotebookEdit and patch-style
    tools) instead carry a compact JSON diff payload
    ``{"diff":1,"path":...,"edits":[{"old":...,"new":...}]}`` so the UI can
    render a real diff from the stored tool-call event; every other tool
    keeps the one-line summary. Sides are capped so one huge Write cannot
    blow the 64KiB event budget.
    """
    if not isinstance(args, dict):
        return ""
    path = ""
    for key in ("file_path", "path", "notebook_path"):
        v = args.get(key)
        if isinstance(v, str) and v:
            path = v
            break
    edits: list[dict[str, str]] = []
    if isinstance(args.get("old_string"), str) or isinstance(
            args.get("new_string"), str):
        edits.append({"old": str(args.get("old_string") or "")[:_DIFF_SIDE_CAP],
                      "new": str(args.get("new_string") or "")[:_DIFF_SIDE_CAP]})
    elif isinstance(args.get("edits"), list):
        for e in args["edits"][:20]:
            if isinstance(e, dict):
                edits.append({
                    "old": str(e.get("old_string") or e.get("old") or "")[:_DIFF_SIDE_CAP],
                    "new": str(e.get("new_string") or e.get("new") or "")[:_DIFF_SIDE_CAP]})
    elif isinstance(args.get("content"), str) and path:
        edits.append({"old": "", "new": args["content"][:_DIFF_SIDE_CAP]})
    elif isinstance(args.get("new_source"), str):
        edits.append({"old": str(args.get("old_source") or "")[:_DIFF_SIDE_CAP],
                      "new": args["new_source"][:_DIFF_SIDE_CAP]})
    if edits and (path or edits[0]["old"] or edits[0]["new"]):
        return json.dumps({"diff": 1, "path": path, "edits": edits})
    for key in ("file_path", "path", "command", "pattern", "query", "url"):
        v = args.get(key)
        if isinstance(v, str) and v:
            return v
    return ""


def _usage_meta(usage: Any, cost_usd: Any = None,
                cache_in_input: bool = False) -> str:
    """Normalise a provider usage block into the done-event meta JSON.

    ``input_tokens`` is the TOTAL input (cache reads/writes included);
    Claude reports cache separately from ``input_tokens`` while Codex's
    input already includes its cached subset, hence ``cache_in_input``.
    Returns "" when the provider reported nothing usable — the UI shows
    an honest dash rather than invented numbers.
    """
    if not isinstance(usage, dict):
        return ""
    def _n(*keys: str) -> int:
        for k in keys:
            v = usage.get(k)
            if isinstance(v, (int, float)) and v > 0:
                return int(v)
        return 0
    cache_read = _n("cache_read_input_tokens", "cached_input_tokens",
                    "cachedInputTokens")
    cache_write = _n("cache_creation_input_tokens")
    inp = _n("input_tokens", "prompt_tokens", "inputTokens")
    if not cache_in_input:
        inp += cache_read + cache_write
    out = _n("output_tokens", "completion_tokens", "outputTokens")
    if not inp and not out:
        return ""
    payload: dict[str, Any] = {"usage": {
        "input_tokens": inp, "output_tokens": out,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_write}}
    if isinstance(cost_usd, (int, float)) and cost_usd > 0:
        payload["cost_usd"] = float(cost_usd)
    return json.dumps(payload)


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

def claude_classifier_available() -> bool:
    """See config_service.claude_classifier_available (lazy import:
    config_service must not import the chat package)."""
    try:
        from ...services import config_service
        return bool(config_service.claude_classifier_available())
    except Exception:  # noqa: BLE001
        return os.environ.get("ATLAS_CLAUDE_AUTO_MODE", "").strip() == "1"

class ClaudeAdapter(Adapter):
    name = "claude"
    display = "Claude Code"
    executable = "claude"

    def new_ref(self) -> str:
        return str(uuid.uuid4())

    def resume_hint(self) -> str:
        return "--session-id at creation, --resume <id> to continue"

    def argv(self, turn: Turn) -> list[str] | None:
        exe = self.available()
        if not exe:
            return None
        # A persistent stream-json conversation: the runtime writes one user
        # record per turn to stdin and reads events as they arrive. This is the
        # CLI's own documented machine interface, so resume, partial deltas,
        # tool events and permission requests all come for free.
        cmd = [exe, "-p", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--replay-user-messages"]
        # Permission modes (verified live against Claude Code 2.1.347):
        #   ask            acceptEdits + stdio prompt tool: workspace
        #                  edits flow, external files / shell / web
        #                  raise can_use_tool control_requests that the
        #                  runtime surfaces as approval cards.
        #   approve_for_me acceptEdits + prompt tool, NOT Claude's
        #                  ``auto`` mode. Auto's safety classifier calls
        #                  an Opus model for every gated action; routed
        #                  through Atlas that call lands on the selected
        #                  (often free, slow) provider model, times out,
        #                  and auto mode fails CLOSED — Bash simply
        #                  stops working ("claude-opus-… is temporarily
        #                  unavailable (timed out), so auto mode cannot
        #                  determine the safety of Bash"). Approval cards
        #                  always work. Operators routing Claude to real
        #                  Anthropic can opt back into the classifier
        #                  with ATLAS_CLAUDE_AUTO_MODE=1.
        #   full           bypass everything, no prompts ever.
        mode = _mode(turn)
        if mode == "full":
            cmd.append("--dangerously-skip-permissions")
        elif mode == "approve_for_me" and claude_classifier_available():
            cmd += ["--permission-mode", "auto",
                    "--permission-prompt-tool", "stdio"]
        else:  # ask, and approve_for_me without a usable classifier
            cmd += ["--permission-mode", "acceptEdits",
                    "--permission-prompt-tool", "stdio"]
        if turn.ref:
            if not _safe_arg(turn.ref):
                return None
            cmd += ["--resume", turn.ref]
        elif turn.session_id:
            if not _safe_arg(turn.session_id):
                return None
            cmd += ["--session-id", turn.session_id]
        if turn.fork and turn.ref:
            cmd += ["--fork-session"]
        if turn.model:
            if not _safe_arg(turn.model):
                return None
            cmd += ["--model", turn.model]
        if turn.effort in ("low", "medium", "high", "xhigh", "max"):
            cmd += ["--effort", turn.effort]
        return cmd

    def parse(self, line: str) -> list[Event]:
        obj = _json(line)
        if obj is None:
            text = line.rstrip("\n")
            if not text.strip():
                return []
            # Non-JSON output on stdout is a CLI notice, never conversation.
            return [Event("raw", text=text)]
        t = obj.get("type")
        ref = obj.get("session_id") or obj.get("sessionId") or ""

        if t == "control_request":
            # Mid-turn approval ask (--permission-prompt-tool stdio).
            # The runtime owns the pending registry and answers on
            # stdin; here we only normalise. permission_suggestions
            # ride in meta for the runtime ("don't ask again") and are
            # never echoed to the client verbatim.
            req = obj.get("request") or {}
            if req.get("subtype") != "can_use_tool":
                return [Event("raw", text=line.rstrip("\n")[:2000])]
            payload = {
                "request_id": str(obj.get("request_id") or ""),
                "tool_name": str(req.get("tool_name") or "tool"),
                "display_name": str(req.get("display_name")
                                    or req.get("tool_name") or "tool"),
                "description": str(req.get("description") or ""),
                "decision_reason": str(req.get("decision_reason") or ""),
                "tool_use_id": str(req.get("tool_use_id") or ""),
                "input": req.get("input") if isinstance(
                    req.get("input"), dict) else {},
                "permission_suggestions": req.get(
                    "permission_suggestions") or [],
            }
            return [Event("approval_request", name=payload["tool_name"],
                          text=payload["request_id"],
                          meta=json.dumps(payload), ref=ref)]

        if t == "stream_event":
            inner = obj.get("event") or {}
            if inner.get("type") == "content_block_delta":
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta":
                    piece = delta.get("text") or ""
                    if piece:
                        return [Event("text_delta", text=piece, ref=ref)]
                if delta.get("type") == "thinking_delta":
                    piece = delta.get("thinking") or ""
                    if piece:
                        return [Event("thinking", text=piece, ref=ref)]
            return []

        if t == "assistant":
            out: list[Event] = []
            for block in _blocks((obj.get("message") or {}).get("content")):
                if block.get("type") == "thinking":
                    piece = block.get("thinking") or ""
                    if piece:
                        out.append(Event("thinking", text=piece, ref=ref))
                elif block.get("type") == "text":
                    piece = block.get("text") or ""
                    # A non-partial stream already emitted these deltas.
                    if piece:
                        out.append(Event("text", text=piece, ref=ref))
                elif block.get("type") == "tool_use":
                    out.append(Event("tool_use", name=block.get("name") or "tool",
                                     text=block.get("id") or "",
                                     meta=_input_summary(block.get("name") or "",
                                                         block.get("input")),
                                     ref=ref))
            return out

        if t == "user":
            # Tool results come back as user records.
            out = []
            for block in _blocks((obj.get("message") or {}).get("content")):
                if block.get("type") == "tool_result":
                    content = block.get("content")
                    if not isinstance(content, str):
                        content = json.dumps(content)[:MAX_TEXT_CHUNK] \
                            if content is not None else ""
                    out.append(Event("tool_result",
                                     text=block.get("tool_use_id") or "",
                                     status="error" if block.get("is_error")
                                     else "ok",
                                     meta=_clip(content), ref=ref))
            return out

        if t == "result":
            status = "failed" if obj.get("is_error") else "done"
            note = obj.get("result") or ""
            # The reply text already arrived as deltas; keep the summary only
            # for the transcript fallback when nothing streamed.
            return [Event("done", text=note if status == "failed" else "",
                          status=status, ref=ref,
                          meta=_usage_meta(obj.get("usage"),
                                           obj.get("total_cost_usd")))]

        if t == "system":
            sub = obj.get("subtype")
            if sub == "init":
                return [Event("status", status="active", ref=ref,
                              meta=str(obj.get("model") or ""))]
            if sub in ("api_retry", "status"):
                return [Event("status", status=obj.get("status") or "active",
                              ref=ref, meta=sub)]
            return []

        return []


# ---------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------
# Codex turns run over `codex app-server` JSON-RPC (stdio): a persistent
# process per session with initialize -> thread/start|thread/resume ->
# turn/start, streaming notifications, and REAL mid-turn approval server
# requests (item/commandExecution/requestApproval,
# item/fileChange/requestApproval, item/permissions/requestApproval, plus
# the legacy execCommandApproval/applyPatchApproval shapes). Verified live
# against codex-cli 0.164.0-alpha.9 on this VM (schema from
# `codex app-server generate-json-schema`); the same v2 methods/decisions
# are the documented app-server protocol. `codex exec --json` remains as
# the fallback transport when app-server fails to start (runtime surfaces
# that in the transcript; exec has no approval channel).
#
# Permission-mode mapping (app-server):
#   ask            approvalPolicy=untrusted + workspace-write sandbox +
#                  user reviewer: every non-trivial command / boundary
#                  crossing asks mid-turn (on-request would silently run
#                  in-workspace shell writes, which is not "ask").
#   approve_for_me approvalPolicy=on-request + workspace-write +
#                  auto_review reviewer (the --approve-for-me combo):
#                  routine in-sandbox work flows, escalations go to the
#                  auto-reviewer, which may still escalate to the user.
#   full           approvalPolicy=never + danger-full-access sandbox.
CODEX_POLICIES: dict[str, dict[str, str]] = {
    "ask": {"approvalPolicy": "untrusted", "approvalsReviewer": "user",
            "sandbox": "workspace-write"},
    "approve_for_me": {"approvalPolicy": "on-request",
                       "approvalsReviewer": "auto_review",
                       "sandbox": "workspace-write"},
    "full": {"approvalPolicy": "never", "approvalsReviewer": "user",
             "sandbox": "danger-full-access"},
}

CODEX_APPROVAL_METHODS = (
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "execCommandApproval",
    "applyPatchApproval",
)


def codex_policy(mode: str) -> dict[str, str]:
    return dict(CODEX_POLICIES.get(mode, CODEX_POLICIES["approve_for_me"]))


def codex_sandbox_policy(mode: str, cwd: str) -> dict[str, Any]:
    """turn/start sandboxPolicy object for a permission mode."""
    if codex_policy(mode)["sandbox"] == "danger-full-access":
        return {"type": "dangerFullAccess"}
    return {"type": "workspaceWrite",
            "writableRoots": [cwd] if cwd else [],
            "networkAccess": False}


def codex_thread_params(turn: "Turn", mode: str) -> dict[str, Any]:
    """thread/start params (thread/resume adds threadId)."""
    pol = codex_policy(mode)
    params: dict[str, Any] = {
        "cwd": turn.cwd or None,
        "approvalPolicy": pol["approvalPolicy"],
        "approvalsReviewer": pol["approvalsReviewer"],
        "sandbox": pol["sandbox"],
    }
    if turn.model and _safe_arg(turn.model):
        params["model"] = turn.model
    if turn.effort in ("low", "medium", "high", "xhigh", "max"):
        params["effort"] = turn.effort
    # modelProvider is deliberately NOT set: ~/.codex/config.toml already
    # points Codex at the Atlas proxy provider, and overriding it here
    # would bypass the operator's wiring.
    return {k: v for k, v in params.items() if v is not None}


def codex_turn_params(turn: "Turn", mode: str, thread_id: str) -> dict[str, Any]:
    pol = codex_policy(mode)
    # UserInput variants from the generated app-server schema (codex
    # 0.164): text | image{url} | localImage{path} | audio | localAudio.
    # Attachments are local files, so localImage with the stored path.
    inputs: list[dict[str, Any]] = [{"type": "text", "text": turn.prompt}]
    for att in turn.attachments:
        for img in att.get("images") or []:
            inputs.append({"type": "localImage", "path": img["path"]})
    params: dict[str, Any] = {
        "threadId": thread_id,
        "input": inputs,
        "cwd": turn.cwd or None,
        "approvalPolicy": pol["approvalPolicy"],
        "approvalsReviewer": pol["approvalsReviewer"],
        "sandboxPolicy": codex_sandbox_policy(mode, turn.cwd),
    }
    if turn.model and _safe_arg(turn.model):
        params["model"] = turn.model
    return {k: v for k, v in params.items() if v is not None}


def codex_approval_result(payload: dict[str, Any], decision: str) -> dict[str, Any]:
    """JSON-RPC result answering one Codex approval server request.

    decision is the dashboard enum: allow | always | deny | timeout.
    v2 methods take {decision: accept|acceptForSession|decline}; the
    legacy methods take a ReviewDecision; permissions takes the granted
    profile (empty = denied) plus a turn/session scope.
    """
    method = str(payload.get("method") or "")
    allow = decision in ("allow", "always")
    if method == "item/permissions/requestApproval":
        return {"permissions": payload.get("permissions") or {} if allow else {},
                "scope": "session" if decision == "always" else "turn"}
    if method in ("execCommandApproval", "applyPatchApproval"):
        if decision == "always":
            return {"decision": "approved_for_session"}
        if allow:
            return {"decision": "approved"}
        return {"decision": {"denied": {"rejection":
                                         "User denied this action."}}}
    if decision == "always":
        return {"decision": "acceptForSession"}
    return {"decision": "accept" if allow else "decline"}


class CodexAdapter(Adapter):
    name = "codex"
    display = "Codex"
    executable = "codex"
    # Persistent app-server process across turns (like Claude); the
    # one-shot exec argv below is only the start-failure fallback.
    one_shot = False

    def __init__(self) -> None:
        # itemId -> file-change summary, so a fileChange approval (whose
        # params carry no file list) can name the files on the card.
        self._file_changes: dict[str, str] = {}

    def resume_hint(self) -> str:
        return "codex app-server thread/resume <thread_id>"

    def app_server_argv(self, turn: Turn) -> list[str] | None:
        exe = self.available()
        if not exe:
            return None
        if turn.ref and not _safe_arg(turn.ref):
            return None
        if turn.model and not _safe_arg(turn.model):
            return None
        return [exe, "app-server", "--listen", "stdio://"]

    def argv(self, turn: Turn) -> list[str] | None:
        """Fallback transport: one-shot `codex exec --json` (no approvals)."""
        exe = self.available()
        if not exe:
            return None
        # Codex exec is one-shot per invocation: the thread id comes back
        # in thread.started and is persisted for the next turn's `resume`.
        if turn.ref and not _safe_arg(turn.ref):
            return None
        if turn.model and not _safe_arg(turn.model):
            return None
        # `--` guard only when the prompt could parse as a flag, keeping
        # the plain positional form otherwise.
        prompt_argv = (["--", turn.prompt] if turn.prompt.startswith("-")
                       else [turn.prompt])
        # -i/--image exists on both `exec` and `exec resume` (verified
        # in --help); repeat it per image/frame before the prompt.
        image_argv: list[str] = []
        for att in turn.attachments:
            for img in att.get("images") or []:
                image_argv += ["-i", img["path"]]
        if turn.ref:
            cmd = [exe, "exec", "resume", turn.ref, *image_argv, *prompt_argv]
        else:
            cmd = [exe, "exec", *image_argv, *prompt_argv]
        cmd += ["--json", "--skip-git-repo-check"]
        if turn.effort in ("low", "medium", "high", "xhigh", "max"):
            cmd += ["-c", f'model_reasoning_effort="{turn.effort}"']
        # Fallback-only mapping (exec cannot ask mid-turn):
        #   ask            workspace-write + on-request + user reviewer:
        #                  boundary crossings blocked, not prompted.
        #   approve_for_me --approve-for-me (workspace-write +
        #                  on-request + auto_review).
        #   full           bypass approvals and sandbox.
        # `exec resume` has neither --sandbox nor --approve-for-me, so
        # resumed turns carry the same policy via -c overrides.
        mode = _mode(turn)
        if mode == "full":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif turn.ref:
            reviewer = "auto_review" if mode == "approve_for_me" else "user"
            cmd += ["-c", 'sandbox_mode="workspace-write"',
                    "-c", 'approval_policy="on-request"',
                    "-c", f'approvals_reviewer="{reviewer}"']
        elif mode == "approve_for_me":
            cmd.append("--approve-for-me")
        else:  # ask
            cmd += ["--sandbox", "workspace-write",
                    "-c", 'approval_policy="on-request"',
                    "-c", 'approvals_reviewer="user"']
        if turn.model:
            cmd += ["-m", turn.model]
        return cmd

    # -- app-server JSON-RPC ------------------------------------------------
    def _approval_event(self, method: str, rpc_id: Any,
                        params: dict[str, Any]) -> Event:
        item_id = str(params.get("itemId") or params.get("callId") or "")
        approval_id = str(params.get("approvalId") or "")
        # Unique per ask (rpc ids restart at 0 per process and the UI
        # folds cards by id across the whole transcript).
        request_id = "codex:" + (approval_id or item_id
                                 or uuid.uuid4().hex)
        reason = str(params.get("reason") or "")
        if method == "item/commandExecution/requestApproval":
            tool, display = "command_execution", "Shell command"
            inp = {"command": str(params.get("command") or "")}
        elif method == "execCommandApproval":
            tool, display = "command_execution", "Shell command"
            cmd = params.get("command")
            inp = {"command": " ".join(str(c) for c in cmd)
                   if isinstance(cmd, list) else str(cmd or "")}
        elif method == "item/fileChange/requestApproval":
            tool, display = "file_change", "File change"
            detail = self._file_changes.get(item_id, "")
            if params.get("grantRoot"):
                detail = (detail + f"\nWrite access under "
                          f"{params['grantRoot']}").strip()
            inp = {"path": detail}
        elif method == "applyPatchApproval":
            tool, display = "file_change", "File change"
            changes = params.get("fileChanges") or {}
            inp = {"path": ", ".join(sorted(changes)) if isinstance(
                changes, dict) else ""}
        else:  # item/permissions/requestApproval
            tool, display = "permissions", "Extra permissions"
            inp = {"path": _clip(json.dumps(params.get("permissions") or {}))}
        payload = {
            "provider": "codex",
            "method": method,
            "rpc_id": rpc_id,
            "request_id": request_id,
            "tool_name": tool,
            "display_name": display,
            "description": "",
            "decision_reason": reason,
            "tool_use_id": item_id,
            "input": inp,
            # Non-empty = the card offers "Don't ask again"
            # (acceptForSession / approved_for_session / session scope).
            "permission_suggestions": (
                params.get("proposedExecpolicyAmendment")
                or ["acceptForSession"]),
            "permissions": params.get("permissions") or {},
        }
        return Event("approval_request", name=tool, text=request_id,
                     meta=json.dumps(payload),
                     ref=str(params.get("threadId")
                             or params.get("conversationId") or ""))

    def _item_events(self, item: dict[str, Any], completed: bool,
                     ref: str) -> list[Event]:
        kind = str(item.get("type") or "")
        item_id = str(item.get("id") or "")
        if kind == "agentMessage":
            piece = str(item.get("text") or "")
            return [Event("text", text=piece, ref=ref)] \
                if completed and piece else []
        if kind in ("userMessage", "reasoning", "plan", "hookPrompt"):
            return []
        if kind == "commandExecution":
            if not completed:
                return [Event("tool_use", name="command_execution",
                              text=item_id,
                              meta=str(item.get("command") or ""), ref=ref)]
            failed = item.get("exitCode") not in (0, None) or \
                item.get("status") in ("failed", "declined")
            return [Event("tool_result", text=item_id,
                          name="command_execution",
                          status="error" if failed else "ok",
                          meta=_clip(str(item.get("aggregatedOutput")
                                         or "")), ref=ref)]
        if kind == "fileChange":
            changes = item.get("changes") or []
            paths = [str(c.get("path") or "") for c in changes
                     if isinstance(c, dict)]
            summary = ", ".join(p for p in paths if p)
            if item_id and summary:
                if len(self._file_changes) > 200:
                    self._file_changes.clear()
                self._file_changes[item_id] = summary
            if not completed:
                return [Event("tool_use", name="file_change", text=item_id,
                              meta=summary, ref=ref)]
            failed = item.get("status") in ("failed", "declined")
            # Keep the per-file unified diffs: the UI diff viewer renders
            # them from this payload; paths alone would lose the edit.
            payload = {"changes": [
                {"path": str(c.get("path") or ""),
                 "diff": str(c.get("diff") or "")[:24000]}
                for c in changes if isinstance(c, dict)]}
            return [Event("tool_result", text=item_id, name="file_change",
                          status="error" if failed else "ok",
                          meta=_clip(json.dumps(payload))
                          if payload["changes"] else _clip(summary),
                          ref=ref)]
        # mcpToolCall / webSearch / dynamicToolCall / collab / unknown:
        # surface as generic activity, never as conversation text.
        if not completed:
            meta = _input_summary(kind, item) or str(
                item.get("tool") or item.get("query") or "")
            return [Event("tool_use", name=kind or "tool", text=item_id,
                          meta=meta, ref=ref)]
        failed = item.get("status") in ("failed", "declined") or \
            item.get("success") is False
        return [Event("tool_result", text=item_id, name=kind,
                      status="error" if failed else "ok",
                      meta=_clip(json.dumps(item)[:MAX_TEXT_CHUNK]),
                      ref=ref)]

    def _parse_rpc(self, obj: dict[str, Any]) -> list[Event]:
        method = str(obj.get("method") or "")
        params = obj.get("params") if isinstance(obj.get("params"), dict) \
            else {}
        ref = str(params.get("threadId") or "")
        if method in CODEX_APPROVAL_METHODS:
            return [self._approval_event(method, obj.get("id"), params)]
        if "id" in obj:
            # A server request we do not surface as a card (dynamic tool
            # call, user-input, elicitation, auth refresh...): the
            # runtime must still answer it or the turn hangs.
            payload = {"provider": "codex", "method": method,
                       "rpc_id": obj.get("id"), "params": params}
            return [Event("server_request", name=method,
                          meta=json.dumps(payload), ref=ref)]
        # Notifications.
        if method in ("item/reasoning/textDelta",
                      "item/reasoning/summaryTextDelta",
                      "item/plan/delta"):
            piece = str(params.get("delta") or "")
            return [Event("thinking", text=piece, ref=ref)] if piece else []
        if method == "item/agentMessage/delta":
            piece = str(params.get("delta") or "")
            return [Event("text_delta", text=piece, ref=ref)] if piece else []
        if method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            return self._item_events(item, method == "item/completed", ref) \
                if isinstance(item, dict) else []
        if method == "turn/completed":
            turn = params.get("turn") or {}
            status = str(turn.get("status") or "")
            if status == "completed":
                return [Event("done", status="done", ref=ref)]
            err = (turn.get("error") or {}).get("message") \
                if isinstance(turn.get("error"), dict) else ""
            return [Event("done", status="failed", ref=ref,
                          text=str(err or f"Codex turn {status or 'failed'}"))]
        if method == "thread/started":
            thread = params.get("thread") or {}
            return [Event("status", status="active",
                          ref=str(thread.get("id") or ref))]
        if method == "turn/started":
            return [Event("status", status="active", ref=ref)]
        if method == "error":
            err = params.get("error") or {}
            msg = str(err.get("message") or "") if isinstance(err, dict) \
                else ""
            # willRetry errors are transient; the terminal one is
            # followed by turn/completed(failed) which carries the text.
            return [Event("status", status="active", ref=ref,
                          meta=("retrying: " + msg)[:300]
                          if params.get("willRetry") else msg[:300])]
        if method in ("warning", "guardianWarning", "configWarning",
                      "deprecationNotice"):
            return [Event("raw", text=str(params.get("message")
                                          or method)[:2000], ref=ref)]
        if method.startswith("item/autoApprovalReview/"):
            return [Event("status", status="active", ref=ref,
                          meta="auto-review " + method.rsplit("/", 1)[-1])]
        if method == "model/rerouted":
            return [Event("status", status="active", ref=ref,
                          meta="model rerouted")]
        if method == "thread/tokenUsage/updated":
            # Cumulative thread usage + last-request usage; the runtime
            # turns the pair into exact per-turn usage on the done event.
            tu = params.get("tokenUsage") or {}
            if isinstance(tu, dict) and (tu.get("total") or tu.get("last")):
                return [Event("usage", ref=ref, meta=json.dumps(
                    {"total": tu.get("total") or {},
                     "last": tu.get("last") or {}}))]
            return []
        # status-changed / output deltas / resolved / etc: known chatter
        # with no transcript value.
        return []

    def parse(self, line: str) -> list[Event]:
        obj = _json(line)
        if obj is None:
            return [Event("raw", text=line.rstrip("\n"))]
        if "method" in obj:
            return self._parse_rpc(obj)
        if "id" in obj and ("result" in obj or "error" in obj):
            # Response to one of our requests. Handshake responses are
            # consumed by the runtime's rpc helper; reaching parse()
            # means turn/start: success = turn running, error = the
            # turn never started (terminal, or the read loop would
            # idle-timeout).
            if isinstance(obj.get("error"), dict):
                return [Event("done", status="failed",
                              text=str(obj["error"].get("message")
                                       or "Codex request failed"))]
            result = obj.get("result") or {}
            thread = result.get("thread") or {} \
                if isinstance(result, dict) else {}
            return [Event("status", status="active",
                          ref=str(thread.get("id") or ""))]
        # --- exec fallback shapes (codex exec --json) ---
        t = obj.get("type")
        ref = obj.get("thread_id") or ""

        if t == "thread.started":
            return [Event("status", status="active", ref=ref)]
        if t == "turn.started":
            return [Event("status", status="active", ref=ref)]
        if t == "turn.completed":
            return [Event("done", status="done", ref=ref,
                          meta=_usage_meta(obj.get("usage"),
                                           cache_in_input=True))]
        if t == "turn.failed":
            return [Event("done", status="failed", ref=ref,
                          text=str((obj.get("error") or {}).get("message") or ""))]
        if t == "error":
            return [Event("error", text=str(obj.get("message") or obj),
                          ref=ref)]
        if t == "item.started":
            item = obj.get("item") or {}
            if item.get("type") == "command_execution":
                return [Event("tool_use", name="command_execution",
                              text=item.get("id") or "",
                              meta=str(item.get("command") or ""), ref=ref)]
            return []
        if t == "item.completed":
            item = obj.get("item") or {}
            kind = item.get("type")
            if kind == "agent_message":
                piece = item.get("text") or ""
                return [Event("text", text=piece, ref=ref)] if piece else []
            if kind == "command_execution":
                return [Event("tool_result", text=item.get("id") or "",
                              status="error" if item.get("exit_code") not in (0, None)
                              else "ok",
                              meta=_clip(str(item.get("aggregated_output") or "")),
                              ref=ref)]
            if kind == "reasoning":
                piece = str(item.get("text") or "")
                return [Event("thinking", text=piece, ref=ref)] if piece else []
            if kind in ("file_change", "patch_apply", "mcp_tool_call",
                        "web_search"):
                return [Event("tool_result", text=item.get("id") or "",
                              name=kind, status="ok",
                              meta=_clip(json.dumps(item)[:MAX_TEXT_CHUNK]),
                              ref=ref)]
            return []
        return []


# ---------------------------------------------------------------------------
# Hermes
# ---------------------------------------------------------------------------
# `hermes acp` needs the optional agent-client-protocol extra; probe
# once per binary (cached) so installs without it keep the one-shot
# fallback instead of failing every turn. Keyed by path+mtime so an
# upgraded Hermes is re-probed without a dashboard restart.
_HERMES_ACP_CACHE: dict[tuple[str, int], bool] = {}


def hermes_acp_available(exe: str | None = None) -> bool:
    """True when ``hermes acp --check`` passes for this binary."""
    exe = exe or which("hermes")
    if not exe or not os.path.isfile(exe) or not os.access(exe, os.X_OK):
        return False
    try:
        key = (exe, os.stat(exe).st_mtime_ns)
    except OSError:
        return False
    if key in _HERMES_ACP_CACHE:
        return _HERMES_ACP_CACHE[key]
    ok = False
    try:
        import subprocess

        env = dict(os.environ)
        # Bracketed NO_PROXY entries crash Hermes' httpx stack.
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        proc = subprocess.run([exe, "acp", "--check"], capture_output=True,
                              text=True, timeout=20, env=env)
        ok = proc.returncode == 0 and "OK" in (proc.stdout or "")
    except Exception:  # noqa: BLE001 — probe failure = fallback transport
        ok = False
    _HERMES_ACP_CACHE[key] = ok
    return ok


_HERMES_ACP_TOOLSETS_CACHE: dict[tuple[str, int], bool] = {}


def _hermes_acp_supports_toolsets(exe: str) -> bool:
    """True when `hermes acp --help` advertises -t/--toolsets (>=0.20)."""
    try:
        key = (exe, os.stat(exe).st_mtime_ns)
    except OSError:
        return False
    if key in _HERMES_ACP_TOOLSETS_CACHE:
        return _HERMES_ACP_TOOLSETS_CACHE[key]
    ok = False
    try:
        import subprocess
        env = dict(os.environ)
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        proc = subprocess.run([exe, "acp", "--help"], capture_output=True,
                              text=True, timeout=20, env=env)
        ok = "--toolsets" in (proc.stdout or "")
    except Exception:  # noqa: BLE001
        ok = False
    _HERMES_ACP_TOOLSETS_CACHE[key] = ok
    return ok


def hermes_approval_record(payload: dict[str, Any],
                           decision: str) -> dict[str, Any]:
    """JSON-RPC result answering one Hermes ACP permission request."""
    from . import hermes_acp

    return hermes_acp.approval_record(payload, decision)


class HermesAdapter(Adapter):
    name = "hermes"
    display = "Hermes"
    executable = "hermes"
    # Persistent ACP process across turns (like Claude/Codex); the
    # one-shot `chat -q` argv below is only the no-ACP-extra fallback.
    one_shot = False

    def resume_hint(self) -> str:
        return "hermes acp session/resume <session_id>"

    def acp_argv(self, turn: Turn,
                 toolsets: list[str] | None = None) -> list[str] | None:
        exe = self.available()
        if not exe or not hermes_acp_available(exe):
            return None
        if turn.ref and not _safe_arg(turn.ref):
            return None
        if turn.model and not _safe_arg(turn.model):
            return None
        argv = [exe, "acp"]
        # Hermes >=0.20 ACP accepts -t/--toolsets (verified 1.0.4
        # --help; CLI -t restriction live-verified). Older ACP builds
        # reject unknown flags, so only pass when caller asks AND the
        # installed binary advertises it.
        if toolsets and _hermes_acp_supports_toolsets(exe):
            argv += ["-t", ",".join(toolsets)]
        return argv

    def argv(self, turn: Turn) -> list[str] | None:
        """Fallback transport: one-shot `hermes chat -q` (no approvals)."""
        exe = self.available()
        if not exe:
            return None
        # Hermes 0.19.0 (verified live): `chat -q <prompt> -Q` is the
        # non-interactive form. There is NO --format stream-json and
        # NO --in flag (the old argv passed both and Hermes exited on
        # argparse before doing anything); cwd comes from the spawn
        # cwd the runtime already sets, output is plain text, and the
        # session id arrives as a `session_id: <id>` line on stderr
        # (merged into stdout by the runtime).
        if turn.ref and not _safe_arg(turn.ref):
            return None
        if turn.model and not _safe_arg(turn.model):
            return None
        # One-shot has no image channel (ACP does): name the stored
        # files in the prompt so Hermes can open them with its tools
        # instead of silently dropping the attachment.
        prompt = turn.prompt
        if turn.attachments:
            paths = "\n".join(
                f"[Attached {a['kind']} \"{a['name']}\" saved at {a['path']}]"
                for a in turn.attachments)
            prompt = f"{prompt}\n{paths}" if prompt else paths
        # A prompt starting with "-" would parse as a flag after bare -q;
        # the -q=<prompt> form binds it as the value.
        q_argv = ([f"-q={prompt}"] if prompt.startswith("-")
                  else ["-q", prompt])
        cmd = [exe, "chat", *q_argv, "-Q"]
        # Permission modes: approvals.mode is config-only, carried by
        # the per-mode HERMES_HOME overlay in child_env (ask=manual,
        # approve_for_me=smart, full=off). This fallback one-shot has
        # no approval channel, so manual prompts auto-deny/time out
        # inside Hermes — blocked, not prompted. The ACP transport
        # (hermes_acp.py) is where cards come from. Full also --yolo.
        # (The old mapping sent --safe-mode for restricted modes; that
        # disables ALL customisations incl. config — not a permission
        # mode at all.)
        if _mode(turn) == "full":
            cmd.append("--yolo")
        if turn.ref:
            # A resumed session restores its recorded cwd unless told
            # not to; the dashboard's chosen cwd must win.
            cmd += ["--resume", turn.ref, "--no-restore-cwd"]
        if turn.model:
            from . import native_models
            native = native_models.parse_native(turn.model)
            cmd += ["-m", native[1] if native else turn.model]
        return cmd

    def parse(self, line: str,
              ctx: dict[str, Any] | None = None) -> list[Event]:
        if ctx is not None:
            # ACP JSON-RPC line; ctx is the per-process state machine
            # owned by the runtime session (see hermes_acp.py).
            from . import hermes_acp

            return hermes_acp.parse(line, ctx)
        obj = _json(line)
        if obj is not None:
            # Structured lines are not part of the 0.19 -Q contract,
            # but keep the old shapes working if a build emits them.
            t = obj.get("type")
            ref = obj.get("session_id") or ""
            if t == "system" and obj.get("subtype") == "init":
                return [Event("status", status="active", ref=ref)]
            if t == "text":
                piece = obj.get("text") or ""
                return [Event("text_delta", text=piece, ref=ref)] if piece else []
            if t == "tool_use":
                return [Event("tool_use", name=obj.get("name") or "tool",
                              text=obj.get("tool_call_id") or "",
                              meta=_input_summary(obj.get("name") or "",
                                                  obj.get("input")), ref=ref)]
            if t == "tool_result":
                out = obj.get("output")
                if not isinstance(out, str):
                    out = json.dumps(out)[:MAX_TEXT_CHUNK] \
                        if out is not None else ""
                return [Event("tool_result",
                              text=obj.get("tool_call_id") or "",
                              name=obj.get("name") or "",
                              status="error" if obj.get("is_error") else "ok",
                              meta=_clip(out), ref=ref)]
            if t == "result":
                status = "failed" if obj.get("exit_code") not in (0, None) else "done"
                return [Event("done", status=status, ref=ref,
                              meta=_usage_meta(obj.get("usage"),
                                               obj.get("cost_usd")))]
            return [Event("raw", text=line.rstrip("\n")[:2000])]
        text = line.rstrip("\n")
        stripped = text.strip()
        if not stripped:
            return []
        if stripped.startswith("session_id:"):
            return [Event("status", status="active",
                          ref=stripped.split(":", 1)[1].strip())]
        if stripped.startswith("Session: "):
            return [Event("status", status="active",
                          ref=stripped[9:].strip())]
        # CLI notices, never conversation: the tirith scanner warning,
        # reasoning-box borders (suppressed via overlay config, but a
        # stray border must not land in the transcript), failures.
        if ("security scanner" in stripped or stripped[0] in "┌└│─"
                or stripped.startswith("Reading additional input")
                or stripped.lower().startswith("warning:")):
            return [Event("raw", text=text[:2000])]
        if stripped.startswith(("Failed to initialize", "API call failed",
                                "Error:", "error:")):
            return [Event("error", text=stripped[:2000])]
        # Plain-text reply, line by line. text_delta (not text): the
        # runtime treats a second `text` event as a duplicate of the
        # streamed whole and drops it.
        return [Event("text_delta", text=text + "\n")]



# ---------------------------------------------------------------------------
# OpenCode
# ---------------------------------------------------------------------------
def opencode_relocate_session(ref: str, cwd: str) -> bool:
    """Point an existing OpenCode session at ``cwd``. Returns True if
    the stored directory changed.

    OpenCode sessions remember their creation directory and resume
    ignores both the process cwd and ``--dir`` (verified live: resume
    in folder B still ran tools in folder A, fork included), so a
    folder change in Atlas silently kept the agent in the old folder.
    The directory is plain metadata in opencode.db (``session`` and
    ``session_v2``); updating it before resume moves the session with
    its history intact (also verified live). Best-effort: any failure
    leaves resume as-is rather than breaking the turn.
    """
    if not ref or not cwd or not _safe_arg(ref):
        return False
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    db_path = base / "opencode" / "opencode.db"
    if not db_path.is_file():
        return False
    import sqlite3

    changed = False
    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        try:
            for table in ("session", "session_v2"):
                try:
                    row = conn.execute(
                        f"SELECT directory FROM {table} WHERE id=?",
                        (ref,)).fetchone()
                except sqlite3.Error:
                    continue
                if row and row[0] != cwd:
                    conn.execute(
                        f"UPDATE {table} SET directory=?, path=? "
                        "WHERE id=?",
                        (cwd, cwd.lstrip("/"), ref))
                    changed = True
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return changed


class OpenCodeAdapter(Adapter):
    """One-shot `opencode run --format json` per turn.

    Events are newline JSON: step_start / reasoning / text / tool_use /
    step_finish / error, each carrying ``sessionID`` and a ``part``.
    Resume is ``-s <sessionID>``; the prompt goes on stdin (run reads
    stdin when it is not a TTY), so it never lands in argv/cmdline.
    Permission modes: ``ask`` leaves OpenCode's ask rules in force
    (headless asks auto-reject, surfaced as tool errors — no approval
    channel exists in run mode); approve_for_me/full pass ``--auto``.
    """

    name = "opencode"
    display = "OpenCode"
    executable = "opencode"
    one_shot = True
    stdin_prompt = True

    def resume_hint(self) -> str:
        return "opencode run -s <sessionID> to continue"

    def argv(self, turn: Turn) -> list[str] | None:
        exe = self.available()
        if not exe:
            return None
        if turn.ref and not _safe_arg(turn.ref):
            return None
        model = (turn.model or "").strip()
        if model and not _safe_arg(model):
            return None
        cmd = [exe, "run", "--format", "json", "--thinking"]
        if turn.cwd:
            # Explicit directory: spawn cwd alone is ignored on resume
            # (session directory wins — see opencode_relocate_session).
            cmd += ["--dir", turn.cwd]
        if _mode(turn) in ("approve_for_me", "full"):
            cmd.append("--auto")
        if model:
            from . import native_models
            native = native_models.parse_native(model)
            if native and native[0] == "opencode":
                # Native free lane: OpenCode's own provider, no Atlas.
                cmd += ["-m", f"opencode/{native[1]}"]
            else:
                cmd += ["-m", model if model.startswith("atlas/")
                        else f"atlas/{model}"]
        if turn.ref:
            cmd += ["-s", turn.ref]
            if turn.fork:
                cmd.append("--fork")
        for att in turn.attachments or []:
            path = att.get("path") if isinstance(att, dict) else ""
            if path and os.path.isfile(path):
                cmd += ["-f", path]
        return cmd

    def parse(self, line: str) -> list[Event]:
        obj = _json(line)
        if obj is None:
            text = line.strip()
            return [Event("raw", text=text[:2000])] if text else []
        ref = str(obj.get("sessionID") or "")
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
        kind = obj.get("type")
        if kind == "step_start":
            return [Event("status", status="active", ref=ref)]
        if kind == "reasoning":
            piece = part.get("text") or ""
            return [Event("thinking", text=piece, ref=ref)] if piece else []
        if kind == "text":
            piece = part.get("text") or ""
            return [Event("text_delta", text=piece, ref=ref)] if piece else []
        if kind == "tool_use":
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            tool = str(part.get("tool") or "tool")
            call_id = str(part.get("callID") or part.get("id") or tool)
            events = [Event("tool_use", name=tool, text=call_id,
                            meta=_input_summary(tool, state.get("input")),
                            ref=ref)]
            status = str(state.get("status") or "")
            if status in ("completed", "error"):
                out = state.get("output") or state.get("error") or ""
                if not isinstance(out, str):
                    out = json.dumps(out)[:MAX_TEXT_CHUNK]
                events.append(Event(
                    "tool_result", text=call_id, name=tool,
                    status="error" if status == "error" else "ok",
                    meta=_clip(out), ref=ref))
            return events
        if kind == "step_finish":
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            usage = {
                "input_tokens": tokens.get("input"),
                "output_tokens": tokens.get("output"),
                "cache_read_input_tokens": cache.get("read"),
                "cache_creation_input_tokens": cache.get("write"),
            }
            reason = str(part.get("reason") or "")
            if reason and reason not in ("stop", "tool-calls"):
                return [Event("done", status="failed", ref=ref,
                              text=f"OpenCode step finished: {reason}",
                              meta=_usage_meta(usage, part.get("cost")))]
            # A tool-calls step is mid-turn; the final stop step ends it.
            if reason == "tool-calls":
                return [Event("status", status="active", ref=ref)]
            return [Event("done", status="done", ref=ref,
                          meta=_usage_meta(usage, part.get("cost")))]
        if kind in ("error", "retry"):
            # v1: error {name, data:{message}}; v2: error {type, message,
            # status, response:{body}}. Reading only the v1 shape turned
            # every v2 failure into a bare "OpenCode error" (gibliz).
            err = obj.get("error")
            msg = ""
            if isinstance(err, dict):
                data = err.get("data") if isinstance(err.get("data"), dict) else {}
                msg = str(err.get("message") or data.get("message")
                          or err.get("name") or err.get("type") or "")
                status = err.get("status")
                if msg and status and str(status) not in msg:
                    msg = f"{msg} (HTTP {status})"
            elif err:
                msg = str(err)
            msg = msg or "OpenCode error"
            if kind == "retry":
                attempt = obj.get("attempt")
                label = f"OpenCode retrying (attempt {attempt}): {msg}" \
                    if attempt else f"OpenCode retrying: {msg}"
                return [Event("thinking", text=label[:2000], ref=ref),
                        Event("status", status="active", ref=ref)]
            return [Event("error", text=msg[:2000], ref=ref),
                    Event("done", status="failed", ref=ref, text=msg[:2000])]
        return [Event("raw", text=line.rstrip("\n")[:2000], ref=ref)]



def pi_session_file(ref: str) -> str:
    """Existing Pi session file for ``ref``, wherever it was created.

    Pi stores sessions under a per-cwd slug
    (``~/.pi/agent/sessions/--root-atlas--/<ts>_<id>.jsonl``) and
    ``--session-id`` only looks in the *current* folder's slug, so
    changing a chat's folder silently started a fresh, empty Pi
    conversation. ``--session <path>`` resumes the exact file from
    any cwd (verified live), so Atlas resolves the file itself and
    history follows the chat across folder changes. Newest match
    wins if the old behaviour already forked the id across slugs.
    """
    if not ref or not _safe_arg(ref):
        return ""
    base = Path.home() / ".pi" / "agent" / "sessions"
    try:
        hits = [p for p in base.glob(f"*/*_{ref}.jsonl") if p.is_file()]
        hits += [p for p in base.glob(f"*/{ref}.jsonl") if p.is_file()]
    except OSError:
        return ""
    if not hits:
        return ""
    return str(max(hits, key=lambda p: p.stat().st_mtime))


# ---------------------------------------------------------------------------
# Pi (Earendil)
# ---------------------------------------------------------------------------
class PiAdapter(Adapter):
    """One-shot ``pi --mode json -p`` per turn (verified pi 1.12.0).

    Pi has no approval channel in print mode: tools run as Pi decides.
    Permission modes therefore map to tool availability, honestly:
    ``ask`` = no tools (read-only chat), ``approve_for_me``/``full`` =
    Pi's default toolset. Resume is ``--session-id <id>`` (creates the
    session on first use, continues it after), so Atlas's own session
    id doubles as Pi's. ``--offline`` stops startup network checks
    hanging a turn; the model call itself is to the local Atlas proxy
    via the ``atlas`` provider ``atlas setup pi`` writes.
    """

    name = "pi"
    display = "Pi"
    executable = "pi"
    one_shot = True

    def resume_hint(self) -> str:
        return "pi --session-id <session_id>"

    def argv(self, turn: Turn) -> list[str] | None:
        exe = self.available()
        if not exe:
            return None
        ref = turn.ref or turn.session_id
        if ref and not _safe_arg(ref):
            return None
        prompt = turn.prompt
        if turn.attachments:
            paths = "\n".join(
                f"[Attached {a['kind']} \"{a['name']}\" saved at {a['path']}]"
                for a in turn.attachments)
            prompt = f"{prompt}\n{paths}" if prompt else paths
        from . import native_models
        native = native_models.parse_native(turn.model or "")
        if native and native[0] == "radius":
            # Native Radius lane needs the network (and the user's
            # /login radius): no --offline.
            cmd = [exe, "--mode", "json", "-p",
                   "--model", f"radius/{native[1]}"]
        else:
            cmd = [exe, "--offline", "--mode", "json", "-p",
                   "--model", "atlas/atlas"]
        if turn.session_file and os.path.isfile(turn.session_file):
            # Resume the exact file: --session-id alone would look in
            # the current folder's slug and silently lose history
            # after a folder change (see pi_session_file).
            cmd += ["--session", turn.session_file]
        elif ref:
            cmd += ["--session-id", ref]
        if _mode(turn) == "ask":
            cmd.append("--no-tools")
        if turn.effort in ("low", "medium", "high", "xhigh", "max"):
            cmd += ["--thinking", turn.effort]
        # No `--` separator: current Pi rejects it ("Unknown option:
        # --"), which failed every Pi turn. A prompt starting with
        # "-" gets a leading space so it stays a message, not a flag.
        cmd.append(prompt if not prompt.startswith("-") else " " + prompt)
        return cmd

    def parse(self, line: str) -> list[Event]:
        obj = _json(line)
        if obj is None:
            text = line.strip()
            if not text:
                return []
            # Pi prints fatal startup errors (unknown model, no
            # Radius login) as plain text on stderr, merged into
            # stdout by the runtime, then exits 1. As "raw" they were
            # swallowed and the UI could only say "provider exited
            # with code 1". Surface them as errors.
            low = text.lower()
            if low.startswith(("error", "fatal")) or \
                    "no models matching" in low or \
                    "not logged in" in low or "login" in low and \
                    ("radius" in low or "auth" in low):
                return [Event("error", text=text[:2000])]
            return [Event("raw", text=text[:2000])]
        t = obj.get("type")
        if t == "session":
            return [Event("status", status="active",
                          ref=str(obj.get("id") or ""))]
        if t == "message_update":
            ev = obj.get("assistantMessageEvent") or {}
            kind = ev.get("type")
            delta = ev.get("delta") or ""
            if kind == "text_delta" and delta:
                return [Event("text_delta", text=delta)]
            if kind == "thinking_delta" and delta:
                return [Event("thinking", text=delta)]
            return []
        if t == "tool_execution_start":
            return [Event("tool_use",
                          name=str(obj.get("toolName") or "tool"),
                          text=str(obj.get("toolCallId") or ""),
                          meta=_input_summary(str(obj.get("toolName") or ""),
                                              obj.get("args")))]
        if t == "tool_execution_end":
            result = obj.get("result") or {}
            out = _pi_result_text(result)
            return [Event("tool_result",
                          text=str(obj.get("toolCallId") or ""),
                          name=str(obj.get("toolName") or ""),
                          status="error" if obj.get("isError") else "ok",
                          meta=_clip(out))]
        if t == "message_end":
            msg = obj.get("message") or {}
            if msg.get("role") == "assistant" and \
                    msg.get("stopReason") == "error":
                err = str(msg.get("errorMessage") or "Pi model call failed")
                return [Event("error", text=err[:2000])]
            return []
        if t == "auto_retry_end" and obj.get("success") is False:
            # Retries exhausted: this is the terminal failure. The
            # agent_settled that follows must not read as success.
            return [Event("done", status="failed",
                          text=str(obj.get("finalError")
                                   or "Pi model call failed")[:2000])]
        if t == "agent_settled":
            if obj.get("aborted"):
                return [Event("done", status="failed", text="Pi run aborted")]
            return [Event("done", status="done")]
        if t == "auto_retry_start":
            return [Event("raw", text="pi auto-retry")]
        return [Event("raw", text=line.rstrip("\n")[:2000])]


def _pi_result_text(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    parts = []
    for block in _blocks(result.get("content")):
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)

# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
_ADAPTERS: dict[str, Adapter] = {
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    "hermes": HermesAdapter(),
    "pi": PiAdapter(),
    "opencode": OpenCodeAdapter(),
}


def get(name: str) -> Adapter | None:
    return _ADAPTERS.get((name or "").lower())


def names() -> list[str]:
    return list(_ADAPTERS)


__all__ = ["Adapter", "Event", "Turn", "get", "names", "which", "child_env",
           "ClaudeAdapter", "CodexAdapter", "HermesAdapter", "OpenCodeAdapter", "PiAdapter",
           "codex_policy", "codex_sandbox_policy", "codex_thread_params",
           "codex_turn_params", "codex_approval_result",
           "hermes_acp_available", "hermes_approval_record", "pi_session_file",
           "opencode_relocate_session"]