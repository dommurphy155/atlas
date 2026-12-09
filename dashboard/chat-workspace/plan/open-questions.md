> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Open Questions / To Verify

Assumptions that could change the design; resolved during implementation and
the doc updated.

## RESOLVED during implementation (Phase 0–5)

- **#2 Claude stream-json** — VERIFIED. `claude -p "…" --output-format
stream-json --verbose` streams; parser extracts `assistant` text and
  `session_id`. Real turn returned "working" end-to-end.
- **#6 xterm.js + CSP** — VERIFIED. xterm@5.3.0 + xterm-addon-fit build
  cleanly; `connect-src 'self'` covers the same-origin WS; added
  `worker-src 'self'` defensively.
- **#7 WS + middleware** — IMPLEMENTED as predicted: `@app.middleware("http")`
  does not run for WS; session + Origin validated inside the WS endpoint.
  Verified `{"t":"pong"}` round-trip under an authenticated TestClient.
- **PTY (POSIX)** — VERIFIED. `echo HELLO_PTY` round-trips through a real
  bash PTY; reader thread streams to the event hub.

## Still open (v1 ships with these documented, not hidden)

1. **`hermes serve` HTTP API** — not probed. v1 uses `hermes -z` per message
   (verified working path). Upgrade later if `serve` exposes JSON.
2. **Codex `exec --json` field names** — parser covers common keys
   (`text/delta/content/message` + `item`) with a plain-text fallback; a real
   Codex turn should be sampled to confirm exact keys.
3. **Windows ConPTY** — `WindowsPlatform` implemented against `pywinpty`; NOT
   hardware-verified. Requires a real Windows host. Documented as such.
4. **Resume reliability** — `agent_ref` captured from stream `session_id`;
   `--resume`/`exec resume` wired. Round-trip not yet exercised across
   restarts on every agent.
5. **Concurrency caps** 8 sessions / 6 terminals — heuristic defaults.
6. **Per-turn spawn vs persistent agent** — v1 is per-turn headless (robust,
   simple). Revisit if latency matters.

## Architectural assumptions (unchanged)

- Single-process FastAPI/uvicorn hosts WS + async subprocesses + PTYs.
- Admin/localhost trust model; terminal = shell-equivalent, gated by re-auth.
- Additive DB tables (`IF NOT EXISTS`) don't disturb existing schema.
