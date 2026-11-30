"""Agent session service — drive Claude Code / Codex / Hermes headless.

Each turn spawns the agent non-interactively, streams stdout line-by-line to
the event hub, and records the terminal status. Install/configure is delegated
to ``atlas/bin/harness`` (via harness_service); this module handles execution.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
from typing import Any, Dict, List, Optional

from . import store
from .events import hub

# Binaries installed to ~/.local/bin may not be on this process's PATH.
_EXTRA_PATHS = [os.path.expanduser("~/.local/bin")]


def _which(name: str) -> Optional[str]:
    p = shutil.which(name)
    if p:
        return p
    for d in _EXTRA_PATHS:
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _child_env() -> dict:
    """Env for agent processes.

    Agents need a realistic environment (USER, TMPDIR, XDG_*, TZ, SOCK neg…)
    — a skeletal env made Codex refuse to run. We inherit the dashboard's env
    (it is the same trusted, authenticated admin user) but strip the most
    sensitive Atlas secrets so they aren't trivially readable from inside an
    agent turn.
    """
    env = dict(os.environ)
    path = env.get("PATH", "")
    for d in _EXTRA_PATHS:
        if d not in path:
            path = d + os.pathsep + path
    env["PATH"] = path
    env["TERM"] = "xterm-256color"
    env["CODEX_NON_INTERACTIVE"] = "1"
    # Do not hand the agent *other* Atlas secrets, but Codex's custom-provider
    # config uses env_key=OPENAI_API_KEY to locate its (dummy) key, so that one
    # must survive. Atlas's real upstream keys live in files, not these vars.
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(k, None)
    return env


# ---------------------------------------------------------------------------
# Build the argv for one turn, per agent.
# ---------------------------------------------------------------------------
def _argv(agent: str, prompt: str, model: str, ref: str) -> Optional[List[str]]:
    if agent == "claude":
        exe = _which("claude")
        if not exe:
            return None
        cmd = [exe, "-p", prompt, "--output-format", "stream-json", "--verbose"]
        if model:
            cmd += ["--model", model]
        if ref:
            cmd += ["--resume", ref]
        return cmd
    if agent == "codex":
        exe = _which("codex")
        if not exe:
            return None
        if ref:
            cmd = [exe, "exec", "resume", ref, prompt, "--json",
                   "--skip-git-repo-check"]
        else:
            cmd = [exe, "exec", prompt, "--json", "--skip-git-repo-check"]
        if model:
            cmd += ["-m", model]
        return cmd
    if agent == "hermes":
        exe = _which("hermes")
        if not exe:
            return None
        cmd = [exe, "-z", prompt]
        if ref:
            cmd += ["--resume", ref]
        return cmd
    return None


# ---------------------------------------------------------------------------
# Output parsing — normalise each agent's stream into text deltas + a session id
# ---------------------------------------------------------------------------
def _parse_line(agent: str, line: str) -> tuple[str, str]:
    """Return (text_delta, new_agent_ref). Best-effort; falls back to raw text."""
    line = line.rstrip("\n")
    if not line.strip():
        return "", ""
    # Benign agent notices that aren't conversation content.
    _NOISE = ("Reading additional input from stdin",
              "failed to load skill")
    if any(n in line for n in _NOISE):
        return "", ""
    if agent in ("claude", "codex"):
        try:
            import json
            obj = json.loads(line)
        except Exception:
            return line, ""
        if not isinstance(obj, dict):
            return line, ""
        ref = ""
        # Session id fields vary; capture whatever looks like one.
        for k in ("session_id", "sessionId", "conversation_id", "id"):
            v = obj.get(k)
            if isinstance(v, str) and v:
                ref = v
                break
        # Text extraction.
        text = ""
        if agent == "claude":
            t = obj.get("type")
            if t == "assistant":
                msg = obj.get("message", {})
                for c in (msg.get("content") or []):
                    if isinstance(c, dict) and c.get("type") == "text":
                        text += c.get("text", "")
            elif t == "result":
                text = obj.get("result", "") or ""
        else:  # codex JSONL
            for key in ("text", "delta", "content", "message"):
                v = obj.get(key)
                if isinstance(v, str) and v:
                    text = v
                    break
            item = obj.get("item") or obj.get("msg") or {}
            if isinstance(item, dict) and not text:
                text = item.get("text") or item.get("content") or ""
        return text, ref
    # hermes: plain text
    return line, ""


# ---------------------------------------------------------------------------
# Session runtime
# ---------------------------------------------------------------------------
_running: Dict[str, asyncio.subprocess.Process] = {}


async def send(session_id: str, prompt: str) -> Dict[str, Any]:
    """Send one message: spawn the agent, stream output, update status."""
    sess = store.get_session(session_id)
    if not sess:
        return {"ok": False, "error": "unknown session"}
    agent = sess["agent"]
    argv = _argv(agent, prompt, sess.get("model", ""), sess.get("agent_ref", ""))
    if not argv:
        store.update_session(session_id, status="failed")
        hub.publish_event({"t": "status", "sid": session_id, "status": "failed"})
        return {"ok": False, "error": f"{agent} binary not found"}

    store.add_message(session_id, "user", prompt)
    store.update_session(session_id, status="active")
    hub.publish_event({"t": "status", "sid": session_id, "status": "active"})

    # Agents (esp. Codex) probe stdin and print "Reading additional input from
    # stdin..." if it's an open pipe. Give them a real /dev/null so stdin is a
    # genuine closed-at-EOF fd, not a pipe asyncio keeps open.
    devnull = open(os.devnull, "rb")
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=devnull,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=_child_env(), cwd=sess.get("cwd") or None,
        )
    except Exception as e:  # noqa: BLE001
        devnull.close()
        store.update_session(session_id, status="failed")
        hub.publish_event({"t": "status", "sid": session_id, "status": "failed"})
        return {"ok": False, "error": str(e)}
    finally:
        devnull.close()

    _running[session_id] = proc
    collected: List[str] = []
    ref = sess.get("agent_ref", "")
    rc: Optional[int] = None
    try:
        assert proc.stdout is not None
        while True:
            # One oversized stdout line would otherwise raise ValueError out of
            # readline and strand the turn (and every later turn, via agent_ref
            # reuse). A plain result payload can legitimately exceed the limit,
            # so stream the tail and keep going instead of failing the turn.
            try:
                raw = await proc.stdout.readline()
            except ValueError:
                raw = await proc.stdout.read(65536)
                if not raw:
                    break
            if not raw:
                break
            line = raw.decode("utf-8", "replace")
            text, new_ref = _parse_line(agent, line)
            if new_ref:
                ref = new_ref
            if text:
                collected.append(text)
                hub.publish(session_id, {"t": "output", "sid": session_id,
                                         "delta": text + "\n"})
        rc = await proc.wait()
    finally:
        _running.pop(session_id, None)
        # Never exit this turn with the child still running or `rc` unbound: an
        # exception above would otherwise skip the status update entirely and
        # leave the row stuck at "active".
        if rc is None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            try:
                rc = await proc.wait()
            except Exception:  # noqa: BLE001
                rc = -1

    assistant = "\n".join(collected).strip()
    if assistant:
        store.add_message(session_id, "assistant", assistant)

    status = "done" if rc == 0 else "failed"
    store.update_session(session_id, status=status, agent_ref=ref)
    hub.publish_event({"t": "status", "sid": session_id, "status": status})
    _notify(session_id, agent, status, assistant)
    return {"ok": rc == 0, "code": rc, "session_id": session_id}


def _notify(session_id: str, agent: str, status: str, text: str) -> None:
    try:
        if not store.get_settings().get("notifications_enabled", "true") == "true":
            return
    except Exception:
        pass
    kind = "done" if status == "done" else "failed" if status == "failed" else "info"
    title = ("Session completed" if status == "done"
             else "Session error" if status == "failed" else "Session update")
    body = (text[:140] + "…") if len(text) > 140 else text
    n = store.add_notification(kind=kind, title=title, body=body, agent=agent,
                               session_id=session_id)
    hub.publish_event({"t": "notification", **n})


async def cancel(session_id: str) -> bool:
    proc = _running.get(session_id)
    if proc and proc.returncode is None:
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            return False
        return True
    return False


def running_ids() -> list[str]:
    return list(_running.keys())
