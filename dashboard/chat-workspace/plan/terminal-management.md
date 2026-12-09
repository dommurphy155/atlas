> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Terminal Management (PTY)

Real PTYs only. A "terminal" is a genuine shell process attached to a
pseudo-terminal; the browser renders it with a terminal emulator (client-side
render of server-side PTY bytes).

## Backend `services/terminal_service.py`

### Spawn (POSIX)

```python
master, slave = pty.openpty()
pid = os.fork()  # or subprocess with pty as stdio
# child: os.setsid(); dup slave→0,1,2; exec(shell)
```

Simpler & safer: `subprocess.Popen(shell, stdin=slave, stdout=slave,
stderr=slave, preexec_fn=os.setsid, cwd=...)` then read/write `master`.

### Spawn (Windows)

`pywinpty` `PtyProcess.spawn(shell, dimensions=(rows, cols), cwd=...)`.
Read via a reader thread; write via `write()`; resize via `set_size(rows, cols)`.

### Stream

- One async reader task per terminal drains the master fd → `event_hub`
  broadcast `{type:"terminal_output",terminal_id,data}` (base64 or raw bytes).
- Ring buffer (e.g. 64 KB) per terminal for reconnect snapshots.
- Input: `POST /api/chat/ws` message `{type:"terminal_input",terminal_id,data}`
  → write to master fd.

### Resize

`{type:"terminal_resize",terminal_id,rows,cols}` → `fcntl.ioctl(master,
termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))` (POSIX) /
`set_size` (Windows).

### Lifecycle

- Terminals live in-memory keyed by id, independent of WS clients → closing a
  browser tab does NOT kill the shell (matches the requirement "switching tabs
  without losing processes").
- `DELETE /api/chat/terminals/{id}` kills the process group and frees fds.
- On dashboard shutdown, all PTY children are terminated (reap).
- Idle reap: terminals with no client AND no output for `terminal_idle_minutes`
  can be reclaimed (config), default off.

## Isolation & limits

- Each terminal: own fd pair, own process group.
- `terminal_max` (default 6) concurrent terminals; exceeding → rejected.
- cwd restricted to allowed roots? — v1 allows any cwd the dashboard user can
  access (the dashboard already runs as that user and can start the proxy). We
  document this as **equivalent to shell access for an authenticated admin**
  and gate it behind re-auth (see security.md).

## Frontend

- Terminal tab renders an `xterm.js` instance (add `xterm` + `xterm-addon-fit`
  to the web bundle — a genuine emulator, client-side render only).
- WebSocket sends/receives terminal frames; `fit` addon computes rows/cols and
  sends resize.
- No simulation: the bytes come from the real PTY.

## Cross-platform

PTY creation/branching lives entirely in `services/platform.py`; this module
calls the abstraction. See cross-platform.md.

## Degradation

- Windows without ConPTY/pywinpty → terminals unavailable; Chat still works.
- Missing shell → fall back through `shell_defaults()` candidates.
