> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Real-time Events & Notifications

## Transport: one multiplexed WebSocket

`GET /api/chat/ws` (upgrade). Browsers send cookies on the upgrade, so the
handshake validates the session the same way REST does; unauthenticated or
cross-origin upgrades are rejected with close code 1008. The socket is then
re-validated every 30 s so a revoked session cannot keep a live stream open.

One socket per tab multiplexes every session and terminal the tab is showing.

## Delivery contract

Every chat frame carries:

- `seq` — per-stream, monotonic from 1
- `id` — globally unique for that stream (`"<sid>:<seq>"`)

A client that reconnects sends the last `seq` it applied:

```json
{ "t": "subscribe", "sid": "…", "after": 42 }
```

The hub replays every retained frame newer than `after` (512 frames per
stream). If the client fell behind the retained window, or the hub had to
drop its queue, the client receives `{"t":"resync"}` and refetches the
authoritative transcript from `GET /api/chat/sessions/{id}`.

Delivery is therefore **at-least-once and idempotent**: the client drops any
frame whose `seq` it has already applied, so a replayed frame is never
rendered twice and a dropped frame is always recoverable.

Terminal frames are raw PTY bytes, not events. They are written straight to
xterm and are not sequenced.

## Wire protocol (JSON frames)

Server→client:

```json
{"t":"text_delta","sid":"…","seq":3,"id":"…","delta":"…"}
{"t":"tool_use","sid":"…","seq":4,"id":"…","name":"Read","id":"call_1","arg":"/etc/hostname","status":"running"}
{"t":"tool_result","sid":"…","seq":5,"id":"…","name":"Read","status":"ok","output":"…"}
{"t":"agent_status","sid":"…","seq":6,"status":"active","meta":"init"}
{"t":"error","sid":"…","seq":7,"message":"…"}
{"t":"status","sid":"…","status":"active"}     // turn lifecycle — SEQUENCED into the stream ring (shipped; replays to late subscribers)
{"t":"snapshot","sid":"…","after":42}          // refetch from seq 42
{"t":"terminal_output","tid":"…","data":"…"}
{"t":"terminal_exit","tid":"…","code":0}
{"t":"notification","id":"…","kind":"done","agent":"claude","sid":"…",
 "title":"Session completed","body":"…","ts":…}
{"t":"resync"}                                  // client is behind: refetch
```

Client→server:

```json
{"t":"subscribe","sid":"…","after":42}
{"t":"unsubscribe","sid":"…"}
{"t":"terminal_input","tid":"…","data":"…"}
{"t":"terminal_resize","tid":"…","cols":80,"rows":24}
{"t":"ping"}
```

## What is _not_ a frame

Provider tool payloads, system prompts, developer instructions, skill and
workflow envelopes, and raw CLI notices never reach the conversation. They are
normalised into `tool_use` / `tool_result` activity rows, or recorded as `raw`
events for diagnostics. Only assistant-authored prose becomes `text_delta`.

## Ordering

`seq` is assigned by the hub at publish time, in the same order the runtime
persists the event, so a reconnecting client sees exactly the order the agent
produced. Messages and activity rows are merged client-side by timestamp, with
activity rows breaking ties in stream order.
