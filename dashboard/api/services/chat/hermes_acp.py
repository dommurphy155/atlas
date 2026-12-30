"""Hermes ACP (Agent Client Protocol) transport — real mid-turn approvals.

Hermes 0.19.0 ships ``hermes acp``: a JSON-RPC 2.0 stdio server for
editors (Zed/VS Code). It is the one Hermes transport where approval
requests surface to an external driver instead of auto-denying inside a
one-shot process:

* dangerous shell commands (``tools.approval`` manual/smart modes) are
  bridged to ``session/request_permission`` with options
  allow_once / allow_session / allow_always / deny (deny_always when
  the SDK supports it) — see ``acp_adapter/permissions.py`` upstream;
* ``write_file``/``patch`` edits are bridged the same way with a diff
  payload and allow_once/deny options, gated by the ACP session mode
  (``default`` ask, ``accept_edits`` workspace+/tmp auto, ``dont_ask``
  session auto; sensitive paths still ask) — ``acp_adapter/
  edit_approval.py`` upstream.

The dangerous-command side is still governed by ``approvals.mode`` in
config (manual|smart|off), which the per-mode HERMES_HOME overlay in
:mod:`providers` already carries. So the dashboard mapping is:

    ask            approvals.mode=manual + ACP mode ``default``
    approve_for_me approvals.mode=smart  + ACP mode ``accept_edits``
    full           approvals.mode=off    + ACP mode ``dont_ask``

Upstream caveat: the ACP approval callback waits at most 60s for the
client's answer (hardcoded default in ``make_approval_callback`` /
edit requester; ``approvals.timeout`` config is not consulted there),
then auto-denies. Approval cards for Hermes therefore expire at 50s,
inside that window, instead of the Claude 240s.

This module is a pure state machine over a per-process ``ctx`` dict so
the shared adapter singleton never carries session state. The runtime
owns the process; ``ctx["outbox"]`` collects JSON-RPC lines the runtime
must write back to Hermes' stdin after each parsed line.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from .providers import Event, Turn, _clip

# Dashboard permission mode -> ACP session mode (edit approval policy).
ACP_MODES = {"ask": "default", "approve_for_me": "accept_edits",
             "full": "dont_ask"}

# Card expiry for Hermes asks: inside upstream's 60s callback wait.
APPROVAL_TIMEOUT_S = 50.0


def new_ctx(turn: Turn, mode: str,
            mcp_servers: list[dict[str, Any]] | None = None,
            ) -> dict[str, Any]:
    return {
        "stage": "init",          # init -> session -> mode -> model -> prompt -> ready
        "next_id": 0,
        "pending": {},            # rpc id -> method we sent
        "session_id": "",
        "replay": False,          # suppressing resume history replay
        "outbox": [],
        "prompt": turn.prompt,
        "attachments": turn.attachments,
        # Native lane string -> bare model id for set_model; the
        # provider switch itself lives in the HERMES_HOME overlay.
        "model": (turn.model or "").split("/", 1)[1]
                 if (turn.model or "").startswith("native:nous/")
                 else (turn.model or ""),
        "ref": turn.ref or "",
        "cwd": turn.cwd or "",
        "acp_mode": ACP_MODES.get(mode, "default"),
        "tried_new": False,
        # ACP session/new|resume mcpServers (room delegation tool);
        # [] keeps the plain-chat behaviour byte-identical.
        "mcp_servers": mcp_servers or [],
    }


def _send(ctx: dict[str, Any], method: str, params: dict[str, Any]) -> None:
    ctx["next_id"] += 1
    ctx["pending"][ctx["next_id"]] = method
    ctx["outbox"].append(json.dumps(
        {"jsonrpc": "2.0", "id": ctx["next_id"],
         "method": method, "params": params}))


def start(ctx: dict[str, Any]) -> list[str]:
    """First record(s) for a fresh ACP process: initialize handshake."""
    _send(ctx, "initialize", {
        "protocolVersion": 1,
        "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False},
            "terminal": False,
        },
        "clientInfo": {"name": "atlas-dashboard", "version": "1"},
    })
    return _drain(ctx)


def prompt_blocks(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """ACP prompt content blocks. Hermes advertises
    promptCapabilities.image=True and converts image blocks
    {type, data(base64), mimeType} to image_url parts upstream
    (acp_adapter/server.py _image_block_to_openai_part). Video
    arrives as extracted frame images. An unreadable file degrades
    to a text note naming the path, never a dropped attachment."""
    import base64
    from pathlib import Path

    blocks: list[dict[str, Any]] = []
    if ctx["prompt"]:
        blocks.append({"type": "text", "text": ctx["prompt"]})
    for att in ctx.get("attachments") or []:
        for img in att.get("images") or []:
            try:
                data = base64.b64encode(
                    Path(img["path"]).read_bytes()).decode("ascii")
            except OSError:
                blocks.append({"type": "text", "text":
                               f"[Attached {att['kind']} \"{att['name']}\" "
                               f"saved at {att['path']}]"})
                continue
            blocks.append({"type": "image", "data": data,
                           "mimeType": img["mime"]})
        if att["kind"] == "video" and not att.get("images"):
            blocks.append({"type": "text", "text":
                           f"[Attached video \"{att['name']}\" saved at "
                           f"{att['path']}; no frames could be extracted.]"})
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    return blocks


def prompt_record(ctx: dict[str, Any]) -> list[str]:
    """session/prompt for an already-handshaken (reused) process."""
    ctx["stage"] = "prompt"
    _send(ctx, "session/prompt", {
        "sessionId": ctx["session_id"],
        "prompt": prompt_blocks(ctx),
    })
    return _drain(ctx)


def _drain(ctx: dict[str, Any]) -> list[str]:
    out, ctx["outbox"] = ctx["outbox"], []
    return out


def _queue_prompt(ctx: dict[str, Any]) -> None:
    ctx["stage"] = "prompt"
    _send(ctx, "session/prompt", {
        "sessionId": ctx["session_id"],
        "prompt": prompt_blocks(ctx),
    })


def _after_session(ctx: dict[str, Any]) -> None:
    ctx["stage"] = "mode"
    _send(ctx, "session/set_mode", {
        "sessionId": ctx["session_id"], "modeId": ctx["acp_mode"]})


def _after_mode(ctx: dict[str, Any]) -> None:
    if ctx["model"]:
        ctx["stage"] = "model"
        _send(ctx, "session/set_model", {
            "sessionId": ctx["session_id"], "modelId": ctx["model"]})
    else:
        _queue_prompt(ctx)


# ---------------------------------------------------------------------------
# Inbound lines
# ---------------------------------------------------------------------------
def parse(line: str, ctx: dict[str, Any]) -> list[Event]:
    text = line.strip()
    if not text:
        return []
    try:
        obj = json.loads(text)
    except ValueError:
        return [Event("raw", text=text[:2000])]
    if not isinstance(obj, dict):
        return [Event("raw", text=text[:2000])]

    method = obj.get("method")
    if method and "id" in obj:
        # A request FROM Hermes: permission asks are the point; anything
        # else (fs/terminal client methods we did not advertise) is
        # refused honestly rather than left hanging.
        if method == "session/request_permission":
            return [_permission_event(obj, ctx)]
        ctx["outbox"].append(json.dumps({
            "jsonrpc": "2.0", "id": obj["id"],
            "error": {"code": -32601,
                      "message": f"atlas dashboard does not implement {method}"}}))
        return [Event("raw", text=f"unsupported ACP client method {method}")]
    if method:
        return _notification(obj, ctx)
    if "id" in obj:
        return _response(obj, ctx)
    return [Event("raw", text=text[:2000])]


def _response(obj: dict[str, Any], ctx: dict[str, Any]) -> list[Event]:
    method = ctx["pending"].pop(obj.get("id"), "")
    if not method:
        return [Event("raw", text=json.dumps(obj)[:2000])]
    error = obj.get("error")
    result = obj.get("result") if isinstance(obj.get("result"), dict) else {}

    if method == "initialize":
        if error:
            return _fail(ctx, f"Hermes ACP initialize failed: {_err(error)}")
        ctx["stage"] = "session"
        if ctx["ref"]:
            # session/resume replays history as session/update
            # notifications BEFORE responding; suppress them or the
            # transcript doubles every turn.
            ctx["replay"] = True
            _send(ctx, "session/resume", {
                "sessionId": ctx["ref"], "cwd": ctx["cwd"],
                "mcpServers": ctx.get("mcp_servers") or []})
        else:
            ctx["tried_new"] = True
            _send(ctx, "session/new", {
                "cwd": ctx["cwd"],
                "mcpServers": ctx.get("mcp_servers") or []})
        return []

    if method in ("session/new", "session/resume"):
        ctx["replay"] = False
        if error:
            if method == "session/resume" and not ctx["tried_new"]:
                # Stale/foreign ref: fall back to a fresh ACP session
                # rather than failing the turn outright.
                ctx["tried_new"] = True
                ctx["ref"] = ""
                _send(ctx, "session/new", {
                    "cwd": ctx["cwd"],
                    "mcpServers": ctx.get("mcp_servers") or []})
                return [Event("raw", text="ACP resume failed; new session")]
            return _fail(ctx, f"Hermes ACP {method} failed: {_err(error)}")
        ctx["session_id"] = str(result.get("sessionId") or ctx["ref"] or "")
        if not ctx["session_id"]:
            return _fail(ctx, "Hermes ACP returned no session id")
        _after_session(ctx)
        return [Event("status", status="active", ref=ctx["session_id"])]

    if method == "session/set_mode":
        # A mode refusal must not wedge the turn; approvals.mode in the
        # overlay still gates dangerous commands.
        _after_mode(ctx)
        return [Event("raw", text=f"ACP set_mode error: {_err(error)}")] \
            if error else []

    if method == "session/set_model":
        _queue_prompt(ctx)
        return [Event("raw", text=f"ACP set_model error: {_err(error)}")] \
            if error else []

    if method == "session/prompt":
        ctx["stage"] = "ready"
        if error:
            return [Event("done", status="failed",
                          text=f"Hermes ACP prompt failed: {_err(error)}",
                          ref=ctx["session_id"])]
        stop = str(result.get("stopReason") or "end_turn")
        if stop == "end_turn":
            return [Event("done", status="done", ref=ctx["session_id"])]
        return [Event("done", status="failed",
                      text=f"Hermes stopped: {stop}",
                      ref=ctx["session_id"])]

    return [Event("raw", text=json.dumps(obj)[:2000])]


def _fail(ctx: dict[str, Any], message: str) -> list[Event]:
    ctx["stage"] = "failed"
    return [Event("error", text=message),
            Event("done", status="failed", text=message)]


def _err(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or error)[:500]
    return str(error)[:500]


def _notification(obj: dict[str, Any], ctx: dict[str, Any]) -> list[Event]:
    if obj.get("method") != "session/update":
        return [Event("raw", text=json.dumps(obj)[:2000])]
    params = obj.get("params") or {}
    update = params.get("update") or {}
    kind = str(update.get("sessionUpdate") or "")
    ref = str(params.get("sessionId") or ctx["session_id"] or "")
    # History replay (resume) and our own user echo never enter the
    # transcript; thought chunks are reasoning, not reply text.
    if kind == "agent_thought_chunk" and not ctx["replay"]:
        piece = str((update.get("content") or {}).get("text") or "")
        return [Event("thinking", text=piece, ref=ref)] if piece else []
    if ctx["replay"] or kind in ("user_message_chunk",
                                 "available_commands_update",
                                 "usage_update", "plan",
                                 "current_mode_update",
                                 "session_info_update",
                                 "config_option_update"):
        return []
    if kind == "agent_message_chunk":
        piece = str((update.get("content") or {}).get("text") or "")
        return [Event("text_delta", text=piece, ref=ref)] if piece else []
    if kind == "tool_call":
        title = str(update.get("title") or update.get("kind") or "tool")
        return [Event("tool_use", name=_tool_name(update),
                      text=str(update.get("toolCallId") or ""),
                      meta=_clip(title), ref=ref)]
    if kind == "tool_call_update":
        status = str(update.get("status") or "")
        if status not in ("completed", "failed"):
            return []
        return [Event("tool_result",
                      text=str(update.get("toolCallId") or ""),
                      name=_tool_name(update),
                      status="error" if status == "failed" else "ok",
                      meta=_clip(_content_text(update.get("content"))),
                      ref=ref)]
    return [Event("raw", text=json.dumps(obj)[:2000])]


def _tool_name(update: dict[str, Any]) -> str:
    raw = update.get("rawInput") or {}
    if isinstance(raw, dict) and raw.get("tool"):
        return str(raw["tool"])
    return {"execute": "terminal", "edit": "edit", "read": "read",
            "search": "search", "fetch": "fetch", "think": "think",
            "delete": "delete", "move": "move"}.get(
                str(update.get("kind") or ""), "tool")


def _content_text(content: Any) -> str:
    parts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            inner = item.get("content")
            if isinstance(inner, dict) and inner.get("text"):
                parts.append(str(inner["text"]))
            elif item.get("type") == "diff":
                parts.append(f"diff: {item.get('path') or ''}")
            elif item.get("text"):
                parts.append(str(item["text"]))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Permission asks -> approval cards, decisions -> JSON-RPC results
# ---------------------------------------------------------------------------
def _permission_event(obj: dict[str, Any],
                      ctx: dict[str, Any]) -> Event:
    params = obj.get("params") or {}
    tool_call = params.get("toolCall") or {}
    options = [o for o in (params.get("options") or [])
               if isinstance(o, dict) and o.get("optionId")]
    raw = tool_call.get("rawInput") or {}
    title = str(tool_call.get("title") or "Approval requested")
    tool = _tool_name(tool_call)
    inp: dict[str, Any] = {}
    detail = ""
    if isinstance(raw, dict) and isinstance(raw.get("arguments"), dict):
        inp = dict(raw["arguments"])
    if isinstance(raw, dict) and raw.get("command"):
        inp = {"command": str(raw["command"])}
        detail = str(raw["command"])
    if not detail:
        detail = _diff_detail(tool_call) or str(
            inp.get("path") or inp.get("file_path") or title)
    option_ids = [str(o["optionId"]) for o in options]
    # Unique per ask: rpc ids restart per process and the UI folds
    # cards by id across the whole transcript.
    payload = {
        "request_id": f"hermes-acp-{uuid.uuid4().hex}",
        "provider": "hermes",
        "transport": "acp",
        "rpc_id": obj.get("id"),
        "tool_name": tool,
        "display_name": tool,
        "description": title,
        "decision_reason": str(
            (raw or {}).get("description") or "") if isinstance(raw, dict)
        else "",
        "input": inp,
        "detail": detail[:20000],
        "options": [{"optionId": str(o["optionId"]),
                     "kind": str(o.get("kind") or ""),
                     "name": str(o.get("name") or "")} for o in options],
        # can_always for the card: Hermes offers session/permanent
        # allow on dangerous commands (not on edit asks).
        "can_always": any(i in option_ids
                          for i in ("allow_always", "allow_session")),
        "timeout_s": APPROVAL_TIMEOUT_S,
    }
    return Event("approval_request", name=tool,
                 text=payload["request_id"],
                 meta=json.dumps(payload),
                 ref=str(params.get("sessionId") or ctx["session_id"] or ""))


def _diff_detail(tool_call: dict[str, Any]) -> str:
    for item in tool_call.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "diff":
            new = str(item.get("newText") or "")
            return f"{item.get('path') or ''}\n{new}"[:20000]
    return ""


def approval_record(payload: dict[str, Any], decision: str) -> dict[str, Any]:
    """JSON-RPC result answering one session/request_permission.

    allow -> allow_once; always ("don't ask again") -> allow_always,
    else allow_session, else allow_once; deny/timeout -> deny option
    when offered, else the ACP cancelled outcome. Never invents an
    option Hermes did not offer (upstream maps unknown ids to deny).
    """
    ids = [str(o.get("optionId") or "")
           for o in payload.get("options") or [] if isinstance(o, dict)]
    if decision == "allow":
        want = "allow_once"
    elif decision == "always":
        want = next((i for i in ("allow_always", "allow_session",
                                 "allow_once") if i in ids), "")
    else:
        want = "deny" if "deny" in ids else ""
    if want and want in ids:
        outcome: dict[str, Any] = {"outcome": "selected", "optionId": want}
    elif decision in ("allow", "always") and ids:
        outcome = {"outcome": "selected", "optionId": ids[0]}
    else:
        outcome = {"outcome": "cancelled"}
    return {"jsonrpc": "2.0", "id": payload.get("rpc_id"),
            "result": {"outcome": outcome}}
