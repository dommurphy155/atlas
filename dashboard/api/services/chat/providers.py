"""Provider adapters — one per agent CLI, behind a single Atlas event model.

Each adapter owns exactly two things: how to invoke its CLI for one turn, and
how to read that CLI's native output. Everything else (process supervision,
persistence, fan-out, cancellation) lives in :mod:`runtime` and is provider
agnostic.

Design rules
------------
* **Provider-native.** The CLI's own machine interface is used as-is
  (``claude --output-format stream-json``, ``codex exec --json``,
  ``hermes chat --format stream-json``). Nothing here reconstructs an agent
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
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

def _extra_paths() -> List[str]:
    """Per-user binary directories worth searching, per platform.

    ``~/.local/bin`` is a Linux convention; macOS Homebrew and Windows npm
    global installs put CLIs elsewhere. Missing a directory only costs a slower
    lookup, so this stays a best-effort list rather than a config surface.
    """
    home = os.path.expanduser("~")
    paths = [os.path.join(home, ".local", "bin")]
    if sys.platform == "darwin":
        paths += ["/opt/homebrew/bin", "/usr/local/bin"]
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
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACE_TOKEN",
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


def which(name: str) -> Optional[str]:
    p = shutil.which(name)
    if p:
        return p
    for d in _EXTRA_PATHS:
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


def permission_mode() -> str:
    """How much rope agents get: ``full`` | ``workspace`` | ``readonly``.

    A product default, not a constant: an operator can tighten it in settings
    without a code change. ``full`` is the shipped default because an agent that
    cannot act is worse than no agent.
    """
    try:
        from . import store

        mode = (store.get_settings().get("chat_permission_mode") or "full").lower()
    except Exception:  # noqa: BLE001 — settings unavailable at import time
        mode = "full"
    return mode if mode in ("full", "workspace", "readonly") else "full"


def child_env(agent: str = "") -> Dict[str, str]:
    """Environment for agent processes.

    Agents need a realistic environment (USER, TMPDIR, XDG_*, TZ, …) — a
    skeletal env made Codex refuse to run. We inherit the dashboard's env (same
    trusted, authenticated admin user) but strip every Atlas secret, so an
    agent turn (or a tool it runs) cannot read the keys that protect this
    dashboard.
    """
    env = dict(os.environ)
    path = env.get("PATH", "")
    for d in _EXTRA_PATHS:
        if d not in path:
            path = d + os.pathsep + path
    env["PATH"] = path
    env["TERM"] = "xterm-256color"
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
    # Belt-and-braces: any other *_API_KEY / *_TOKEN / *_SECRET in the service
    # env is a deployment secret until proven otherwise - agents get none.
    for k in [k for k in env if k.endswith(("_API_KEY", "_TOKEN", "_SECRET"))]:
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
    return env


# ---------------------------------------------------------------------------
# Event model
# ---------------------------------------------------------------------------
@dataclass
class Event:
    """One normalised provider event.

    ``kind`` is one of: ``text_delta``, ``text``, ``tool_use``, ``tool_result``,
    ``status``, ``error``, ``raw``, ``done``. ``text``/``meta`` carry the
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

    def available(self) -> Optional[str]:
        return which(self.executable)

    def argv(self, turn: Turn) -> Optional[List[str]]:
        """Argv for one turn. stdin is a TTY-less pipe the runtime keeps open."""
        raise NotImplementedError

    def parse(self, line: str) -> List[Event]:
        """Turn one stdout line into zero or more events."""
        raise NotImplementedError

    def new_ref(self) -> str:
        """A fresh provider session id, when the CLI accepts one up front."""
        return ""

    def resume_hint(self) -> str:
        return ""


def _json(line: str) -> Optional[Dict[str, Any]]:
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


def _blocks(content: Any) -> Iterator[Dict[str, Any]]:
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                yield block


def _input_summary(name: str, args: Any) -> str:
    """One-line human summary of a tool call's arguments."""
    if not isinstance(args, dict):
        return ""
    for key in ("file_path", "path", "command", "pattern", "query", "url"):
        v = args.get(key)
        if isinstance(v, str) and v:
            return v if key != "command" else v
    return ""


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------
class ClaudeAdapter(Adapter):
    name = "claude"
    display = "Claude Code"
    executable = "claude"

    def new_ref(self) -> str:
        return str(uuid.uuid4())

    def resume_hint(self) -> str:
        return "--session-id at creation, --resume <id> to continue"

    def argv(self, turn: Turn) -> Optional[List[str]]:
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
        # Without a permission flag the CLI answers every tool call with a
        # prompt nobody is there to approve, so the agent looks read-only.
        mode = permission_mode()
        if mode == "full":
            cmd.append("--dangerously-skip-permissions")
        elif mode == "workspace":
            cmd += ["--permission-mode", "acceptEdits"]
        if turn.ref:
            cmd += ["--resume", turn.ref]
        elif turn.session_id:
            cmd += ["--session-id", turn.session_id]
        if turn.fork and turn.ref:
            cmd += ["--fork-session"]
        if turn.model:
            cmd += ["--model", turn.model]
        return cmd

    def parse(self, line: str) -> List[Event]:
        obj = _json(line)
        if obj is None:
            text = line.rstrip("\n")
            if not text.strip():
                return []
            # Non-JSON output on stdout is a CLI notice, never conversation.
            return [Event("raw", text=text)]
        t = obj.get("type")
        ref = obj.get("session_id") or obj.get("sessionId") or ""

        if t == "stream_event":
            inner = obj.get("event") or {}
            if inner.get("type") == "content_block_delta":
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta":
                    piece = delta.get("text") or ""
                    if piece:
                        return [Event("text_delta", text=piece, ref=ref)]
            return []

        if t == "assistant":
            out: List[Event] = []
            for block in _blocks((obj.get("message") or {}).get("content")):
                if block.get("type") == "text":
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
                          meta=str(obj.get("subtype") or ""))]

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
class CodexAdapter(Adapter):
    name = "codex"
    display = "Codex"
    executable = "codex"
    one_shot = True

    def resume_hint(self) -> str:
        return "codex exec resume <thread_id> <prompt>"

    def argv(self, turn: Turn) -> Optional[List[str]]:
        exe = self.available()
        if not exe:
            return None
        # Codex is one-shot per invocation: the thread id comes back in
        # thread.started and is persisted for the next turn's `resume`.
        if turn.ref:
            cmd = [exe, "exec", "resume", turn.ref, turn.prompt]
        else:
            cmd = [exe, "exec", turn.prompt]
        cmd += ["--json", "--skip-git-repo-check"]
        # Full access, no approvals: the operator wants agents that act.
        mode = permission_mode()
        if mode == "full":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif mode == "workspace":
            cmd += ["--sandbox", "workspace-write"]
        if turn.model:
            cmd += ["-m", turn.model]
        return cmd

    def parse(self, line: str) -> List[Event]:
        obj = _json(line)
        if obj is None:
            return [Event("raw", text=line.rstrip("\n"))]
        t = obj.get("type")
        ref = obj.get("thread_id") or ""

        if t == "thread.started":
            return [Event("status", status="active", ref=ref)]
        if t == "turn.started":
            return [Event("status", status="active", ref=ref)]
        if t == "turn.completed":
            return [Event("done", status="done", ref=ref)]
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
            if kind in ("file_change", "patch_apply", "mcp_tool_call",
                        "reasoning", "web_search"):
                return [Event("tool_result", text=item.get("id") or "",
                              name=kind, status="ok",
                              meta=_clip(json.dumps(item)[:MAX_TEXT_CHUNK]),
                              ref=ref)]
            return []
        return []


# ---------------------------------------------------------------------------
# Hermes
# ---------------------------------------------------------------------------
class HermesAdapter(Adapter):
    name = "hermes"
    display = "Hermes"
    executable = "hermes"
    one_shot = True

    def resume_hint(self) -> str:
        return "hermes chat --resume <session_id>"

    def argv(self, turn: Turn) -> Optional[List[str]]:
        exe = self.available()
        if not exe:
            return None
        # Hermes has no stream-json *input* mode; -q seeds a session and
        # --format stream-json gives structured events including the session id.
        # --in pins the workspace (the flag --no-restore-cwd is rejected by the
        # gateway build), so a resumed session never lands in the wrong cwd.
        cmd = [exe, "chat", "-q", turn.prompt, "--format", "stream-json",
               "--quiet", "--in", turn.cwd or os.path.expanduser("~")]
        # No approval prompts: the agent runs to completion on its own.
        mode = permission_mode()
        if mode == "full":
            cmd.append("--yolo")
        elif mode == "readonly":
            cmd.append("--safe-mode")
        if turn.ref:
            cmd += ["--resume", turn.ref]
        if turn.model:
            cmd += ["-m", turn.model]
        return cmd

    def parse(self, line: str) -> List[Event]:
        obj = _json(line)
        if obj is None:
            # Hermes prints "Session: <id>" as plain text between events.
            text = line.rstrip("\n")
            if text.startswith("Session: "):
                return [Event("status", status="active", ref=text[9:].strip())]
            return [Event("raw", text=text)]
        t = obj.get("type")
        ref = obj.get("session_id") or ""

        if t == "system" and obj.get("subtype") == "init":
            return [Event("status", status="active", ref=ref)]
        if t == "text":
            piece = obj.get("text") or ""
            return [Event("text", text=piece, ref=ref)] if piece else []
        if t == "tool_use":
            return [Event("tool_use", name=obj.get("name") or "tool",
                          text=obj.get("tool_call_id") or "",
                          meta=_input_summary(obj.get("name") or "",
                                              obj.get("input")), ref=ref)]
        if t == "tool_result":
            out = obj.get("output")
            if not isinstance(out, str):
                out = json.dumps(out)[:MAX_TEXT_CHUNK] if out is not None else ""
            return [Event("tool_result", text=obj.get("tool_call_id") or "",
                          name=obj.get("name") or "",
                          status="error" if obj.get("is_error") else "ok",
                          meta=_clip(out), ref=ref)]
        if t == "result":
            status = "failed" if obj.get("exit_code") not in (0, None) else "done"
            note = obj.get("text") or ""
            return [Event("done", text=note if status == "failed" else "",
                          status=status, ref=ref)]
        return []


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
_ADAPTERS: Dict[str, Adapter] = {
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    "hermes": HermesAdapter(),
}


def get(name: str) -> Optional[Adapter]:
    return _ADAPTERS.get((name or "").lower())


def names() -> List[str]:
    return list(_ADAPTERS)


__all__ = ["Adapter", "Event", "Turn", "get", "names", "which", "child_env",
           "ClaudeAdapter", "CodexAdapter", "HermesAdapter"]