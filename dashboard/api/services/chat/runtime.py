"""Session runtime — owns agent processes and turns them into Atlas events.

One :class:`Session` per chat session. A session keeps its provider process
alive across turns where the CLI supports it (Claude Code's stream-json input
mode), so a conversation is a real continuing process rather than a fresh
one-shot per message. Codex keeps a persistent ``codex app-server`` process (thread/resume
with the persisted thread id; one-shot ``codex exec`` is only the
start-failure fallback). Hermes is one-shot per invocation.

Guarantees
----------
* **One turn at a time per session.** A second send while a turn is running
  queues FIFO (persisted bubble, visible queued state) and runs next —
  never interleaved into the same stream, never lost.
* **Every turn terminates.** ``finally`` always writes a terminal status, so a
  crashed turn cannot leave the row ``active`` and wedge the composer.
* **Ordering.** Events are persisted with a per-session sequence number and
  published with the hub's own seq, so a reconnecting client can resume.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from typing import Any

from . import approval_rules
from . import attachments as attach_svc
from . import folders, providers, push, store
from .events import hub

log = logging.getLogger("atlas.chat")

# Notification titles name the agent, not the app: iOS already renders
# "from Atlas" under the title, so "Session completed / from Atlas"
# read awkwardly. "Claude Code finished" + the reply snippet is the
# whole story at a glance. Keep in sync with web notify.ts labels.
AGENT_LABELS = {
    "atlas": "Atlas",
    "claude": "Claude Code",
    "codex": "Codex",
    "hermes": "Hermes",
    "opencode": "OpenCode",
    "pi": "Pi",
    "room": "Multi-Chat",
}


def agent_label(agent: str) -> str:
    return AGENT_LABELS.get((agent or "").lower(), "Atlas")

# How long to wait for the first byte before deciding the CLI is wedged.
FIRST_BYTE_TIMEOUT = 180.0
# How long a turn may sit idle *after* it started producing output. A long tool
# run legitimately pauses the stream, so this is deliberately generous — but it
# is not infinite, or a wedged process would hang the turn forever.
IDLE_TIMEOUT = 600.0
# Grace period after the provider closes stdin before we kill it.
EXIT_GRACE = 5.0
# Overall wall-clock cap for one turn, however chatty: idle/first-byte
# timeouts alone let a process trickling output run (and accumulate)
# forever.
TURN_DEADLINE = 1800.0
# Accumulated assistant text cap per turn (memory + DB row bound).
MAX_TURN_TEXT = 1_000_000
# StreamReader line limit: the 64KiB default raised ValueError mid-line
# and the fallback chunk-read corrupted large JSON events (tool results).
STREAM_LIMIT = 16 * 1024 * 1024
# How long an approval card waits before it auto-denies. Long enough to
# read the card, short enough that an unattended turn fails safe and
# keeps moving (the agent is told the action was denied, not hung).
APPROVAL_TIMEOUT = 240.0
# Persistent harness processes (Claude stream-json, Codex app-server,
# Hermes ACP) hold ~200MB each sitting idle between turns. Reap after
# this long with no turn; next send respawns with --resume/thread
# resume from the persisted agent_ref, so conversation is preserved.
HARNESS_IDLE_SECONDS = float(os.environ.get("ATLAS_HARNESS_IDLE_SECONDS", "2700"))


def _kill_tree(proc, sig: int) -> None:
    """Signal the agent's whole process group, not just the CLI wrapper.

    Agents spawn shells/tools/MCP servers; killing only the direct child
    orphaned the tree. Spawn uses start_new_session so the group is ours.
    """
    if proc is None or proc.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(proc.pid), sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        if sig == getattr(signal, "SIGKILL", 9):
            proc.kill()
        else:
            proc.terminate()
    except Exception:  # noqa: BLE001
        pass


def _approval_summary(payload: dict[str, Any]) -> dict[str, str]:
    """Human summary of an approval ask for the card + audit event."""
    tool = str(payload.get("display_name") or payload.get("tool_name")
               or "tool")
    inp = payload.get("input") or {}
    detail = str(payload.get("detail") or "")
    if isinstance(inp, dict):
        for key in ("command", "file_path", "path", "url", "query",
                    "pattern"):
            v = inp.get(key)
            if isinstance(v, str) and v:
                detail = v
                break
        if not detail and inp:
            detail = json.dumps(inp)[:20000]
    description = str(payload.get("description") or "")
    title = f"{tool}: {description}" if description else tool
    return {"tool": tool, "title": title[:300], "detail": detail[:20000],
            "reason": str(payload.get("decision_reason") or "")[:300]}



class _AtlasTransport:
    """Descriptor for the in-process Atlas Operator transport.

    Deliberately not a providers.Adapter and not in the adapter
    registry: Atlas has no CLI to spawn, no binary to install, and no
    on-disk history to discover. send() only reads name/display/
    one_shot from it; the turn runs in services/atlas/loop.py.
    """

    name = "atlas"
    display = "Atlas"
    one_shot = False


class Session:
    """A live agent conversation bound to one chat session row."""

    def __init__(self, session_id: str) -> None:
        self.id = session_id
        self.proc: asyncio.subprocess.Process | None = None
        self.turn_id = ""
        self.busy = False
        self._wake: asyncio.Event | None = None
        self._closed = False       # permanent (deleted/shutdown)
        self._cancel_requested = False
        self._text_len = 0
        self.streamed = False
        self._last_seq = 0
        # Live approval asks awaiting a decision, by request_id. Each
        # entry: {payload, expires_at, turn_id, timer}. The provider
        # process is blocked on our control_response meanwhile.
        self.pending_approvals: dict[str, dict[str, Any]] = {}
        # Mode the live process was spawned with; a mismatch at turn
        # start respawns (resume) so a mode change always applies on
        # the next turn, whatever the CLI allows mid-session.
        self._proc_mode = ""
        # Folder the live process was spawned in; a mismatch at turn
        # start respawns (resume) like a permission-mode change, so a
        # folder change mid-chat applies on the next turn.
        self._proc_cwd = ""
        # Codex transport for the live process: "app-server" (JSON-RPC,
        # mid-turn approvals) or "exec" (one-shot fallback). "" for
        # Claude/Hermes.
        self._transport = ""
        self._codex_thread = ""    # app-server thread id on this process
        self._codex_ready = False  # initialize + thread done on this proc
        self._codex_rpc_seq = 0
        # Hermes ACP state machine ctx for the live process (None on
        # the one-shot fallback); stderr is drained separately there
        # because ACP reserves stdout for JSON-RPC.
        self._hermes_ctx: dict[str, Any] | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stderr_tail: list[str] = []
        self._proc_model = ""
        self._proc_classifier = False
        # Events parsed while awaiting a handshake response; drained by
        # send() before the read loop so ordering is preserved.
        self._queued_events: list[providers.Event] = []
        self._last_active = time.monotonic()
        # In-process Atlas transport: the running turn task (cancel
        # target instead of a process tree) and its brain lane.
        self._turn_task: asyncio.Task | None = None
        self._turn_lane = "planner"

    # -- process lifecycle -------------------------------------------------
    async def _spawn(self, turn: providers.Turn,
                     force_exec: bool = False) -> list[str] | None:
        if self._closed:
            return None
        adapter = providers.get(self._agent())
        if adapter is None:
            return None
        # A persistent process from the previous turn is still running and
        # already has the conversation loaded: reuse it, never spawn a
        # second — unless the permission mode changed since it spawned.
        # Permission flags are spawn-time for every harness, so a mode
        # change respawns with --resume (conversation preserved, new
        # flags in force) instead of silently keeping the old mode.
        if (self.proc is not None and self.proc.returncode is None
                and not adapter.one_shot and not force_exec
                and self._transport not in ("exec", "hermes-oneshot")):
            # Codex app-server takes mode/cwd/model per turn/start, so
            # reuse across a mode/folder change (this also preserves
            # the acceptForSession approval cache). Claude's flags are
            # spawn-time, so it respawns with --resume instead.
            if adapter.name == "codex" or (
                    self._proc_mode == providers._mode(turn)
                    and self._proc_cwd == (turn.cwd or "")
                    and self._proc_model == (turn.model or "")
                    and self._proc_classifier == providers.claude_classifier_available()):
                self._proc_mode = providers._mode(turn)
                self._proc_cwd = turn.cwd or ""
                return []
            await self.close()
        if adapter.name == "codex" and not force_exec:
            argv = adapter.app_server_argv(turn)  # type: ignore[attr-defined]
            self._transport = "app-server"
            self._codex_ready = False
            self._codex_thread = ""
        elif adapter.name == "hermes" and not force_exec:
            # ACP is the approval-capable transport; installs without
            # the agent-client-protocol extra fall back to one-shot.
            argv = adapter.acp_argv(turn)  # type: ignore[attr-defined]
            if argv is not None:
                self._transport = "acp"
            else:
                argv = adapter.argv(turn)
                self._transport = "hermes-oneshot"
            self._hermes_ctx = None
        else:
            argv = adapter.argv(turn)
            self._transport = ("exec" if adapter.name == "codex"
                               else "hermes-oneshot"
                               if adapter.name == "hermes" else "")
            if adapter.name == "hermes":
                self._hermes_ctx = None

        if argv is None:
            return None
        # Never spawn in a directory the unit made read-only: an agent that
        # cannot write reports EROFS on every tool call. The workspace is the
        # one tree the unit declares writable.
        # turn.cwd is resolved in send() (picked folder, else last
        # used/home — never /). Last-resort guard if it vanished
        # between resolve and spawn: home, not a crashed turn.
        cwd = (turn.cwd or folders.home_dir())[:4096]
        if not os.path.isdir(cwd):
            cwd = folders.home_dir()
        kwargs: dict[str, Any] = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        self.proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            # ACP logs to stderr and reserves stdout for JSON-RPC;
            # merging would bury frames in log noise. Drained below.
            stderr=(asyncio.subprocess.PIPE if self._transport == "acp"
                    else asyncio.subprocess.STDOUT),
            env=providers.child_env(self._agent(), providers._mode(turn), turn.effort,
                                    model=turn.model, cwd=cwd),
            cwd=cwd,
            limit=STREAM_LIMIT,
            **kwargs,
        )
        self._proc_mode = providers._mode(turn)
        self._proc_cwd = cwd
        self._proc_model = turn.model or ""
        self._proc_classifier = providers.claude_classifier_available()
        if self._transport == "acp":
            self._stderr_tail = []
            self._stderr_task = asyncio.get_running_loop().create_task(
                self._drain_stderr(self.proc))
        if self._cancel_requested:
            _kill_tree(self.proc, signal.SIGTERM)
        return argv

    def _agent(self) -> str:
        sess = store.get_session(self.id) or {}
        return sess.get("agent", "")

    def _wakeup(self) -> None:
        if self._wake is not None:
            self._wake.set()

    async def close(self, permanent: bool = False) -> None:
        """Close the provider process tree (TERM group -> grace -> KILL).

        ``permanent`` (delete/shutdown) also bars future sends on this
        object; a plain close after a failed/one-shot turn just ends the
        process so the next turn respawns.
        """
        if permanent:
            self._closed = True
        # Never leave an approval hanging on a dying process: resolve
        # every pending ask as deny (writes the control_response while
        # stdin is still open, then the close proceeds).
        await self._deny_all_pending("session closed")
        task = self._turn_task
        if task is not None and not task.done() \
                and task is not asyncio.current_task():
            task.cancel()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None
        self._hermes_ctx = None
        proc = self.proc
        self.proc = None
        if proc is None or proc.returncode is not None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(proc.wait(), EXIT_GRACE)
            return
        except Exception:  # noqa: BLE001
            pass
        _kill_tree(proc, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), 2.0)
            return
        except Exception:  # noqa: BLE001
            pass
        _kill_tree(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
        try:
            await asyncio.wait_for(proc.wait(), 2.0)
        except Exception:  # noqa: BLE001
            pass

    async def _readline(self) -> bytes:
        """One stdout line, reassembling lines beyond the reader limit."""
        assert self.proc is not None and self.proc.stdout is not None
        try:
            return await self.proc.stdout.readline()
        except ValueError:
            # Line longer than STREAM_LIMIT: drain to the newline,
            # keeping at most the cap, instead of feeding a truncated
            # chunk to the JSON parser as if it were a whole event.
            parts: list[bytes] = []
            total = 0
            while True:
                chunk = await self.proc.stdout.read(65536)
                if not chunk:
                    break
                if total < STREAM_LIMIT:
                    parts.append(chunk[:STREAM_LIMIT - total])
                    total += len(parts[-1])
                if chunk.endswith(b"\n"):
                    break
            return b"".join(parts)

    # -- one turn ----------------------------------------------------------
    async def send(self, prompt: str,
                   attachments: list[dict[str, Any]] | None = None,
                   *, display_content: str | None = None,
                   harness_prompt: str | None = None,
                   reuse_message_id: str = "",
                   lane: str = "planner",
                   ) -> dict[str, Any]:
        """Run one turn to completion, streaming events as they arrive.
        ``attachments`` are server-resolved delivery records (see
        attachments.delivery_record); images go native per harness,
        video as extracted frames plus a prompt note.

        Edit/retry rewind: ``reuse_message_id`` rewrites that stored
        user row in place instead of adding a duplicate bubble;
        ``display_content`` is what the bubble shows and
        ``harness_prompt`` what the harness actually receives (a
        seeded fresh session carries surviving history there while
        the bubble stays the user's edited text)."""
        started = time.time()
        self._last_active = time.monotonic()
        if self._closed:
            return {"ok": False, "error": "session closed"}
        if len(prompt.encode("utf-8", "replace")) > providers.MAX_PROMPT_BYTES:
            return {"ok": False, "error": "message too long"}
        if harness_prompt is not None and len(
                harness_prompt.encode("utf-8", "replace")
        ) > providers.MAX_PROMPT_BYTES:
            return {"ok": False, "error": "message too long"}
        self._cancel_requested = False
        self._text_len = 0
        self._turn_lane = lane if lane in ("voice", "planner") else "planner"
        try:
            self._turn_task = asyncio.current_task()
        except RuntimeError:
            self._turn_task = None
        sess = store.get_session(self.id)
        if sess is None:
            return {"ok": False, "error": "unknown session"}
        adapter = providers.get(sess["agent"])
        if adapter is None and sess["agent"] == "atlas":
            # In-process operator transport — NOT a registered harness
            # adapter (no fake CLI, no setup/discovery entry). This
            # descriptor only carries the fields send() bookkeeping
            # reads; the turn itself runs in services/atlas/loop.py.
            adapter = _AtlasTransport()
        if adapter is None:
            return {"ok": False, "error": f"unknown agent {sess['agent']}"}

        turn_id = f"{self.id}-{int(started * 1000)}"
        self.turn_id = turn_id
        self.streamed = False
        self._thinking_buf = ""
        self.busy = True
        store.update_session(self.id, status="active", turn_id=turn_id)
        # Unify the two seq domains (Stage 4.3): hub seqs continue the
        # persisted chat_event sequence instead of restarting at 1 after
        # a dashboard restart and colliding with the client cursor.
        hub.seed_seq(self.id, store.max_event_seq(self.id))
        hub.publish_stream_event(self.id,
                                 {"t": "status", "sid": self.id, "status": "active",
                                  "turn": turn_id})
        notify_sessions_changed(self.id)

        attachments = attachments or []
        # Persist the user's message verbatim — it is the only user bubble.
        # Attachment marker lines let the bubble re-render previews after
        # reload; they are display-only, never prompt text.
        display = prompt
        if attachments:
            markers = "\n".join(attach_svc.marker(a) for a in attachments)
            display = f"{prompt}\n\n{markers}" if prompt else markers
        if display_content is not None:
            display = display_content
        if reuse_message_id:
            store.update_message(self.id, reuse_message_id, display,
                                 turn_id=turn_id)
        else:
            store.add_message(self.id, "user", display, turn_id=turn_id)
        # Harness prompt: user text plus an honest note for anything
        # that cannot go native (video frames / path-only video).
        note = attach_svc.harness_note(attachments)
        if harness_prompt is not None:
            harness_prompt = (f"{harness_prompt}\n{note}"
                              if note else harness_prompt)
        else:
            harness_prompt = f"{prompt}\n{note}" if note and prompt else (
                note or prompt)

        ref = sess.get("agent_ref", "")
        # Effective working folder for this turn (all harnesses spawn
        # there): picked folder wins; empty/root/deleted falls back
        # to last-used/home. Persist the correction + recency.
        cwd, folder_note = folders.resolve_cwd_notice(
            sess.get("owner", ""), sess.get("cwd", ""))
        if cwd != sess.get("cwd", ""):
            store.update_session(self.id, cwd=cwd)
        folders.record_recent(sess.get("owner", ""), cwd)
        if folder_note:
            # Picked folder vanished and another was substituted:
            # say so in the transcript, never silently.
            self._handle(providers.Event("notice", text=folder_note),
                         turn_id, [])
        turn = providers.Turn(prompt=harness_prompt, model=sess.get("model", ""),
                              ref=ref, session_id=self.id,
                              cwd=cwd,
                              permission_mode=store.session_permission_mode(sess),
                              effort=store.normalize_effort(sess.get("effort")),
                              attachments=attachments,
                              # Pi history must follow folder changes:
                              # resume the exact session file, not the
                              # current folder's slug lookup.
                              session_file=(providers.pi_session_file(
                                  ref or self.id)
                                  if adapter.name == "pi" else ""))
        if adapter.name == "opencode" and ref:
            # OpenCode resume ignores spawn cwd/--dir and works in the
            # session's creation folder; relocate the stored directory
            # so a folder change actually moves the agent.
            providers.opencode_relocate_session(ref, cwd)
        # A fresh Claude session must be created under Atlas's own id so the
        # row id and the CLI session id agree from the first turn.
        if adapter.name == "claude" and not ref:
            new_ref = adapter.new_ref()
            if new_ref:
                turn.session_id = new_ref
                turn.ref = ""
                store.update_session(self.id, agent_ref=new_ref)

        text_parts: list[str] = []
        # Start from what is already persisted: a fresh Claude session stamps
        # its new id above, and starting from the stale value would overwrite it
        # with "" on the way out.
        ref_seen = (store.get_session(self.id) or {}).get("agent_ref") or turn.ref
        status = "done"
        error_text = ""
        first_byte: float | None = None
        rc: int | None = None
        # A turn ends when the provider says so, or when its stdout closes. A
        # persistent (stream-json input) process stays alive between turns, so
        # an idle read is not a failure — only a turn that never reported done
        # and never produced a byte is.
        saw_done = False
        got_any = False
        self._last_error = ""
        self._last_raw = ""

        try:
            if adapter.name == "atlas":
                outcome = await self._run_atlas_turn(
                    turn, turn_id, text_parts)
            else:
                outcome = await self._run_harness_turn(
                    adapter, turn, turn_id, text_parts, started)
            status = outcome["status"]
            error_text = outcome["error_text"]
            first_byte = outcome["first_byte"]
            rc = outcome["rc"]
            saw_done = outcome["saw_done"]
        except asyncio.CancelledError:
            # Atlas in-process turn cancelled (stop button / delete):
            # mark failed honestly and swallow — cleanup in finally
            # must complete and busy must clear for cancel_and_wait.
            status = "failed"
            error_text = "cancelled"
            store.add_event(self.id, "error", text=error_text,
                            turn_id=turn_id)
            hub.publish_stream_event(self.id,
                                     {"t": "error", "sid": self.id,
                                      "turn": turn_id,
                                      "message": error_text})
        except Exception as exc:  # noqa: BLE001 — surfaced, never swallowed
            status = "failed"
            error_text = str(exc) or type(exc).__name__
            log.exception("chat turn failed sid=%s turn=%s", self.id, turn_id)
            # Persist the reason: without it the UI can only say "failed".
            store.add_event(self.id, "error", text=error_text, turn_id=turn_id)
            hub.publish_stream_event(self.id,
                                     {"t": "error", "sid": self.id, "turn": turn_id,
                                      "message": error_text})
        finally:
            # Every step isolated: a DB throw in cleanup previously skipped
            # the terminal status frame and wedged the client at "active".
            def _safe(fn, *a, **kw):
                try:
                    return fn(*a, **kw)
                except Exception:  # noqa: BLE001
                    log.exception("chat turn cleanup step failed sid=%s",
                                  self.id)
                    return None
            if adapter.one_shot or status == "failed" \
                    or self._transport in ("exec", "hermes-oneshot"):
                try:
                    await self.close()
                except Exception:  # noqa: BLE001
                    log.exception("chat close failed sid=%s", self.id)
            self.busy = False
            self._last_active = time.monotonic()
            if rc is not None and rc != 0 and status == "done":
                status = "failed"
            if status == "done" and error_text:
                status = "failed"
            if status == "failed" and not error_text:
                # Prefer the provider's own last words over a bare
                # exit code (Pi native exit 1 hid "no Radius login").
                error_text = (getattr(self, "_last_error", "")
                              or getattr(self, "_last_raw", "")
                              or f"provider exited with code {rc}")
                _safe(store.add_event, self.id, "error", text=error_text,
                      turn_id=turn_id)
            assistant = "".join(text_parts).strip()[:MAX_TURN_TEXT]
            if assistant:
                _safe(store.add_message, self.id, "assistant", assistant,
                      turn_id=turn_id)
            try:
                await asyncio.to_thread(store.dedupe_messages, self.id)
            except Exception:  # noqa: BLE001
                log.exception("chat dedupe failed sid=%s", self.id)
            _safe(store.touch, self.id)
            _safe(store.update_session, self.id, status=status,
                  agent_ref=ref_seen, turn_id="")
            _safe(hub.publish_stream_event, self.id,
                  {"t": "status", "sid": self.id, "status": status,
                   "turn": turn_id})
            _safe(notify_sessions_changed, self.id)
            _safe(self._notify, status, assistant or error_text)

        return {"ok": status == "done", "status": status,
                "session_id": self.id, "turn_id": turn_id,
                "first_byte_ms": int((first_byte - started) * 1000)
                if first_byte else None,
                "total_ms": int((time.time() - started) * 1000),
                "ref": ref_seen, "error": error_text}

    async def _atlas_approve(self, payload: dict[str, Any],
                             turn_id: str,
                             text_parts: list[str]) -> str:
        """Approval callback for the Atlas loop: register the card
        through the exact same path harness approvals take (persist,
        publish, remembered rules, push, expiry), then await the
        Future resolve_approval() completes. Returns the decision."""
        import uuid as _uuid
        request_id = "atlas-" + _uuid.uuid4().hex[:16]
        payload = {**payload, "request_id": request_id,
                   "provider": "atlas"}
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._handle(providers.Event(
            "approval_request", text=request_id,
            meta=json.dumps(payload)), turn_id, text_parts)
        entry = self.pending_approvals.get(request_id)
        if entry is None:
            return "deny"
        entry["future"] = fut
        return await fut

    async def _run_atlas_turn(self, turn: providers.Turn, turn_id: str,
                              text_parts: list[str]) -> dict[str, Any]:
        """In-process transport: run the Atlas operator loop, feeding
        every event through _handle (persist + publish) exactly like
        harness stdout events. Approvals resolve via Future; cancel
        cancels this task (see cancel())."""
        from ..atlas import loop as atlas_loop
        # Approval-rule scope + folder context for operator tools.
        self._proc_cwd = turn.cwd or ""
        self._transport = "atlas"
        first_byte: float | None = None
        saw_done = False
        status = "done"
        error_text = ""

        def emit(ev: providers.Event) -> None:
            nonlocal first_byte, saw_done, status, error_text
            if first_byte is None and ev.kind in ("text_delta", "tool_use"):
                first_byte = time.time()
            self._handle(ev, turn_id, text_parts)
            if ev.kind == "done":
                saw_done = True
                status = ev.status or status
                if ev.text:
                    error_text = ev.text

        async def approve(payload: dict[str, Any]) -> str:
            return await self._atlas_approve(payload, turn_id, text_parts)

        result = await atlas_loop.run_turn(
            session_id=self.id, turn_id=turn_id, prompt=turn.prompt,
            cwd=turn.cwd,
            permission_mode=providers._mode(turn),
            model_pin=turn.model or "", lane=self._turn_lane,
            owner=store.owner_key(), attachments=turn.attachments,
            approve=approve, emit=emit)
        if not saw_done:
            status = result.get("status") or "failed"
            error_text = result.get("error") or error_text
            saw_done = True
        return {"status": status, "error_text": error_text,
                "first_byte": first_byte, "rc": None,
                "saw_done": saw_done, "got_any": True}

    async def _run_harness_turn(self, adapter, turn, turn_id: str,
                                text_parts: list[str],
                                started: float) -> dict[str, Any]:
        """Subprocess transport: spawn/reuse the harness CLI and read
        its stdout to a terminal event. Extracted verbatim from send()
        so the in-process Atlas transport shares send()'s bookkeeping
        (persistence, approvals, push, folders, modes) without a fake
        harness process."""
        status = "done"
        error_text = ""
        first_byte: float | None = None
        rc: int | None = None
        saw_done = False
        got_any = False
        argv = await self._spawn(turn)
        if argv is None:
            raise RuntimeError(f"{adapter.display} binary not found — install it in Agent setup (or run `atlas setup {adapter.name}`), then retry")
        assert self.proc is not None and self.proc.stdout is not None
        reused = argv == []
        if adapter.name == "codex" and self._transport == "app-server":
            try:
                await self._codex_begin_turn(turn)
            except Exception as exc:  # noqa: BLE001 — fallback below
                # App-server failed BEFORE turn/start was sent, so
                # no prompt/tool ran: safe to fall back to exec
                # for this turn, surfaced honestly in the
                # transcript (exec cannot prompt mid-turn).
                log.warning("codex app-server start failed sid=%s: %s",
                            self.id, exc)
                self._handle(providers.Event(
                    "error",
                    text=(f"Codex app-server unavailable ({exc}); "
                          "fell back to codex exec for this turn — "
                          "no mid-turn approval prompts.")),
                    turn_id, text_parts)
                got_any = True
                await self.close()
                argv = await self._spawn(turn, force_exec=True)
                if argv is None:
                    raise RuntimeError(
                        f"{adapter.display} binary not found — install it in Agent setup (or run `atlas setup {adapter.name}`), then retry")
                reused = False
                if self.proc is not None and self.proc.stdin is not None:
                    try:
                        self.proc.stdin.close()
                    except Exception:  # noqa: BLE001
                        pass
        elif adapter.name == "hermes" and self._transport == "acp":
            try:
                await self._hermes_begin_turn(turn, reused)
            except Exception as exc:  # noqa: BLE001 — fallback below
                # ACP failed BEFORE session/prompt was sent, so no
                # prompt/tool ran: safe to fall back to one-shot
                # for this turn, surfaced honestly (one-shot
                # cannot prompt mid-turn).
                log.warning("hermes acp start failed sid=%s: %s",
                            self.id, exc)
                self._handle(providers.Event(
                    "error",
                    text=(f"Hermes ACP unavailable ({exc}); fell "
                          "back to one-shot for this turn — no "
                          "mid-turn approval prompts.")),
                    turn_id, text_parts)
                got_any = True
                await self.close()
                argv = await self._spawn(turn, force_exec=True)
                if argv is None:
                    raise RuntimeError(
                        f"{adapter.display} binary not found — install it in Agent setup (or run `atlas setup {adapter.name}`), then retry")
                reused = False
                if self.proc is not None and self.proc.stdin is not None:
                    try:
                        self.proc.stdin.close()
                    except Exception:  # noqa: BLE001
                        pass
        elif reused:
            # Reused the live process: just write the next user record.
            await self._write_user(turn.prompt, turn.attachments)
        if adapter.name != "codex" and not reused and (
                adapter.one_shot
                or self._transport == "hermes-oneshot"):
            if getattr(adapter, "stdin_prompt", False) \
                    and self.proc.stdin is not None:
                # Prompt on stdin, then EOF: one-shot run mode reads
                # stdin when it is not a TTY (OpenCode).
                try:
                    self.proc.stdin.write(turn.prompt.encode())
                    await self.proc.stdin.drain()
                except Exception:  # noqa: BLE001
                    pass
            # One-shot CLIs treat an open stdin pipe as "more input is
            # coming" and block. Close it so they run the prompt and exit.
            if self.proc.stdin is not None:
                try:
                    self.proc.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
        elif adapter.name not in ("codex", "hermes") and not reused:
            await self._write_user(turn.prompt, turn.attachments)
        # NOTE: busy stays True for the whole turn. It means "a turn is in
        # flight", not "a process is alive" — the process outliving the turn
        # is normal for a persistent provider. Clearing it here let a second
        # send claim the session and interleave into the same stdin.
        # Events that arrived during the Codex handshake, in order.
        while self._queued_events:
            ev = self._queued_events.pop(0)
            got_any = True
            if ev.ref:
                ref_seen = ev.ref
            self._handle(ev, turn_id, text_parts)
            if ev.kind == "done":
                saw_done = True
                status = ev.status or status
                if ev.text:
                    error_text = ev.text
        deadline = started + TURN_DEADLINE
        while not saw_done:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise RuntimeError(
                    f"{adapter.display} turn exceeded "
                    f"{int(TURN_DEADLINE)}s deadline")
            budget = min(
                FIRST_BYTE_TIMEOUT if not got_any else IDLE_TIMEOUT,
                remaining)
            if self.pending_approvals:
                # The agent is blocked on the USER, not wedged:
                # the idle clock must not kill the turn while an
                # approval card is up. Approval expiry (which
                # denies) bounds this, plus grace for the agent
                # to react to the decision.
                latest = max(e["expires_at"]
                             for e in self.pending_approvals.values())
                budget = max(budget, min(
                    latest - time.time() + 60.0, remaining))
            try:
                raw = await asyncio.wait_for(self._readline(), budget)
            except asyncio.TimeoutError:
                if time.time() >= deadline:
                    raise RuntimeError(
                        f"{adapter.display} turn exceeded "
                        f"{int(TURN_DEADLINE)}s deadline") from None
                if got_any:
                    raise RuntimeError(
                        f"{adapter.display} turn did not complete") from None
                raise RuntimeError(
                    f"{adapter.display} produced no output for "
                    f"{int(FIRST_BYTE_TIMEOUT)}s") from None
            if not raw:
                break
            got_any = True
            if first_byte is None:
                first_byte = time.time()
            line = raw.decode("utf-8", "replace")
            events = (adapter.parse(line, self._hermes_ctx)  # type: ignore[attr-defined]
                      if self._transport == "acp"
                      and self._hermes_ctx is not None
                      else adapter.parse(line))
            for ev in events:
                if ev.ref:
                    ref_seen = ev.ref
                self._handle(ev, turn_id, text_parts)
                if ev.kind == "done":
                    saw_done = True
                    status = ev.status or status
                    if ev.text:
                        error_text = ev.text
            # ACP replies queued while parsing (e.g. refusing an
            # unadvertised client method) go back immediately.
            if self._hermes_ctx is not None and \
                    self._hermes_ctx.get("outbox"):
                for record in self._hermes_ctx["outbox"]:
                    await self._write_line(record)
                self._hermes_ctx["outbox"] = []
            if saw_done:
                break
        if not saw_done:
            # One-shot providers exit on their own; if the pipe closed
            # without a terminal event, the exit code decides the status.
            # A process that neither exits nor reports done is reaped, so a
            # turn cannot hang forever.
            try:
                rc = await asyncio.wait_for(self.proc.wait(), EXIT_GRACE)
            except asyncio.TimeoutError:
                status = "failed"
                error_text = (
                    f"{adapter.display} exited without a terminal event")
                _kill_tree(self.proc, signal.SIGTERM)
                try:
                    rc = await asyncio.wait_for(self.proc.wait(), 2.0)
                except Exception:  # noqa: BLE001
                    _kill_tree(self.proc,
                               getattr(signal, "SIGKILL", signal.SIGTERM))
                    rc = await self.proc.wait()
                except Exception:  # noqa: BLE001
                    rc = -1
        else:
            rc = self.proc.returncode
        return {"status": status, "error_text": error_text,
                "first_byte": first_byte, "rc": rc,
                "saw_done": saw_done, "got_any": got_any}

    async def _write_user(self, prompt: str,
                          attachments: list[dict[str, Any]] | None = None,
                          ) -> None:
        """Hand one user record to a stream-json input process.
        Images ride as Anthropic base64 image content blocks
        {type:image, source:{type:base64, media_type, data}} — the
        documented stream-json input shape; video frames likewise.
        An unreadable file degrades to a path note, never a drop."""
        assert self.proc is not None and self.proc.stdin is not None
        import base64
        from pathlib import Path

        content: list[dict[str, Any]] = []
        if prompt:
            content.append({"type": "text", "text": prompt})
        for att in attachments or []:
            for img in att.get("images") or []:
                try:
                    data = base64.b64encode(
                        Path(img["path"]).read_bytes()).decode("ascii")
                except OSError:
                    content.append({"type": "text", "text":
                                    f"[Attached {att['kind']} "
                                    f"\"{att['name']}\" saved at "
                                    f"{att['path']}]"})
                    continue
                content.append({"type": "image", "source": {
                    "type": "base64", "media_type": img["mime"],
                    "data": data}})
            if att["kind"] == "video" and not att.get("images"):
                content.append({"type": "text", "text":
                                f"[Attached video \"{att['name']}\" saved "
                                f"at {att['path']}; no frames extracted.]"})
        if not content:
            content.append({"type": "text", "text": prompt})
        record = {"type": "user", "message": {"role": "user",
                                              "content": content}}
        self.proc.stdin.write((json.dumps(record) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    # -- Hermes ACP --------------------------------------------------------
    async def _write_line(self, line: str) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write((line + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def _drain_stderr(self, proc) -> None:
        """Keep ACP stderr drained (pipe-full would deadlock Hermes)
        and retain a short tail for failure reporting."""
        try:
            while proc.stderr is not None:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self._stderr_tail = (self._stderr_tail + [text])[-20:]
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass

    async def _hermes_begin_turn(self, turn: providers.Turn,
                                 reused: bool) -> None:
        """Drive the ACP handshake until session/prompt is sent.

        Raises before the prompt is sent on any handshake failure so
        the caller can fall back to one-shot safely. Interleaved
        notifications are queued as events for send() to drain.
        """
        from . import hermes_acp

        adapter = providers.get("hermes")
        assert adapter is not None
        if reused and self._hermes_ctx is not None \
                and self._hermes_ctx.get("stage") == "ready":
            ctx = self._hermes_ctx
            ctx["prompt"] = turn.prompt
            ctx["attachments"] = turn.attachments
            ctx["acp_mode"] = hermes_acp.ACP_MODES.get(
                providers._mode(turn), "default")
            for record in hermes_acp.prompt_record(ctx):
                await self._write_line(record)
            return
        ctx = hermes_acp.new_ctx(turn, providers._mode(turn))
        self._hermes_ctx = ctx
        for record in hermes_acp.start(ctx):
            await self._write_line(record)
        deadline = time.time() + 90.0
        while ctx["stage"] != "prompt":
            remaining = deadline - time.time()
            if remaining <= 0:
                raise RuntimeError("Hermes ACP handshake timed out")
            try:
                raw = await asyncio.wait_for(self._readline(), remaining)
            except asyncio.TimeoutError:
                raise RuntimeError(
                    "Hermes ACP handshake timed out") from None
            if not raw:
                tail = self._stderr_tail[-1] if self._stderr_tail else ""
                raise RuntimeError(
                    "Hermes ACP exited during handshake"
                    + (f": {tail[:300]}" if tail else ""))
            for ev in adapter.parse(  # type: ignore[attr-defined]
                    raw.decode("utf-8", "replace"), ctx):
                if ev.kind == "done":
                    raise RuntimeError(ev.text or "Hermes ACP failed")
                self._queued_events.append(ev)
            for record in ctx["outbox"]:
                await self._write_line(record)
            ctx["outbox"] = []
            if ctx["stage"] == "failed":
                raise RuntimeError("Hermes ACP handshake failed")

    # -- Codex app-server --------------------------------------------------
    async def _write_json(self, obj: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def _codex_rpc(self, method: str,
                         params: dict[str, Any]) -> dict[str, Any]:
        """One handshake request/response; interleaved notifications and
        server requests are queued as events for send() to drain."""
        self._codex_rpc_seq += 1
        rid = self._codex_rpc_seq
        await self._write_json({"id": rid, "method": method,
                                "params": params})
        adapter = providers.get("codex")
        deadline = time.time() + 60.0
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise RuntimeError(f"codex app-server {method} timed out")
            try:
                raw = await asyncio.wait_for(self._readline(), remaining)
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"codex app-server {method} timed out") from None
            if not raw:
                raise RuntimeError(
                    f"codex app-server exited during {method}")
            line = raw.decode("utf-8", "replace")
            try:
                obj = json.loads(line)
            except ValueError:
                obj = None
            if isinstance(obj, dict) and obj.get("id") == rid and (
                    "result" in obj or "error" in obj):
                if isinstance(obj.get("error"), dict):
                    raise RuntimeError(
                        str(obj["error"].get("message")
                            or f"codex {method} failed"))
                result = obj.get("result")
                return result if isinstance(result, dict) else {}
            if adapter is not None:
                self._queued_events.extend(adapter.parse(line))

    async def _codex_begin_turn(self, turn: providers.Turn) -> None:
        """Handshake (once per process) + thread start/resume + turn/start.

        Raises before turn/start is sent on any failure, so the caller
        can fall back to exec without duplicating the prompt.
        """
        mode = providers._mode(turn)
        if not self._codex_ready:
            await self._codex_rpc("initialize", {"clientInfo": {
                "name": "atlas-dashboard", "title": "Atlas Dashboard",
                "version": "1"}})
            await self._write_json({"method": "initialized"})
            params = providers.codex_thread_params(turn, mode)
            result: dict[str, Any] | None = None
            if turn.ref:
                try:
                    result = await self._codex_rpc(
                        "thread/resume", {**params, "threadId": turn.ref})
                except RuntimeError as exc:
                    # Thread gone (other machine, pruned rollout...):
                    # start fresh, but say so in the transcript rather
                    # than silently losing the conversation context.
                    log.warning("codex thread/resume failed sid=%s: %s",
                                self.id, exc)
                    self._queued_events.append(providers.Event(
                        "error",
                        text=(f"Previous Codex thread could not be "
                              f"resumed ({exc}); started a new thread.")))
                    result = None
            if result is None:
                result = await self._codex_rpc("thread/start", params)
            thread = result.get("thread") or {}
            tid = str(thread.get("id") or "")
            if not tid:
                raise RuntimeError("codex app-server returned no thread id")
            self._codex_thread = tid
            turn.ref = tid
            # Persist immediately: resume must survive a crashed turn.
            store.update_session(self.id, agent_ref=tid)
            self._codex_ready = True
        # turn/start is fire-and-forget here: its response (and any
        # approval server requests) are read by send()'s main loop.
        self._codex_rpc_seq += 1
        await self._write_json({
            "id": self._codex_rpc_seq, "method": "turn/start",
            "params": providers.codex_turn_params(
                turn, mode, self._codex_thread)})

    def _handle(self, ev: providers.Event, turn_id: str,
                text_parts: list[str]) -> None:
        """Persist one provider event and publish its Atlas frame.

        Deliberately synchronous: events arrive in order and each insert
        must land before the next frame is emitted (seq continuity).
        Per-event SQLite inserts are single-row WAL writes (~sub-ms);
        the one full-transcript scan (dedupe_messages) runs via
        asyncio.to_thread in send()'s finally instead. Do not "fix" this
        by awaiting a thread hop per event — it serialises the whole
        turn behind thread-pool scheduling for no measurable gain.
        """
        if ev.kind == "thinking":
            # Reasoning deltas were parsed by every provider adapter but
            # dropped here, so the UI sat on a bare "Thinking…" spinner
            # with no output for the whole reasoning phase (Kilo models
            # reason long). Forward live as an ephemeral frame; never
            # persisted into the transcript/message text. Whole-block
            # repeats (Claude's assistant record after partial deltas)
            # are de-duped against what already streamed.
            piece = ev.text or ""
            buf = getattr(self, "_thinking_buf", "")
            if buf and piece.startswith(buf):
                piece = piece[len(buf):]
            if piece:
                self._thinking_buf = (buf + piece)[-8000:]
                self._emit("thinking_delta", turn_id,
                           delta=piece[:providers.MAX_TEXT_CHUNK])
            return
        if ev.kind == "text_delta":
            self.streamed = True
            piece = ev.text[:providers.MAX_TEXT_CHUNK]
            if self._text_len < MAX_TURN_TEXT:
                piece = piece[:MAX_TURN_TEXT - self._text_len]
                text_parts.append(piece)
                self._text_len += len(piece)
                self._emit("text_delta", turn_id, delta=piece)
            return
        if ev.kind == "text":
            # A provider that streams partials already emitted this text as
            # deltas; appending it again would double the reply. Only a
            # non-streaming provider's whole-message event becomes a delta.
            if self.streamed:
                return
            self.streamed = True
            piece = ev.text[:MAX_TURN_TEXT]
            text_parts.append(piece)
            self._text_len += len(piece)
            self._emit("text_delta", turn_id,
                       delta=piece[:providers.MAX_TEXT_CHUNK])
            return
        if ev.kind == "tool_use":
            frame = self._emit("tool_use", turn_id, name=ev.name, id=ev.text,
                               arg=(ev.meta or "")[:providers.MAX_TEXT_CHUNK], status="running")
            store.add_event(self.id, "tool_use", name=ev.name, text=ev.text,
                            meta=(ev.meta or "")[:providers.MAX_TEXT_CHUNK], turn_id=turn_id, seq=frame.get("seq"))
            return
        if ev.kind == "tool_result":
            frame = self._emit("tool_result", turn_id, id=ev.text, name=ev.name,
                               status=ev.status, output=(ev.meta or "")[:providers.MAX_TEXT_CHUNK])
            store.add_event(self.id, "tool_result", name=ev.name, text=ev.text,
                            status=ev.status,
                            meta=(ev.meta or "")[:providers.MAX_TEXT_CHUNK],
                            turn_id=turn_id,
                            seq=frame.get("seq"))
            return
        if ev.kind == "approval_request":
            self._register_approval(ev, turn_id)
            return
        if ev.kind == "server_request":
            self._answer_server_request(ev, turn_id)
            return
        if ev.kind == "notice":
            # Atlas-generated transcript note (e.g. folder fallback):
            # visible and persisted like an error row, but it is not a
            # failure and must not poison _last_error / turn status.
            frame = self._emit("notice", turn_id, message=ev.text)
            store.add_event(self.id, "notice", text=ev.text,
                            turn_id=turn_id, seq=frame.get("seq"))
            return
        if ev.kind == "error":
            if ev.text:
                self._last_error = ev.text[:2000]
            frame = self._emit("error", turn_id, message=ev.text)
            store.add_event(self.id, "error", text=ev.text, turn_id=turn_id,
                            seq=frame.get("seq"))
            return
        if ev.kind == "status":
            self._emit("agent_status", turn_id, status=ev.status, meta=ev.meta)
            return
        if ev.kind == "usage":
            # Codex app-server tokenUsage: cumulative total + last
            # request. Baseline = total-last at the first notification
            # of the turn (cumulative before this turn's requests);
            # the done event then carries final_total - baseline.
            try:
                payload = json.loads(ev.meta or "{}")
                total = payload.get("total") or {}
                last = payload.get("last") or {}
                def _f(d: dict, *keys: str) -> int:
                    for k in keys:
                        v = d.get(k)
                        if isinstance(v, (int, float)):
                            return int(v)
                    return 0
                cur = {
                    "input_tokens": _f(total, "inputTokens", "input_tokens"),
                    "output_tokens": _f(total, "outputTokens",
                                         "output_tokens"),
                    "cache_read_tokens": _f(total, "cachedInputTokens",
                                             "cached_input_tokens"),
                }
                if getattr(self, "_usage_baseline", None) is None:
                    self._usage_baseline = {
                        "input_tokens": cur["input_tokens"] - _f(
                            last, "inputTokens", "input_tokens"),
                        "output_tokens": cur["output_tokens"] - _f(
                            last, "outputTokens", "output_tokens"),
                        "cache_read_tokens": cur["cache_read_tokens"] - _f(
                            last, "cachedInputTokens", "cached_input_tokens"),
                    }
                self._usage_latest = cur
            except (ValueError, AttributeError):
                pass
            return
        if ev.kind == "done":
            # meta carries the provider usage JSON (tokens/cost) when the
            # provider reported it; "" stays "" (no invented usage).
            meta = ev.meta or ""
            baseline = getattr(self, "_usage_baseline", None)
            latest = getattr(self, "_usage_latest", None)
            self._usage_baseline = None
            self._usage_latest = None
            if not meta and baseline is not None and latest is not None:
                delta = {k: max(0, latest[k] - baseline[k]) for k in latest}
                if delta["input_tokens"] or delta["output_tokens"]:
                    meta = json.dumps({"usage": {
                        **delta, "cache_creation_tokens": 0}})
            store.add_event(self.id, "done", status=ev.status, turn_id=turn_id,
                            meta=meta, seq=self._last_seq)
            return
        # raw: recorded for diagnostics, never shown as conversation.
        if ev.text and ev.text.strip():
            self._last_raw = ev.text.strip()[:2000]
        store.add_event(self.id, "raw", text=ev.text[:2000], turn_id=turn_id)

    def _answer_server_request(self, ev: providers.Event,
                               turn_id: str) -> None:
        """Answer a Codex server request we do not surface (dynamic tool
        call, user-input prompt, MCP elicitation...). Not answering
        would hang the turn; decline-shaped results where the protocol
        has them, a JSON-RPC error otherwise."""
        try:
            payload = json.loads(ev.meta or "{}")
        except ValueError:
            payload = {}
        method = str(payload.get("method") or ev.name)
        if method == "item/tool/requestUserInput":
            record: dict[str, Any] = {"id": payload.get("rpc_id"),
                                      "result": {"answers": {}}}
        elif method == "mcpServer/elicitation/request":
            record = {"id": payload.get("rpc_id"),
                      "result": {"action": "decline", "content": None}}
        else:
            record = {"id": payload.get("rpc_id"),
                      "error": {"code": -32601,
                                "message": f"{method} is not supported "
                                           "by the Atlas dashboard"}}
        proc = self.proc
        if proc is not None and proc.returncode is None \
                and proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.write((json.dumps(record) + "\n").encode())
            except Exception:  # noqa: BLE001
                log.exception("server request answer failed sid=%s",
                              self.id)
        store.add_event(self.id, "raw",
                        text=f"codex server request {method} declined",
                        turn_id=turn_id)

    # -- approvals ---------------------------------------------------------
    def _register_approval(self, ev: providers.Event, turn_id: str) -> None:
        try:
            payload = json.loads(ev.meta or "{}")
        except ValueError:
            payload = {}
        request_id = str(payload.get("request_id") or ev.text or "")
        if not request_id:
            return
        # Hermes ACP auto-denies after 60s upstream, so its cards
        # carry a shorter timeout_s; Claude/Codex keep the default.
        try:
            timeout = float(payload.get("timeout_s") or APPROVAL_TIMEOUT)
        except (TypeError, ValueError):
            timeout = APPROVAL_TIMEOUT
        timeout = max(5.0, min(timeout, APPROVAL_TIMEOUT))
        expires_at = time.time() + timeout
        sess = store.get_session(self.id) or {}
        agent = str(sess.get("agent") or self._agent() or "")
        cwd = str(self._proc_cwd or sess.get("cwd") or "")
        summary = _approval_summary(payload)
        # Atlas-owned remembered rules: exact action, agent+tool+folder
        # scoped, 30-day expiry, revocable in Security. Dangerous
        # actions are never rememberable and never rule-allowed.
        dangerous = approval_rules.is_dangerous(payload)
        can_always = not dangerous
        if payload.get("can_always") is False:
            can_always = False
        scope = approval_rules.scope_text(agent, summary["tool"], cwd)
        matched = None
        if not dangerous and not payload.get("no_remembered"):
            try:
                matched = approval_rules.match_rule(
                    agent=agent, tool=summary["tool"], payload=payload,
                    cwd=cwd)
            except Exception:  # noqa: BLE001 - rules must never wedge a turn
                log.exception("approval rule match failed sid=%s", self.id)
        entry: dict[str, Any] = {"payload": payload,
                                 "expires_at": expires_at,
                                 "turn_id": turn_id, "timer": None,
                                 "agent": agent, "cwd": cwd,
                                 "tool": summary["tool"],
                                 "rule_id": (matched or {}).get("id", "")}
        self.pending_approvals[request_id] = entry
        # Client frame: summary only. permission_suggestions and the
        # raw input stay server-side; the client sends a decision enum.
        frame = self._emit(
            "approval_request", turn_id, approval_id=request_id,
            tool=summary["tool"], title=summary["title"],
            detail=summary["detail"], reason=summary["reason"],
            can_always=can_always, scope=scope,
            expires_at=int(expires_at))
        store.add_event(
            self.id, "approval_request", name=summary["tool"],
            text=request_id, status="pending",
            meta=json.dumps({**summary, "approval_id": request_id,
                             "can_always": can_always, "scope": scope,
                             "expires_at": int(expires_at)}),
            turn_id=turn_id, seq=frame.get("seq"))
        if matched:
            # Audit trail stays (request + decision events); no card
            # wait, no push. Resolve on the loop so stdin write order
            # matches a manual decision.
            try:
                asyncio.get_running_loop().create_task(
                    self.resolve_approval(request_id, "remembered"))
            except RuntimeError:
                pass
            return
        try:
            entry["timer"] = asyncio.get_running_loop().create_task(
                self._approval_expiry(request_id, timeout))
        except RuntimeError:
            pass
        # Approvals expire (auto-deny), so a closed PWA must hear about
        # them promptly — high urgency, same tag shape as the page-level
        # notification so the two collapse into one on the device.
        # A delegation watcher owns this notification (operator
        # message + push); the card itself is already published above.
        try:
            from ..atlas import watcher as _watcher
            if _watcher.has_active_watch(self.id):
                return
        except Exception:  # noqa: BLE001
            pass
        push.notify_async(
            f"{agent_label(self._agent())} needs approval",
            summary["title"] or summary["detail"]
            or "Tap to review the request",
            tag=f"atlas-approval-{self.id}-{request_id}",
            urgency="high", ttl=max(30, int(timeout)))

    async def _approval_expiry(self, request_id: str,
                               timeout: float = APPROVAL_TIMEOUT) -> None:
        try:
            await asyncio.sleep(timeout)
        except asyncio.CancelledError:
            return
        await self.resolve_approval(request_id, "timeout")

    async def resolve_approval(self, request_id: str,
                               decision: str) -> bool:
        """Answer one pending approval. True when it was pending.

        decision: allow | always | deny | timeout (timeout == deny,
        recorded distinctly so the card can show it expired).
        """
        entry = self.pending_approvals.pop(request_id, None)
        if entry is None:
            return False
        timer = entry.get("timer")
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
        payload = entry["payload"]
        rule_id = str(entry.get("rule_id") or "")
        if decision == "always":
            # Atlas owns the remembered rule (exact, scoped, revocable);
            # the harness itself only ever hears allow-once, so revoking
            # the Atlas rule genuinely revokes the permission.
            try:
                rule = approval_rules.create_rule(
                    agent=str(entry.get("agent") or self._agent()),
                    tool=str(entry.get("tool") or
                             _approval_summary(payload)["tool"]),
                    payload=payload, cwd=str(entry.get("cwd") or ""))
                rule_id = str((rule or {}).get("id") or "")
            except Exception:  # noqa: BLE001
                log.exception("approval rule create failed sid=%s", self.id)
        harness_decision = ("allow" if decision in ("always", "remembered")
                            else decision)
        if payload.get("provider") == "atlas":
            # In-process operator: the loop is awaiting a Future, not
            # reading stdin. Decision vocabulary is unchanged.
            if harness_decision != "allow":
                decision = "timeout" if decision == "timeout" else "deny"
            frame = self._emit("approval_decision", entry["turn_id"],
                               approval_id=request_id, decision=decision)
            store.add_event(self.id, "approval_decision",
                            name=str(payload.get("tool_name") or ""),
                            text=request_id, status=decision,
                            meta=json.dumps({"approval_id": request_id,
                                             "decision": decision,
                                             "rule_id": rule_id}),
                            turn_id=entry["turn_id"], seq=frame.get("seq"))
            fut = entry.get("future")
            if fut is not None and not fut.done():
                fut.set_result(decision)
            return True
        if payload.get("provider") == "hermes":
            if harness_decision not in ("allow", "always"):
                decision = "timeout" if decision == "timeout" else "deny"
            record = providers.hermes_approval_record(payload, harness_decision)
            proc = self.proc
            if proc is not None and proc.returncode is None \
                    and proc.stdin is not None \
                    and not proc.stdin.is_closing():
                try:
                    proc.stdin.write(
                        (json.dumps(record) + "\n").encode())
                    await proc.stdin.drain()
                except Exception:  # noqa: BLE001
                    log.exception("hermes approval write failed sid=%s",
                                  self.id)
            frame = self._emit("approval_decision", entry["turn_id"],
                               approval_id=request_id, decision=decision)
            store.add_event(self.id, "approval_decision",
                            name=str(payload.get("tool_name") or ""),
                            text=request_id, status=decision,
                            meta=json.dumps({"approval_id": request_id,
                                             "decision": decision,
                                             "rule_id": rule_id}),
                            turn_id=entry["turn_id"], seq=frame.get("seq"))
            return True
        if payload.get("provider") == "codex":
            if harness_decision not in ("allow", "always"):
                decision = "timeout" if decision == "timeout" else "deny"
            record = {"id": payload.get("rpc_id"),
                      "result": providers.codex_approval_result(
                          payload, harness_decision)}
            proc = self.proc
            if proc is not None and proc.returncode is None \
                    and proc.stdin is not None \
                    and not proc.stdin.is_closing():
                try:
                    proc.stdin.write(
                        (json.dumps(record) + "\n").encode())
                    await proc.stdin.drain()
                except Exception:  # noqa: BLE001
                    log.exception("codex approval write failed sid=%s",
                                  self.id)
            frame = self._emit("approval_decision", entry["turn_id"],
                               approval_id=request_id, decision=decision)
            store.add_event(self.id, "approval_decision",
                            name=str(payload.get("tool_name") or ""),
                            text=request_id, status=decision,
                            meta=json.dumps({"approval_id": request_id,
                                             "decision": decision,
                                             "rule_id": rule_id}),
                            turn_id=entry["turn_id"], seq=frame.get("seq"))
            return True
        if harness_decision == "allow":
            response: dict[str, Any] = {
                "behavior": "allow",
                "updatedInput": payload.get("input") or {}}
        else:
            decision = "timeout" if decision == "timeout" else "deny"
            response = {"behavior": "deny",
                        "message": ("Approval timed out; action denied."
                                    if decision == "timeout"
                                    else "User denied this action.")}
        # Write the control_response to the provider's stdin. If the
        # process already died the decision is still recorded.
        proc = self.proc
        if proc is not None and proc.returncode is None \
                and proc.stdin is not None and not proc.stdin.is_closing():
            try:
                record = {"type": "control_response",
                          "response": {"subtype": "success",
                                       "request_id": request_id,
                                       "response": response}}
                proc.stdin.write((json.dumps(record) + "\n").encode())
                await proc.stdin.drain()
            except Exception:  # noqa: BLE001
                log.exception("approval response write failed sid=%s",
                              self.id)
        frame = self._emit("approval_decision", entry["turn_id"],
                           approval_id=request_id, decision=decision)
        store.add_event(self.id, "approval_decision",
                        name=str(payload.get("tool_name") or ""),
                        text=request_id, status=decision,
                        meta=json.dumps({"approval_id": request_id,
                                         "decision": decision,
                                         "rule_id": rule_id}),
                        turn_id=entry["turn_id"], seq=frame.get("seq"))
        return True

    async def _deny_all_pending(self, why: str) -> None:
        for request_id in list(self.pending_approvals):
            try:
                await self.resolve_approval(request_id, "deny")
            except Exception:  # noqa: BLE001
                log.exception("deny pending failed sid=%s (%s)",
                              self.id, why)

    def _emit(self, kind: str, turn_id: str, **fields: Any) -> dict:
        stored = hub.publish(self.id, {"t": kind, "sid": self.id,
                                       "turn": turn_id, **fields})
        self._last_seq = int(stored.get("seq") or 0)
        return stored

    def _notify(self, status: str, text: str) -> None:
        # Delegated turn: the watcher delivers one operator-session
        # message + push; a second "finished" here would duplicate it.
        try:
            from ..atlas import watcher as _watcher
            if _watcher.has_active_watch(self.id):
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            if store.get_settings().get("notifications_enabled", "true") != "true":
                return
        except Exception:  # noqa: BLE001
            pass
        kind = "done" if status == "done" else "failed"
        agent = self._agent()
        label = agent_label(agent)
        title = f"{label} finished" if status == "done" else f"{label} failed"
        snippet = " ".join((text or "").split())
        body = snippet[:140] + "…" if len(snippet) > 140 else snippet
        if not body:
            body = "Tap to view the result" if status == "done" \
                else "Tap to see what went wrong"
        n = store.add_notification(kind=kind, title=title, body=body,
                                   agent=agent, session_id=self.id)
        hub.publish_event({"t": "notification", **n})
        # Closed-app path: Web Push to subscribed PWAs. add_notification
        # dedupes identical rows inside 10 minutes and returns the old
        # row — only push for a genuinely new one.
        if n.get("ts", 0) >= int(time.time()) - 5:
            push.notify_async(title, body, tag=f"atlas-turn-{self.id}",
                              urgency="high", ttl=3600)


def notify_sessions_changed(session_id: str = "") -> None:
    """Broadcast a sequenced sessions-changed frame (Stage 4.4).

    Replaces the 10s REST poll as the primary "the list moved" signal:
    the client refetches its current page on receipt. Polling remains
    as a slow safety net for CLI-created sessions (no WS presence).
    Broadcast (not per-stream): session-list membership is dashboard-
    wide under the single-admin model.
    """
    hub.publish_event({"t": "sessions_changed", "sid": session_id})


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
_sessions: dict[str, Session] = {}
_lock = asyncio.Lock()

# Serialises admission per session. The router's is_busy() check and the
# Session's own busy flag are two steps with an await between them, so without
# this two sends in the same tick both pass the guard and interleave.
_admit: dict[str, asyncio.Lock] = {}
_deleting: set[str] = set()
# FIFO follow-up turns sent while a turn is running (send-while-busy).
# Each entry: dict(prompt, attachments, kwargs, message_id). The user
# bubble is persisted at enqueue time so a reload still shows it; the
# turn reuses that row when it starts (no duplicate bubble).
_turn_queues: dict[str, list[dict[str, Any]]] = {}
QUEUE_MAX = 20


def _admit_lock(session_id: str) -> asyncio.Lock:
    lock = _admit.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _admit[session_id] = lock
    return lock


async def get_or_create(session_id: str) -> Session:
    async with _lock:
        s = _sessions.get(session_id)
        if s is None or (s._closed and not s.busy):
            s = Session(session_id)
            _sessions[session_id] = s
        return s


async def try_begin(session_id: str) -> bool:
    """Atomically claim the session for one turn.

    Returns False if a turn is already running, so the caller can answer 409
    instead of letting a second prompt interleave into the same stream.

    The claim is materialised (get_or_create) BEFORE the busy check: for a
    session not yet live in this process (restored row, cold start) the old
    code returned True without creating a Session object, so a second
    concurrent send created its own Session and both admitted — double turn.
    Creating the object under the lock makes the second caller see busy=True.
    """
    async with _admit_lock(session_id):
        if session_id in _deleting:
            return False
        s = await get_or_create(session_id)
        if s.busy or s._closed:
            return False
        s.busy = True
        return True


def release(session_id: str) -> None:
    """Clear the admission flag. The row status is already written by send()."""
    s = _sessions.get(session_id)
    if s is not None:
        s.busy = False


def queued_count(session_id: str) -> int:
    return len(_turn_queues.get(session_id) or [])


async def enqueue_turn(session_id: str, prompt: str,
                       attachments: list[dict[str, Any]] | None = None,
                       **kwargs: Any) -> int:
    """Queue a follow-up turn behind the running one. Returns its
    1-based position, or 0 when the queue is full / session deleting."""
    async with _admit_lock(session_id):
        if session_id in _deleting:
            return 0
        q = _turn_queues.setdefault(session_id, [])
        if len(q) >= QUEUE_MAX:
            return 0
        display = prompt
        if attachments:
            markers = "\n".join(attach_svc.marker(a) for a in attachments)
            display = f"{prompt}\n\n{markers}" if prompt else markers
        msg = store.add_message(session_id, "user", display)
        q.append({"prompt": prompt, "attachments": attachments,
                  "kwargs": kwargs, "message_id": msg["id"]})
        position = len(q)
    hub.publish_stream_event(session_id,
                             {"t": "queued", "sid": session_id,
                              "count": position})
    notify_sessions_changed(session_id)
    return position


async def drain_queue(session_id: str) -> None:
    """Run queued follow-ups FIFO after a turn releases the session.
    Each claims the session exactly like a fresh send; a queued turn
    that fails still drains the next one."""
    while True:
        async with _admit_lock(session_id):
            q = _turn_queues.get(session_id) or []
            if not q or session_id in _deleting:
                return
            s = await get_or_create(session_id)
            if s.busy or s._closed:
                return
            entry = q.pop(0)
            s.busy = True
            remaining = len(q)
        hub.publish_stream_event(session_id,
                                 {"t": "queued", "sid": session_id,
                                  "count": remaining})
        try:
            await send(session_id, entry["prompt"], entry["attachments"],
                       reuse_message_id=entry["message_id"],
                       **entry["kwargs"])
        except Exception:  # noqa: BLE001 - send() writes terminal status
            log.exception("queued turn failed sid=%s", session_id)
        finally:
            release(session_id)


async def forget(session_id: str) -> None:
    """Evict a deleted session's live objects and admission lock.

    Called by the delete route after the DB row is gone; without this the
    _sessions/_admit registries grew one entry per session ever messaged
    (including attacker-chosen ids materialised by try_begin).
    """
    try:
        from ..atlas import watcher as _watcher
        _watcher.cancel_for_session(session_id, "session deleted")
    except Exception:  # noqa: BLE001
        pass
    async with _admit_lock(session_id):
        s = _sessions.pop(session_id, None)
        _admit.pop(session_id, None)
        _turn_queues.pop(session_id, None)
        _deleting.discard(session_id)
        if s is not None:
            await s.close(permanent=True)


async def send(session_id: str, prompt: str,
               attachments: list[dict[str, Any]] | None = None,
               **kwargs: Any) -> dict[str, Any]:
    s = await get_or_create(session_id)
    return await s.send(prompt, attachments, **kwargs)


async def claim_for_rewind(session_id: str) -> bool:
    """Claim the session for the rewind's resend turn.

    Called while the deleting-barrier is still up (so no ordinary
    send can interleave between truncation and resend); unlike
    try_begin it ignores that barrier, which the caller clears once
    the claim lands."""
    async with _admit_lock(session_id):
        s = await get_or_create(session_id)
        if s.busy or s._closed:
            return False
        s.busy = True
        return True


async def reset_process(session_id: str) -> None:
    """Drop the live harness process (rewind: the next turn must not
    resume the pre-truncation conversation from process memory)."""
    s = _sessions.get(session_id)
    if s is None:
        return
    await s.close()
    s._codex_ready = False
    s._codex_thread = ""
    s._hermes_ctx = None
    s._transport = ""
    s._cancel_requested = False
    s._queued_events = []


async def codex_fork_before(session_id: str, prior_user_texts: list[str],
                            target_text: str) -> str | None:
    """True Codex rewind: thread/fork at the last surviving turn.

    Spawns a throwaway app-server, resumes the stored thread, maps
    the dashboard's user messages onto thread turns exactly (see
    rewind.codex_fork_point), forks, and verifies the fork carries
    exactly the surviving turns. Returns the new thread id, or None
    when mapping/verification fails (caller seeds a fresh thread).
    The original thread is never mutated."""
    from . import rewind as rewind_svc

    sess = store.get_session(session_id) or {}
    ref = sess.get("agent_ref") or ""
    adapter = providers.get("codex")
    if not ref or adapter is None or not prior_user_texts:
        return None
    mode = store.session_permission_mode(sess)
    cwd = sess.get("cwd") or folders.home_dir()
    if not os.path.isdir(cwd):
        cwd = folders.home_dir()
    turn = providers.Turn(prompt="", model=sess.get("model", ""),
                          ref=ref, session_id=session_id, cwd=cwd,
                          permission_mode=mode)
    argv = adapter.app_server_argv(turn)  # type: ignore[attr-defined]
    if argv is None:
        return None
    kwargs: dict[str, Any] = {}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=providers.child_env("codex", mode, cwd=cwd), cwd=cwd,
        limit=STREAM_LIMIT, **kwargs)
    seq = 0

    async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal seq
        seq += 1
        rid = seq
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write((json.dumps(
            {"id": rid, "method": method, "params": params}) + "\n"
        ).encode("utf-8"))
        await proc.stdin.drain()
        deadline = time.time() + 45.0
        while time.time() < deadline:
            raw = await asyncio.wait_for(
                proc.stdout.readline(), max(1.0, deadline - time.time()))
            if not raw:
                raise RuntimeError(f"codex app-server exited during {method}")
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("id") == rid and (
                    "result" in obj or "error" in obj):
                if isinstance(obj.get("error"), dict):
                    raise RuntimeError(str(
                        obj["error"].get("message") or f"{method} failed"))
                result = obj.get("result")
                return result if isinstance(result, dict) else {}
            # Notifications / server requests during a fork handshake
            # need no answer: no turn is running on this process.
        raise RuntimeError(f"codex app-server {method} timed out")

    try:
        await rpc("initialize", {"clientInfo": {
            "name": "atlas-dashboard", "title": "Atlas Dashboard",
            "version": "1"}})
        assert proc.stdin is not None
        proc.stdin.write(b'{"method":"initialized"}\n')
        await proc.stdin.drain()
        params = providers.codex_thread_params(turn, mode)
        await rpc("thread/resume", {**params, "threadId": ref})
        read = await rpc("thread/read",
                         {"threadId": ref, "includeTurns": True})
        turns = (read.get("thread") or {}).get("turns") or []
        last_turn_id = rewind_svc.codex_fork_point(
            turns, prior_user_texts, target_text)
        if not last_turn_id:
            log.warning("codex fork mapping refused sid=%s turns=%d prior=%d",
                        session_id, len(turns), len(prior_user_texts))
            return None
        forked = await rpc("thread/fork", {
            **params, "threadId": ref, "lastTurnId": last_turn_id})
        new_ref = str((forked.get("thread") or {}).get("id") or "")
        if not new_ref:
            return None
        verify = await rpc("thread/read",
                           {"threadId": new_ref, "includeTurns": True})
        fork_turns = (verify.get("thread") or {}).get("turns") or []
        if len(fork_turns) != len(prior_user_texts):
            log.warning("codex fork verify failed sid=%s fork_turns=%d prior=%d",
                        session_id, len(fork_turns), len(prior_user_texts))
            return None
        return new_ref
    except Exception as exc:  # noqa: BLE001 - caller falls back to seeding
        log.warning("codex fork failed sid=%s: %s", session_id, exc)
        return None
    finally:
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        if proc.returncode is None:
            _kill_tree(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), 2.0)
            except Exception:  # noqa: BLE001
                _kill_tree(proc, getattr(signal, "SIGKILL", signal.SIGTERM))


async def resolve_approval(session_id: str, request_id: str,
                           decision: str) -> bool:
    """Answer a pending approval on a live session (owner-checked by
    the caller). False when nothing matching is pending."""
    s = _sessions.get(session_id)
    if s is None:
        return False
    return await s.resolve_approval(request_id, decision)


def pending_approvals(session_id: str) -> list[str]:
    s = _sessions.get(session_id)
    return list(s.pending_approvals) if s else []


async def cancel(session_id: str) -> bool:
    """Cancel the in-flight turn's process TREE. True if one was running."""
    # User/operator cancel ends any delegation watch on this session:
    # no background "failed" report for a turn they stopped themselves.
    try:
        from ..atlas import watcher as _watcher
        _watcher.cancel_for_target(session_id, "turn cancelled")
    except Exception:  # noqa: BLE001
        pass
    s = _sessions.get(session_id)
    if s is None:
        return False
    # A pending approval must not outlive the cancel: deny first so
    # the card resolves and the provider is not left blocked.
    await s._deny_all_pending("cancelled")
    task = s._turn_task
    if s.busy and task is not None and not task.done() \
            and s._agent() == "atlas":
        s._cancel_requested = True
        task.cancel()
        return True
    proc = s.proc
    if proc is not None and proc.returncode is None:
        s._cancel_requested = True
        _kill_tree(proc, signal.SIGTERM)
        return True
    if s.busy:
        # Turn admitted but process not spawned yet: flag it so _spawn
        # kills the tree immediately (delete-during-turn race). Report
        # False: no live process was signalled.
        s._cancel_requested = True
    return False


def mark_deleting(session_id: str) -> None:
    """Bar new turns while a delete waits for the current turn to end."""
    _deleting.add(session_id)
    _turn_queues.pop(session_id, None)


def clear_deleting(session_id: str) -> None:
    _deleting.discard(session_id)


async def cancel_and_wait(session_id: str, timeout: float = 30.0) -> bool:
    """Cancel any in-flight turn and wait until it fully unwinds.

    Delete must not remove the row under a running turn: the turn's
    finally-block would then write status/messages for a deleted session
    (orphan resurrection). Returns True when the session is idle.
    """
    await cancel(session_id)
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = _sessions.get(session_id)
        if s is None or not s.busy:
            return True
        # Escalate if TERM was ignored.
        if s.proc is not None and s.proc.returncode is None \
                and time.time() > deadline - timeout + 5:
            _kill_tree(s.proc, getattr(signal, "SIGKILL", signal.SIGTERM))
        await asyncio.sleep(0.02)
    s = _sessions.get(session_id)
    return s is None or not s.busy


def busy_ids() -> list[str]:
    return [sid for sid, s in _sessions.items() if s.busy]


def is_busy(session_id: str) -> bool:
    s = _sessions.get(session_id)
    return bool(s and s.busy)


async def reap_idle(now: float | None = None,
                    idle_seconds: float | None = None) -> list[str]:
    """Close harness processes idle past the limit. Returns reaped ids.

    Busy sessions and pending approvals are never touched. The Session
    object and persisted agent_ref survive, so the next send respawns
    and resumes the same conversation.
    """
    limit = HARNESS_IDLE_SECONDS if idle_seconds is None else idle_seconds
    if limit <= 0:
        return []
    now = time.monotonic() if now is None else now
    reaped = []
    for sid, s in list(_sessions.items()):
        if (s.busy or s.pending_approvals or s.proc is None
                or s.proc.returncode is not None
                or now - s._last_active < limit):
            continue
        await s.close()
        s._codex_ready = False
        s._codex_thread = ""
        s._hermes_ctx = None
        s._transport = ""
        s._queued_events = []
        reaped.append(sid)
        log.info("reaped idle harness sid=%s idle=%.0fs", sid,
                 now - s._last_active)
    return reaped


async def close_all() -> None:
    for s in list(_sessions.values()):
        await s.close(permanent=True)
    _sessions.clear()
    _admit.clear()
    _deleting.clear()


def running_ids() -> list[str]:
    return list(_sessions)