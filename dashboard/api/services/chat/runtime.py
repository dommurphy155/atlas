"""Session runtime — owns agent processes and turns them into Atlas events.

One :class:`Session` per chat session. A session keeps its provider process
alive across turns where the CLI supports it (Claude Code's stream-json input
mode), so a conversation is a real continuing process rather than a fresh
one-shot per message. Providers that are one-shot per invocation (Codex) are
re-spawned with ``resume`` and the persisted provider ref.

Guarantees
----------
* **One turn at a time per session.** A second send while a turn is running is
  refused by the caller (409), never interleaved into the same stream.
* **Every turn terminates.** ``finally`` always writes a terminal status, so a
  crashed turn cannot leave the row ``active`` and wedge the composer.
* **Ordering.** Events are persisted with a per-session sequence number and
  published with the hub's own seq, so a reconnecting client can resume.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from . import providers, store
from .events import hub

log = logging.getLogger("atlas.chat")

# How long to wait for the first byte before deciding the CLI is wedged.
FIRST_BYTE_TIMEOUT = 180.0
# How long a turn may sit idle *after* it started producing output. A long tool
# run legitimately pauses the stream, so this is deliberately generous — but it
# is not infinite, or a wedged process would hang the turn forever.
IDLE_TIMEOUT = 600.0
# Grace period after the provider closes stdin before we kill it.
EXIT_GRACE = 5.0


class Session:
    """A live agent conversation bound to one chat session row."""

    def __init__(self, session_id: str) -> None:
        self.id = session_id
        self.proc: asyncio.subprocess.Process | None = None
        self.turn_id = ""
        self.busy = False
        self._wake: asyncio.Event | None = None
        self._closed = False
        self.streamed = False
        self._last_seq = 0

    # -- process lifecycle -------------------------------------------------
    async def _spawn(self, turn: providers.Turn) -> list[str] | None:
        adapter = providers.get(self._agent())
        if adapter is None:
            return None
        # A persistent process from the previous turn is still running and
        # already has the conversation loaded: reuse it, never spawn a second.
        if (self.proc is not None and self.proc.returncode is None
                and not adapter.one_shot):
            return []
        argv = adapter.argv(turn)
        if argv is None:
            return None
        # Never spawn in a directory the unit made read-only: an agent that
        # cannot write reports EROFS on every tool call. The workspace is the
        # one tree the unit declares writable.
        cwd = turn.cwd or providers.agent_workspace()
        self.proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=providers.child_env(self._agent()),
            cwd=cwd,
        )
        return argv

    def _agent(self) -> str:
        sess = store.get_session(self.id) or {}
        return sess.get("agent", "")

    def _wakeup(self) -> None:
        if self._wake is not None:
            self._wake.set()

    async def close(self) -> None:
        self._closed = True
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
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001
                pass

    # -- one turn ----------------------------------------------------------
    async def send(self, prompt: str) -> dict[str, Any]:
        """Run one turn to completion, streaming events as they arrive."""
        started = time.time()
        sess = store.get_session(self.id)
        if sess is None:
            return {"ok": False, "error": "unknown session"}
        adapter = providers.get(sess["agent"])
        if adapter is None:
            return {"ok": False, "error": f"unknown agent {sess['agent']}"}

        turn_id = f"{self.id}-{int(started * 1000)}"
        self.turn_id = turn_id
        self.streamed = False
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

        # Persist the user's message verbatim — it is the only user bubble.
        store.add_message(self.id, "user", prompt)

        ref = sess.get("agent_ref", "")
        turn = providers.Turn(prompt=prompt, model=sess.get("model", ""),
                              ref=ref, session_id=self.id,
                              cwd=sess.get("cwd", ""))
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

        try:
            argv = await self._spawn(turn)
            if argv is None:
                raise RuntimeError(f"{adapter.display} binary not found on PATH")
            assert self.proc is not None and self.proc.stdout is not None
            reused = argv == []
            if reused:
                # Reused the live process: just write the next user record.
                await self._write_user(turn.prompt)
            if not reused and adapter.one_shot:
                # One-shot CLIs treat an open stdin pipe as "more input is
                # coming" and block. Close it so they run the prompt and exit.
                if self.proc.stdin is not None:
                    try:
                        self.proc.stdin.close()
                    except Exception:  # noqa: BLE001
                        pass
            elif not reused:
                await self._write_user(turn.prompt)
            # NOTE: busy stays True for the whole turn. It means "a turn is in
            # flight", not "a process is alive" — the process outliving the turn
            # is normal for a persistent provider. Clearing it here let a second
            # send claim the session and interleave into the same stdin.
            while True:
                budget = FIRST_BYTE_TIMEOUT if not got_any else IDLE_TIMEOUT
                try:
                    raw = await asyncio.wait_for(self.proc.stdout.readline(),
                                                 budget)
                except asyncio.TimeoutError:
                    if got_any:
                        # The process is alive but this turn never completed:
                        # treat it as a failed turn, not a wedged one.
                        raise RuntimeError(
                            f"{adapter.display} turn did not complete") from None
                    raise RuntimeError(
                        f"{adapter.display} produced no output for "
                        f"{int(FIRST_BYTE_TIMEOUT)}s") from None
                except ValueError:
                    raw = await self.proc.stdout.read(providers.MAX_TEXT_CHUNK)
                    if not raw:
                        break
                if not raw:
                    break
                got_any = True
                if first_byte is None:
                    first_byte = time.time()
                for ev in adapter.parse(raw.decode("utf-8", "replace")):
                    if ev.ref:
                        ref_seen = ev.ref
                    self._handle(ev, turn_id, text_parts)
                    if ev.kind == "done":
                        saw_done = True
                        status = ev.status or status
                        if ev.text:
                            error_text = ev.text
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
                    try:
                        self.proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        rc = await self.proc.wait()
                    except Exception:  # noqa: BLE001
                        rc = -1
            else:
                rc = self.proc.returncode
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
            # A persistent (stream-json input) process stays alive to serve the
            # next turn — closing stdin here would end the conversation. It is
            # closed by close()/close_all() at shutdown or on cancel.
            if adapter.one_shot or status == "failed":
                await self.close()
            self.busy = False
            if rc is not None and rc != 0 and status == "done":
                status = "failed"
            if status == "done" and error_text:
                status = "failed"
            if status == "failed" and not error_text:
                error_text = f"provider exited with code {rc}"
                store.add_event(self.id, "error", text=error_text,
                                turn_id=turn_id)
            assistant = "".join(text_parts).strip()
            if assistant:
                store.add_message(self.id, "assistant", assistant)
            # Full-transcript dedupe is a scan+delete over the whole
            # session history; run it off the event loop so a long
            # transcript cannot stall every other request/tab.
            await asyncio.to_thread(store.dedupe_messages, self.id)
            # add_message already moved updated_at; make sure a turn that
            # produced no text still counts as activity.
            store.touch(self.id)
            store.update_session(self.id, status=status, agent_ref=ref_seen,
                                 turn_id="")
            hub.publish_stream_event(self.id,
                                     {"t": "status", "sid": self.id, "status": status,
                                      "turn": turn_id})
            notify_sessions_changed(self.id)
            self._notify(status, assistant or error_text)

        return {"ok": status == "done", "status": status,
                "session_id": self.id, "turn_id": turn_id,
                "first_byte_ms": int((first_byte - started) * 1000)
                if first_byte else None,
                "total_ms": int((time.time() - started) * 1000),
                "ref": ref_seen, "error": error_text}

    async def _write_user(self, prompt: str) -> None:
        """Hand one user record to a stream-json input process."""
        assert self.proc is not None and self.proc.stdin is not None
        record = {"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": prompt}]}}
        self.proc.stdin.write((json.dumps(record) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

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
        if ev.kind == "text_delta":
            self.streamed = True
            text_parts.append(ev.text)
            self._emit("text_delta", turn_id, delta=ev.text)
            return
        if ev.kind == "text":
            # A provider that streams partials already emitted this text as
            # deltas; appending it again would double the reply. Only a
            # non-streaming provider's whole-message event becomes a delta.
            if self.streamed:
                return
            self.streamed = True
            text_parts.append(ev.text)
            self._emit("text_delta", turn_id, delta=ev.text)
            return
        if ev.kind == "tool_use":
            frame = self._emit("tool_use", turn_id, name=ev.name, id=ev.text,
                               arg=ev.meta, status="running")
            store.add_event(self.id, "tool_use", name=ev.name, text=ev.text,
                            meta=ev.meta, turn_id=turn_id, seq=frame.get("seq"))
            return
        if ev.kind == "tool_result":
            frame = self._emit("tool_result", turn_id, id=ev.text, name=ev.name,
                               status=ev.status, output=ev.meta)
            store.add_event(self.id, "tool_result", name=ev.name, text=ev.text,
                            status=ev.status, meta=ev.meta, turn_id=turn_id,
                            seq=frame.get("seq"))
            return
        if ev.kind == "error":
            frame = self._emit("error", turn_id, message=ev.text)
            store.add_event(self.id, "error", text=ev.text, turn_id=turn_id,
                            seq=frame.get("seq"))
            return
        if ev.kind == "status":
            self._emit("agent_status", turn_id, status=ev.status, meta=ev.meta)
            return
        if ev.kind == "done":
            store.add_event(self.id, "done", status=ev.status, turn_id=turn_id,
                            seq=self._last_seq)
            return
        # raw: recorded for diagnostics, never shown as conversation.
        store.add_event(self.id, "raw", text=ev.text[:2000], turn_id=turn_id)

    def _emit(self, kind: str, turn_id: str, **fields: Any) -> dict:
        stored = hub.publish(self.id, {"t": kind, "sid": self.id,
                                       "turn": turn_id, **fields})
        self._last_seq = int(stored.get("seq") or 0)
        return stored

    def _notify(self, status: str, text: str) -> None:
        try:
            if store.get_settings().get("notifications_enabled", "true") != "true":
                return
        except Exception:  # noqa: BLE001
            pass
        kind = "done" if status == "done" else "failed"
        title = "Session completed" if status == "done" else "Session error"
        body = text[:140] + "…" if len(text) > 140 else text
        n = store.add_notification(kind=kind, title=title, body=body,
                                   agent=self._agent(), session_id=self.id)
        hub.publish_event({"t": "notification", **n})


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


def _admit_lock(session_id: str) -> asyncio.Lock:
    lock = _admit.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _admit[session_id] = lock
    return lock


async def get_or_create(session_id: str) -> Session:
    async with _lock:
        s = _sessions.get(session_id)
        if s is None:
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
        s = await get_or_create(session_id)
        if s.busy:
            return False
        s.busy = True
        return True


def release(session_id: str) -> None:
    """Clear the admission flag. The row status is already written by send()."""
    s = _sessions.get(session_id)
    if s is not None:
        s.busy = False


async def forget(session_id: str) -> None:
    """Evict a deleted session's live objects and admission lock.

    Called by the delete route after the DB row is gone; without this the
    _sessions/_admit registries grew one entry per session ever messaged
    (including attacker-chosen ids materialised by try_begin).
    """
    async with _admit_lock(session_id):
        s = _sessions.pop(session_id, None)
        _admit.pop(session_id, None)
        if s is not None:
            await s.close()


async def send(session_id: str, prompt: str) -> dict[str, Any]:
    s = await get_or_create(session_id)
    return await s.send(prompt)


async def cancel(session_id: str) -> bool:
    s = _sessions.get(session_id)
    if s is None or s.proc is None or s.proc.returncode is None:
        return False
    try:
        s.proc.terminate()
    except Exception:  # noqa: BLE001
        return False
    return True


def busy_ids() -> list[str]:
    return [sid for sid, s in _sessions.items() if s.busy]


def is_busy(session_id: str) -> bool:
    s = _sessions.get(session_id)
    return bool(s and s.busy)


async def close_all() -> None:
    for s in list(_sessions.values()):
        await s.close()
    _sessions.clear()
    _admit.clear()


def running_ids() -> list[str]:
    return list(_sessions)