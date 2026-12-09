> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Cross-Platform Strategy

Non-negotiable: Windows, macOS, Linux. A `Platform` abstraction isolates the
OS-specific parts so feature code has few conditionals.

## Differences that matter

| Concern            | Linux                       | macOS         | Windows                                            |
| ------------------ | --------------------------- | ------------- | -------------------------------------------------- |
| PTY                | `pty.openpty()` + `os.fork` | same as Linux | **ConPTY** (Win10 1809+) via `pywinpty` / `winpty` |
| Shell              | `$SHELL` / bash             | zsh/bash      | `pwsh` / `powershell.exe` / `cmd.exe`              |
| Signals            | SIGTERM/SIGKILL             | same          | `TerminateProcess`, no POSIX signals               |
| Resize             | `fcntl` + `TIOCSWINSZ`      | same          | ConPTY `set_size`                                  |
| Paths              | `/`                         | `/`           | `\`; drive letters; `%APPDATA%`/`%LOCALAPPDATA%`   |
| Agent install dirs | `~/.local/bin`, `~/.claude` | same          | `%APPDATA%\npm`, `%USERPROFILE%\.claude`           |
| Process groups     | `start_new_session`         | same          | `creationflags=CREATE_NEW_PROCESS_GROUP`           |
| Service mgmt       | systemd-user / tmux / nohup | launchd       | Task Scheduler                                     |

The codebase already handles paths/install dirs in `atlas/bin/harness/*` and
`setup/_supervisor.py` (`data_dir_override`, `_resolve_install_dir`,
`make_windows_shim`). Chat reuses those.

## Abstraction: `services/platform.py`

```python
class Platform(Protocol):
    def spawn_pty(self, shell: str, cwd: str, cols: int, rows: int) -> Pty: ...
    def shell_defaults(self) -> list[str]: ...          # candidate shells
    def kill_tree(self, pid: int) -> None: ...           # signal or TerminateProcess
# implementations: PosixPty (pty.openpty + fork), WindowsPty (pywinpty/ConPTY)
def get_platform() -> Platform: ...                      # picks by os.name
```

Feature code calls `get_platform().spawn_pty(...)` — one branch to write, two
implementations.

## Windows PTY dependency

POSIX uses stdlib `pty`/`termios` (no new dep). Windows needs ConPTY:

- Preferred: `pywinpty` (maintained, ships ConPTY bindings).
- It's an **optional** dependency: on POSIX it isn't installed; on Windows the
  terminal feature requires it and reports a clear "install pywinpty" message
  if absent. Graceful degradation: agent chat works without a local terminal.

## Agent invocation is cross-platform

`claude`, `codex`, `hermes` are launched via `shutil.which` (already used in
adapters). On Windows they're `.cmd`/`.exe` shims; `create_subprocess_exec`
resolves them. `CODEX_NON_INTERACTIVE=1` and non-TTY stdin are set uniformly.

## Testing the abstraction

- CI runs Linux natively.
- macOS: documented, unit-tested via the `Platform` interface (PosixPty shared
  with Linux). Manual verification required for launchd/PTY on real hardware.
- Windows: `WindowsPty` unit-tested with a mock ConPTY; documented as requiring
  manual verification on a real Windows host. **We will not claim verified
  Windows PTY without hardware evidence** — open-questions tracks this.

## Risks

- ConPTY availability (<Win10 1809) → terminals disabled, chat still works,
  clear message.
- `pywinpty` wheel availability per Python/arch → document install path.
- Path separators in cwd handling → normalise with `pathlib` everywhere.
