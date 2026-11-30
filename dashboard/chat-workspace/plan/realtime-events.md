# Real-time Events & Notifications

## Transport: one multiplexed WebSocket

`GET /api/chat/ws` (upgrade). Browsers send cookies on the upgrade, so the
handshake validates the session the same way REST does (re-check
`require_session` semantics against the WS request; reject unauthenticated
upgrades with close code 1008). Origin checked against `ALLOWED_HOSTS`.

Why one socket: a browser tab may have many sessions + terminals open; one
socket per tab multiplexes them, simpler than N sockets, and easy to
authorise once.

## Wire protocol (JSON frames)

Server→client:

```json
{"t":"output","sid":"…","delta":"…"}          // agent or terminal output
{"t":"status","sid":"…","status":"active"}    // session status
{"t":"terminal_output","tid":"…","data":"…"}  // base64 PTY bytes
{"t":"terminal_exit","tid":"…","code":0}
{"t":"notification","id":"…","kind":"done","agent":"claude","sid":"…",
 "title":"Session completed","body":"…","ts":…}
{"t":"resync","sid":"…"}                       // client should refetch buffer
```

Client→server:

```json
{"t":"subscribe","sid":"…"} / {"t":"subscribe","tid":"…"}
{"t":"terminal_input","tid":"…","data":"…"}
{"t":"terminal_resize","tid":"…","rows":24,"cols":80}
{"t":"ping"}
```

## Event hub (`services/event_hub.py`)

- `publish(event)`: fan out to subscribed clients.
- Per-client bounded `asyncio.Queue` (e.g. 1000). On overflow: drop oldest,
  emit `resync` so the client re-fetches a snapshot (keeps memory bounded).
- Ring buffer per sid/tid (last N KB) so `subscribe` first returns a snapshot
  then live deltas — reconnection shows recent output immediately.
- Thread-safe publishing: agent subprocess readers run in the asyncio loop;
  terminal reader threads marshal via `loop.call_soon_threadsafe`.

## Notifications

- Generated on status transitions in `chat_service` / `terminal_service`:
  done, failed, awaiting_input, terminal_exit, disconnected.
- Persisted (`notification` table) so the badge survives reload.
- `POST /api/chat/notifications/read {ids?|all}` marks read.
- Deep-link: notification carries `agent` + `sid`; the frontend clicking it
  routes to that agent + session tab.

## Reliability

- Client auto-reconnect with backoff; on reconnect, re-`subscribe` and replay
  buffers (server sends snapshot).
- Server heartbeat (`ping`) every ~25s; dead sockets pruned.
- Backpressure guarded so one slow client can't stall the hub for others.
- No event is lost for the _active_ session because the DB holds completed
  messages and the ring buffer holds recent deltas.

## Do-not-assume

Agent "completion" is derived from the child process exit + protocol terminal
event, never from a heuristic on output text. This avoids false "done" states.
