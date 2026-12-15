"""Atlas TUI v1 — terminal-only dashboard (Textual).

Same six destinations as the web dashboard, grouped the same way, in the
same near-black / matte-orange theme. Independent of the web dashboard:
locally it reads Atlas state directly; Chat launches the native
harness TUIs (claude/codex/hermes), Multi-Chat runs in-process
(see tui/local.py) — no dashboard service, account, or password needed.
ATLAS_TUI_URL switches to remote dashboard HTTP mode. Keyboard-first.

Navigation is arrow-keys + Enter only: Up/Down move, Enter opens/
selects/sends, Left/Right switch panels (and harness), Esc/Backspace
go back to the sidebar. Number/letter shortcuts (1-7, r, a/d, x, q)
remain as extras; nothing requires them.
"""
from __future__ import annotations

from typing import Any

from textual import on, work
from textual.binding import Binding
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (Button, ContentSwitcher, DataTable, Footer,
                             Header, Input, Label, ListItem, ListView,
                             OptionList, RichLog, Static)
from textual.widgets.option_list import Option

from .launcher import launch_spec
from .local import make_backend
from . import room_render as rr

HARNESSES = ("claude", "codex", "hermes")
HARNESS_LABEL = {"claude": "Claude", "codex": "Codex", "hermes": "Hermes"}
AGENT_COLOUR = {"hermes": "#d9a520", "claude": "#c97a52", "codex": "#f4ede3",
                "dominic": "#e8e3da", "user": "#e8e3da", "human": "#e8e3da",
                "system": "#8a7f72"}

# (group, [(pane_id, label), ...]) — mirrors the web sidebar grouping.
NAV: list[tuple[str, list[tuple[str, str]]]] = [
    ("INFRASTRUCTURE", [("overview", "Overview")]),
    ("WORKSPACE", [("chat", "Chat"), ("room", "Multi-Chat")]),
    ("CONFIGURATION", [("providers", "Providers & Routing"),
                       ("settings", "System Settings")]),
    ("OBSERVABILITY", [("monitoring", "Monitoring")]),
    ("ACCOUNT", [("security", "Security & Account")]),
]
PANE_ORDER = [pid for _, items in NAV for pid, _ in items]


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None or value == "":
        return "—"
    return f"{value}{suffix}"


def _bar(value: float, peak: float, width: int = 18) -> str:
    if peak <= 0:
        return "-" * width
    filled = max(0, min(width, round(width * value / peak)))
    return "#" * filled + "-" * (width - filled)


class AtlasTUI(App):
    # No command palette: its id-less CommandInput stole focus on
    # iPad SSH and crashed the arrow router (fid=None). Arrows+Enter
    # is the whole interface; palette adds nothing here.
    ENABLE_COMMAND_PALETTE = False
    TITLE = "Atlas"
    SUB_TITLE = "terminal dashboard"
    CSS = """
    Screen { background: #050303; color: #e8e3da; }
    Header { background: #0d0906; color: #e07b39; }
    Footer { background: #0d0906; color: #8a7f72; }
    #body { height: 1fr; }
    #sidebar { width: 30; background: #0d0906; border-right: ascii #2a1c11;
               padding: 1 1; }
    #sidebar OptionList { background: #0d0906; border: none; height: 1fr; }
    #sidebar .group { color: #8a7f72; text-style: bold; padding: 1 0 0 1; }
    OptionList > .option-list--option-highlighted { background: #2a1c11;
               color: #f0a35e; }
    #main { width: 1fr; padding: 1 2; }
    .pane-title { color: #f0a35e; text-style: bold; padding-bottom: 1; }
    .card { border: ascii #2a1c11; background: #0d0906; padding: 1 2;
            margin-bottom: 1; }
    .card-title { color: #8a7f72; text-style: bold; }
    .big { color: #f4ede3; text-style: bold; }
    .dim { color: #8a7f72; }
    .accent { color: #e07b39; }
    RichLog { background: #080505; border: ascii #2a1c11; height: 1fr;
            overflow-x: hidden; scrollbar-background: #0d0906;
            scrollbar-color: #2a1c11; scrollbar-corner-color: #0d0906; }
    DataTable { background: #080505; height: 1fr; }
    Input { background: #0d0906; border: ascii #2a1c11; color: #e8e3da; }
    Input:focus { border: ascii #e07b39; }
    Button { background: #2a1c11; color: #e8e3da; border: none; margin-right: 1; }
    Button.-primary { background: #b45a1b; color: #fff7ee; }
    /* Room is full-screen like Claude/Codex/Hermes native TUIs:
       no sidebar/header/footer/hints, no panels or boxes. Small
       header, full-width scrollback, hairline composer, one
       status line. Esc returns to the shell. */
    Screen.room-full Header, Screen.room-full Footer,
    Screen.room-full #sidebar, Screen.room-full #hints { display: none; }
    Screen.room-full #main { padding: 0 1; }
    #room { padding: 0; }
    #room-head { height: 2; padding: 0 1; color: #e8e3da; }
    #room-log { border: none; background: #050303; padding: 0 1; scrollbar-size: 1 1; }
    #room-log:focus { border: none; }
    #room-list { display: none; height: auto; max-height: 10;
            background: #0d0906; border: none; padding: 0 1; }
    #room-board { display: none; height: auto; max-height: 14;
            background: #0d0906; border: none; padding: 0 1; }
    #room-status { color: #8a7f72; padding: 0 1; height: 1; }
    #room-spinner { height: auto; max-height: 4; padding: 0 1; }
    #room-complete { height: auto; max-height: 8; background: #0d0906;
            border: none; display: none; padding: 0 1; }
    #room-approval { padding: 0 1; display: none; height: auto; }
    #room-actions { display: none; height: 3; padding: 0 1; }
    #room-board-summary { display: none; }
    #room-composer { height: 3; border-top: ascii #2a1c11;
            border-bottom: ascii #2a1c11; padding: 0 1; }
    #room-prompt { width: 2; height: 1; color: #e07b39;
            text-style: bold; }
    #room-input { border: none; background: transparent; height: 1;
            padding: 0; color: #f4ede3; }
    #room-input:focus { border: none; }
    #room-complete > .option-list--option-highlighted {
            background: #2a1c11; color: #f0a35e; }
    /* Narrow (iPad portrait SSH ~80 cols): single column. Sidebar
       shrinks, room list + board collapse (board = summary line,
       /board toggles), timeline gets the full remaining width so
       text wraps instead of truncating mid-word. */
    Screen.narrow #sidebar { width: 26; padding: 1 0; }
    Screen.narrow #main { padding: 0 1; }
    Screen.narrow #side-status { display: none; }
    Screen.narrow #sidebar OptionList > .option-list--option { padding: 0; }
    Screen.narrow #chat-new, Screen.narrow #chat-resume { width: 1fr; }
    #chat-new, #chat-resume { width: 40; height: 3; margin-top: 1; }
    #login { align: center middle; }
    #login-box { width: 52; height: auto; border: ascii #2a1c11;
            background: #0d0906; padding: 2 3; }
    .row { height: auto; }
    .grow { width: 1fr; }
    #hints { background: #0d0906; color: #8a7f72; padding: 0 2; height: 1; }
    OptionList:focus, ListView:focus, DataTable:focus, RichLog:focus,
    VerticalScroll:focus { border: ascii #e07b39; }
    #sidebar OptionList:focus { border: none; background: #120b06; }
    Button:focus { background: #e07b39; color: #140b04; text-style: bold; }
    ListView > ListItem.-highlight { background: #2a1c11; color: #f0a35e; }
    """
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("r", "refresh", "Refresh"),
        ("1", "go('overview')", "Overview"),
        ("2", "go('chat')", "Chat"),
        ("3", "go('room')", "Multi-Chat"),
        ("4", "go('providers')", "Providers"),
        ("5", "go('settings')", "Settings"),
        ("6", "go('monitoring')", "Monitoring"),
        ("7", "go('security')", "Security"),
        ("a", "approve", "Approve"),
        ("d", "deny", "Deny"),
        ("x", "stop_all", "Stop all"),
        ("o", "toggle_expand", "Expand tools"),
        # Priority: arrows/Enter must work from ANY focus state. On iPad
        # SSH, tapping the screen to summon the arrow pad is a mouse
        # click that steals focus from the sidebar (to a scroller, or
        # to nothing after a number-key jump) — native widget key
        # handling then silently eats arrows/Enter while app bindings
        # (numbers) still fire. ctrl+j is Enter-as-LF from some clients.
        Binding("up", "arrow('up')", show=False, priority=True),
        Binding("down", "arrow('down')", show=False, priority=True),
        Binding("left", "arrow('left')", show=False, priority=True),
        Binding("right", "arrow('right')", show=False, priority=True),
        Binding("shift+up", "arrow('up')", show=False, priority=True),
        Binding("shift+down", "arrow('down')", show=False, priority=True),
        Binding("shift+left", "arrow('left')", show=False, priority=True),
        Binding("shift+right", "arrow('right')", show=False, priority=True),
        Binding("enter", "arrow('enter')", show=False, priority=True),
        Binding("ctrl+j", "arrow('enter')", show=False, priority=True),
        Binding("escape", "arrow('escape')", show=False, priority=True),
        Binding("backspace", "arrow('backspace')", show=False,
                priority=True),
    ]
    # Primary focus target per pane (Enter/Right from sidebar lands here).
    PANE_FOCUS = {"overview": "#overview", "chat": "#chat-new",
                  "room": "#room-input", "providers": "#providers",
                  "settings": "#settings", "monitoring": "#mon-table",
                  "security": "#security"}
    # Left/Right region order per pane (sidebar is always first).
    PANE_REGIONS = {
        "chat": ["#chat-new", "#chat-resume"],
        "room": ["#room-input", "#room-approve", "#room-always",
                 "#room-deny", "#room-stop"],
        "monitoring": ["#mon-table", "#mon-logs"],
    }

    def __init__(self, client=None) -> None:
        super().__init__()
        self.client = client or make_backend()
        self.logged_in = False
        self.overview_data: dict = {}
        self.harness = "claude"
        self.session_id: str | None = None
        self.room_id: str | None = None
        self.pending_approval: str | None = None
        self._approval_focused = False
        self._sessions: list[dict] = []
        self._rooms: list[dict] = []
        self._render_sig: dict[str, Any] = {}
        self._room_detail: dict = {}
        self._room_queue: list[str] = []
        self._room_history: list[str] = []
        self._hist_idx: int | None = None
        self._room_expanded = False
        self._room_cleared_seq = 0
        self._tick = 0
        self._narrow = False

    # ------------------------------------------------------------------ UI
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="body"):
            with Vertical(id="sidebar"):
                yield Label("[b #e07b39]ATLAS[/b #e07b39]  [#8a7f72]tui[/#8a7f72]")
                options: list[Option] = []
                for group, items in NAV:
                    options.append(Option(f"[#8a7f72]{group}[/#8a7f72]",
                                          disabled=True))
                    for pid, label in items:
                        options.append(Option(f"  {label}", id=pid))
                yield OptionList(*options, id="nav")
                yield Button("Refresh", id="side-refresh")
                yield Static("", id="side-status", classes="dim")
            with ContentSwitcher(initial="overview", id="main"):
                yield self._overview_pane()
                yield self._chat_pane()
                yield self._room_pane()
                yield self._providers_pane()
                yield self._settings_pane()
                yield self._monitoring_pane()
                yield self._security_pane()
                yield self._login_pane()
        yield Static("↑↓ navigate · Enter open/select/send · "
                     "←→ panels/harness · Esc back · tap/click works · q quit", id="hints")
        yield Footer()

    def _overview_pane(self) -> VerticalScroll:
        return VerticalScroll(
            Label("Overview", classes="pane-title"),
            Static("Loading…", id="ov-stats", classes="card"),
            Static("", id="ov-harness", classes="card"),
            Static("", id="ov-errors", classes="card"),
            id="overview")

    def _chat_pane(self) -> Vertical:
        # Minimal launcher only: harness + New/Resume. Session
        # picker, scroll, preview, thinking, tools, diffs — all
        # native. Enter/tap suspends Atlas, execs the harness TUI,
        # exit returns here. Only Multi-Chat is home-built.
        return Vertical(
            Label("Chat — native harness", classes="pane-title"),
            Horizontal(
                *[Button(HARNESS_LABEL[h], id=f"harness-{h}",
                          classes="-primary" if h == "claude" else "")
                  for h in HARNESSES],
                classes="row"),
            Static("Pick a harness, then New or Resume. Everything "
                   "after that is the real Claude/Codex/Hermes TUI — "
                   "exit there to come back to Atlas.",
                   id="chat-hint", classes="dim"),
            Button("New session", id="chat-new", classes="-primary"),
            Button("Resume session…", id="chat-resume"),
            Static("", id="chat-status", classes="accent"),
            id="chat")

    def _room_pane(self) -> Vertical:
        # Small/clean like the native TUIs (Dominic refs): tiny
        # header, full-width scrollback, > composer between
        # hairlines, one status line. Board/rooms are overlays
        # (/board, /rooms), never panels. Esc back to shell.
        return Vertical(
            Static("[#c97a52]✳[/#c97a52] [b]Atlas Room[/b]",
                   id="room-head"),
            ListView(id="room-list"),
            Static("", id="room-board"),
            Static("", id="room-board-summary"),
            RichLog(id="room-log", wrap=True, markup=True, min_width=20),
            Static("", id="room-approval"),
            Horizontal(
                Button("Allow once", id="room-approve",
                       classes="-primary"),
                Button("Don't ask again", id="room-always"),
                Button("Deny", id="room-deny"),
                Button("Stop all", id="room-stop"),
                id="room-actions", classes="row"),
            Static("", id="room-spinner"),
            OptionList(id="room-complete"),
            Horizontal(
                Label(">", id="room-prompt"),
                Input(placeholder="Message the room…",
                      id="room-input"),
                id="room-composer"),
            Static("", id="room-status"),
            id="room")

    def _providers_pane(self) -> VerticalScroll:
        return VerticalScroll(
            Label("Providers & Routing", classes="pane-title"),
            Static("Loading…", id="prov-body", classes="card"),
            Static("Switch provider/model from the CLI:  atlas switch",
                   classes="dim"),
            id="providers")

    def _settings_pane(self) -> VerticalScroll:
        return VerticalScroll(
            Label("System Settings", classes="pane-title"),
            Static("Loading…", id="set-body", classes="card"),
            Static("Read-only in TUI v1 — edit in the web dashboard or "
                   ".env, then restart.", classes="dim"),
            id="settings")

    def _monitoring_pane(self) -> Vertical:
        return Vertical(
            Label("Monitoring", classes="pane-title"),
            Static("", id="mon-summary", classes="card"),
            DataTable(id="mon-table"),
            Label("Logs", classes="card-title"),
            RichLog(id="mon-logs", wrap=True, markup=False, min_width=20),
            id="monitoring")

    def _security_pane(self) -> VerticalScroll:
        return VerticalScroll(
            Label("Security & Account", classes="pane-title"),
            Static("Loading…", id="sec-body", classes="card"),
            Static("Local mode: shell access is the credential. "
                   "Password / TOTP for the web dashboard live there.",
                   classes="dim"),
            id="security")

    def _login_pane(self) -> Vertical:
        return Vertical(
            Vertical(
                Label("[b #e07b39]ATLAS[/b #e07b39]  sign in"),
                Label("Local mode needs no sign-in; this form is "
                      "only for a remote ATLAS_TUI_URL.",
                      classes="dim"),
                Input(placeholder="Username", id="login-user"),
                Input(placeholder="Password", password=True, id="login-pass"),
                Button("Sign in", id="login-btn", classes="-primary"),
                Static("", id="login-error", classes="accent"),
                id="login-box"),
            id="login")

    def on_key(self, event) -> None:
        # Approval quick keys work from anywhere in the room —
        # Termius swipe-arrows are unreliable, digits are not.
        if (self.pending_approval and self.logged_in
                and self._current_pane() == "room"
                and event.key in ("1", "2", "3")):
            # Only when composer is empty, so typing "1" in a
            # message still types.
            try:
                if self.query_one("#room-input", Input).value:
                    return
            except Exception:
                pass
            event.stop()
            self._decide({"1": "allow", "2": "always",
                          "3": "deny"}[event.key])

    # ------------------------------------------------- arrow/Enter navigation
    def _focus(self, selector: str) -> None:
        try:
            self.query_one(selector).focus()
        except Exception:
            pass

    def _current_pane(self) -> str:
        return self.query_one("#main", ContentSwitcher).current or "overview"

    def _pane_focus(self, pane: str) -> str:
        return self.PANE_FOCUS.get(pane, "#nav")

    def _open_pane(self, pane: str) -> None:
        """Enter/Right from sidebar: open pane, focus into it."""
        self.action_go(pane)
        self._focus(self._pane_focus(pane))

    def _region_visible(self, selector: str) -> bool:
        try:
            w = self.query_one(selector)
            return bool(w.display) and w.region.width > 0
        except Exception:
            return False

    def _back_to_sidebar(self) -> None:
        self._focus("#nav")

    def action_arrow(self, key: str) -> None:
        """Arrows + Enter from any focus state (priority bindings).

        Typing in an Input is preserved: Left/Right move the cursor,
        Backspace deletes, Enter submits; Up leaves to the list above,
        Down/Esc leave to the sidebar/list. Everywhere else arrows
        navigate and Enter activates, even if a tap/click stole focus
        to a scroller or to nothing at all.
        """
        focused = self.focused
        fid = (focused.id or "") if focused else ""  # id may be None
        pane = self._current_pane()

        if isinstance(focused, Input):
            if fid == "room-input" and self._complete_visible():
                comp = self.query_one("#room-complete", OptionList)
                if key == "down":
                    comp.action_cursor_down(); return
                if key == "up":
                    comp.action_cursor_up(); return
                if key == "escape":
                    self._hide_complete(); return
            if fid == "room-input" and key == "escape" and \
                    rr.busy_members(self._room_detail.get("members") or []):
                self.action_stop_all()  # Claude-style Esc interrupt
                return
            if key == "left":
                focused.action_cursor_left()
            elif key == "right":
                focused.action_cursor_right()
            elif key == "backspace":
                focused.action_delete_left()
            elif key == "enter":
                if fid == "login-user":
                    self._focus("#login-pass")
                else:
                    focused.post_message(
                        Input.Submitted(focused, focused.value))
            elif key in ("up", "down", "escape"):
                if fid.startswith("login-"):
                    self._focus("#login-pass" if fid == "login-user"
                                else "#login-user")
                elif fid == "room-input" and key in ("up", "down"):
                    if key == "up" and self._room_queue:
                        # Claude-style: Up takes queued message back.
                        focused.value = self._room_queue.pop()
                        focused.cursor_position = len(focused.value)
                    elif self._room_history and (
                            not focused.value
                            or self._hist_idx is not None):
                        if self._hist_idx is None:
                            self._hist_idx = len(self._room_history)
                        self._hist_idx += -1 if key == "up" else 1
                        self._hist_idx = max(
                            0, min(self._hist_idx,
                                   len(self._room_history)))
                        focused.value = (
                            self._room_history[self._hist_idx]
                            if self._hist_idx < len(self._room_history)
                            else "")
                        focused.cursor_position = len(focused.value)
                    else:
                        log = self.query_one("#room-log", RichLog)
                        log.scroll_up() if key == "up" \
                            else log.scroll_down()
                elif key == "escape":
                    self._exit_room() if pane == "room" \
                        else self._back_to_sidebar()
                elif key == "down":
                    self._back_to_sidebar()
                else:
                    self._focus("#chat-new" if pane == "chat" else "#nav")
            return
        if not self.logged_in:
            return

        nav = self.query_one("#nav", OptionList)
        if fid == "nav":
            if key == "up":
                nav.action_cursor_up()
            elif key == "down":
                nav.action_cursor_down()
            elif key in ("enter", "right"):
                option = (nav.get_option_at_index(nav.highlighted)
                          if nav.highlighted is not None else None)
                self._open_pane(option.id if option and option.id else pane)
            return

        if key in ("escape", "backspace"):
            if pane == "room" and key == "escape":
                self._exit_room()
            else:
                self._back_to_sidebar()
            return

        # Harness row: Left/Right between buttons, Down into sessions.
        if fid.startswith("harness-"):
            order = [f"harness-{h}" for h in HARNESSES]
            i = order.index(fid)
            if key == "enter":
                focused.press()
            elif key == "right":
                self._focus("#" + order[min(i + 1, len(order) - 1)])
            elif key == "left":
                if i == 0:
                    self._back_to_sidebar()
                else:
                    self._focus("#" + order[i - 1])
            elif key == "down":
                self._focus("#chat-new")
            elif key == "up":
                self._back_to_sidebar()
            return

        if fid in ("chat-new", "chat-resume"):
            if key == "enter":
                focused.press()
            elif key == "down":
                self._focus("#chat-resume" if fid == "chat-new"
                            else "#chat-new")
            elif key == "up":
                self._focus(f"#harness-{self.harness}"
                            if fid == "chat-new" else "#chat-new")
            elif key == "left":
                self._back_to_sidebar()
            return

        regions = [r for r in self.PANE_REGIONS.get(pane, [])
                   if self._region_visible(r)]
        if key in ("left", "right"):
            current = f"#{fid}"
            if current in regions:
                i = regions.index(current)
                if key == "left" and i == 0:
                    self._back_to_sidebar()
                elif key == "right" and i < len(regions) - 1:
                    self._focus(regions[i + 1])
                elif key == "left":
                    self._focus(regions[i - 1])
                elif key == "right" and pane == "chat":
                    self._focus(f"#harness-{self.harness}")
            elif key == "left":
                self._back_to_sidebar()
            else:  # focus lost/stolen: Right enters the pane
                self._focus(self._pane_focus(pane))
            return

        if isinstance(focused, ListView):
            if key == "enter":
                focused.action_select_cursor()
                # Selecting a session/room: Right (or Enter again via
                # log) reaches the input; keep focus on the list.
            elif key == "up":
                if fid == "room-list" and not focused.index:
                    self._focus("#room-input")
                else:
                    focused.action_cursor_up()
            elif key == "down":
                focused.action_cursor_down()
            return

        if isinstance(focused, Button):  # approve/deny/stop/refresh
            if key == "enter":
                focused.press()
            elif key in ("up", "down"):
                order = ["room-approve", "room-always", "room-deny", "room-stop"]
                if fid in order:
                    i = order.index(fid)
                    step = 1 if key == "down" else -1
                    self._focus("#" + order[(i + step) % len(order)])
                elif fid == "login-btn":
                    self._focus("#login-pass")
                else:  # side-refresh etc: back to nav, move with key
                    self._back_to_sidebar()
                    nav.action_cursor_up() if key == "up" \
                        else nav.action_cursor_down()
            return

        if isinstance(focused, DataTable):
            if key == "up":
                focused.action_cursor_up()
            elif key == "down":
                focused.action_cursor_down()
            elif key == "enter":
                self._focus("#mon-logs")
            return

        # Scroller/log/board, a pane with no regions, or focus lost
        # entirely (tap, number-key jump): arrows drive the sidebar,
        # Enter/Right enter the pane. Mouse wheel still scrolls.
        if key in ("up", "down"):
            if regions and fid in ("room-log", "mon-logs",
                                   "room-board"):
                focused.scroll_up() if key == "up" else focused.scroll_down()
            else:
                self._back_to_sidebar()
                nav.action_cursor_up() if key == "up" \
                    else nav.action_cursor_down()
        elif key == "enter":
            if fid in ("room-log", "room-board"):
                self._focus("#room-input")
            elif regions:
                self._focus(self._pane_focus(pane))
            else:
                self._back_to_sidebar()

    # ------------------------------------------------------------- lifecycle
    def on_resize(self, event) -> None:
        narrow = event.size.width < 110
        if narrow != self._narrow:
            self._narrow = narrow
            self.screen.set_class(narrow, "narrow")
            self.query_one("#hints", Static).update(
                "↑↓ · Enter · ←→ · Esc back · q quit" if narrow else
                "↑↓ navigate · Enter open/select/send · "
                "←→ panels/harness · Esc back · tap/click works · q quit")
            self._render_room_chrome()
            # Re-wrap timeline at the new width (RichLog wraps at
            # write time; stale width truncated mid-word).
            self._render_sig.pop("messages#room-log", None)
            if self.room_id and self._current_pane() == "room":
                self._load_room(self.room_id)
            pass

    def on_mount(self) -> None:
        table = self.query_one("#mon-table", DataTable)
        table.add_columns("Time", "Model", "Status", "Latency", "Tokens")
        self.set_interval(5.0, self.action_refresh)
        self.set_interval(0.25, self._room_tick)
        self._try_env_login()

    @work(thread=True)
    def _try_env_login(self) -> None:
        try:
            ok = self.client.local_login() or self.client.login_from_env()
        except Exception:
            ok = False
        self.call_from_thread(self._after_login, ok)

    def _after_login(self, ok: bool) -> None:
        self.logged_in = ok
        if ok:
            self.query_one("#main", ContentSwitcher).current = "overview"
            self._focus("#nav")
            self.action_refresh()
        else:
            self.query_one("#main", ContentSwitcher).current = "login"
            self.query_one("#login-user", Input).focus()

    @on(Button.Pressed, "#side-refresh")
    def _refresh_btn(self) -> None:
        self.action_refresh()

    @on(Button.Pressed, "#login-btn")
    @on(Input.Submitted, "#login-pass")
    def _do_login(self) -> None:
        user = self.query_one("#login-user", Input).value.strip()
        pw = self.query_one("#login-pass", Input).value
        self._login_worker(user, pw)

    @work(thread=True)
    def _login_worker(self, user: str, pw: str) -> None:
        try:
            self.client.login(user, pw)
            self.call_from_thread(self._after_login, True)
        except Exception as exc:  # noqa: BLE001 - shown to operator
            self.call_from_thread(
                lambda: self.query_one("#login-error", Static).update(
                    f"Sign-in failed: {exc}"))

    # -------------------------------------------------------------- actions
    def action_go(self, pane: str) -> None:
        if not self.logged_in:
            return
        self.query_one("#main", ContentSwitcher).current = pane
        self.screen.set_class(pane == "room", "room-full")
        if pane == "room":
            self._render_room_chrome()
        self._focus(self._pane_focus(pane))
        self.action_refresh()

    def _exit_room(self) -> None:
        """Esc: close overlay if open, else back to shell sidebar."""
        for sel in ("#room-list", "#room-board"):
            w = self.query_one(sel)
            if w.display:
                w.display = False
                self._focus("#room-input")
                return
        self.screen.set_class(False, "room-full")
        self.query_one("#main", ContentSwitcher).current = "overview"
        self._back_to_sidebar()
        self.action_refresh()

    @on(OptionList.OptionSelected, "#nav")
    def _nav_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            self._open_pane(event.option.id)

    def action_refresh(self) -> None:
        if not self.logged_in:
            return
        current = self.query_one("#main", ContentSwitcher).current
        self._refresh_worker(current or "overview")

    @work(thread=True, exclusive=True, group="refresh")
    def _refresh_worker(self, pane: str) -> None:
        try:
            if pane in ("overview", "providers", "settings", "security"):
                data = self.client.overview()
                usage = {}
                if pane == "overview":
                    try:
                        usage = self.client.harness_usage()
                    except Exception:
                        usage = {}
                self.call_from_thread(self._render_overview, data, usage)
            elif pane == "monitoring":
                live = self.client.live()
                logs = self.client.logs()
                self.call_from_thread(self._render_monitoring, live, logs)
            elif pane == "chat":
                pass  # launcher only; sessions live in native pickers
            elif pane == "room":
                try:
                    self.overview_data = self.client.overview()
                except Exception:
                    pass
                data = self.client.rooms()
                self.call_from_thread(self._render_rooms, data)
                if self.room_id:
                    self._load_room(self.room_id)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(
                lambda: self.query_one("#side-status", Static).update(
                    f"Error: {exc}"))

    def _unchanged(self, key: str, sig: Any) -> bool:
        """True if this render is identical to last — skip rebuilding
        the widget. The 5s auto-refresh used to clear+rebuild lists,
        tables and logs, resetting cursor index and scroll position
        under the operator's arrow keys (the 'buggy' feel)."""
        if self._render_sig.get(key) == sig:
            return True
        self._render_sig[key] = sig
        return False

    # ------------------------------------------------------------- overview
    def _render_overview(self, data: dict, usage: dict) -> None:
        self.overview_data = data
        live = data.get("live") or {}
        keys = live.get("keys") or {}
        metrics = data.get("metrics") or {}
        rp = data.get("runtime_provider") or {}
        cfg = data.get("config") or {}
        provider = rp.get("provider") or cfg.get("provider") or "—"
        model = rp.get("model") or cfg.get("default_model") or "—"
        reachable = "healthy" if live.get("reachable") else "UNREACHABLE"
        self.query_one("#ov-stats", Static).update(
            f"[b]Proxy[/b]  {reachable}   "
            f"[b]Provider[/b]  {provider}   [b]Model[/b]  {model}\n"
            f"[b]Keys[/b]  {_fmt(keys.get('healthy'))} healthy / "
            f"{_fmt(keys.get('total'))} total   "
            f"cooling {_fmt(keys.get('cooling'))}   "
            f"suspended {_fmt(keys.get('suspended'))}\n"
            f"[b]Active requests[/b]  {_fmt(metrics.get('active_requests'))}   "
            f"[b]Avg latency[/b]  {_fmt(metrics.get('avg_latency_ms'), ' ms')}   "
            f"[b]Error rate[/b]  {_fmt(metrics.get('error_rate_pct'), '%')}   "
            f"[b]Session[/b]  {_fmt(metrics.get('session_requests'))} req / "
            f"{_fmt(metrics.get('session_failed'))} failed")
        self.query_one("#side-status", Static).update(
            f"{provider}\n{model}\nkeys {keys.get('healthy', '—')}/"
            f"{keys.get('total', '—')} healthy")
        harnesses = usage.get("harnesses") or []
        if harnesses:
            peak = max((h.get("total_tokens") or h.get("tokens") or h.get("requests") or 0)
                       for h in harnesses) or 1
            lines = ["[b]Usage by harness[/b]"]
            for h in harnesses:
                name = str(h.get("harness") or h.get("agent") or "?")
                colour = AGENT_COLOUR.get(name.lower(), "#e8e3da")
                value = h.get("total_tokens") or h.get("tokens") or h.get("requests") or 0
                lines.append(
                    f"[{colour}]{name:<8}[/{colour}] {_bar(value, peak)}  "
                    f"{h.get('sessions', '—')} sessions · "
                    f"{h.get('requests', '—')} req · "
                    f"{h.get('total_tokens') or h.get('tokens') or '—'} tokens")
            self.query_one("#ov-harness", Static).update("\n".join(lines))
        errors = data.get("errors") or []
        self.query_one("#ov-errors", Static).update(
            "[b]Recent errors[/b]\n" + ("\n".join(
                str(e.get("detail") or e.get("message") or e)[:160] if isinstance(e, dict)
                else str(e)[:160] for e in errors) or "None."))
        # Providers / settings / security share the overview payload.
        self.query_one("#prov-body", Static).update(
            f"[b]Provider[/b]  {provider}\n[b]Model[/b]  {model}\n"
            f"[b]Listen[/b]  {_fmt(cfg.get('listen'))}\n"
            f"[b]Context window[/b]  {_fmt(cfg.get('context_window'))}\n"
            f"[b]Max retries[/b]  {_fmt(cfg.get('max_retries'))}   "
            f"[b]Per-key concurrency[/b]  "
            f"{_fmt(cfg.get('max_concurrent_per_key'))}")
        self.query_one("#set-body", Static).update(
            "\n".join(f"[b]{k}[/b]  {v}" for k, v in cfg.items()
                      if "key" not in k.lower() or k == "requires_key")
            or "No config returned.")
        audit = data.get("audit") or []
        self.query_one("#sec-body", Static).update(
            f"[b]Signed in as[/b]  {self.client.username or '—'}\n"
            "[b]Recent audit[/b]\n" + ("\n".join(
                str(a.get("action") or a)[:140] if isinstance(a, dict)
                else str(a)[:140] for a in audit) or "None."))

    # ----------------------------------------------------------- monitoring
    def _render_monitoring(self, live: dict, logs: dict) -> None:
        summary = live.get("summary") or {}
        self.query_one("#mon-summary", Static).update(
            f"[b]Session[/b]  {summary.get('total', '—')} requests · "
            f"{summary.get('failed', '—')} failed · "
            f"avg latency {_fmt(summary.get('avg_latency_ms'), ' ms')}")
        if self._unchanged("monitoring", repr((live, logs))):
            return
        table = self.query_one("#mon-table", DataTable)
        cursor = table.cursor_coordinate
        table.clear()
        for req in (live.get("requests") or [])[-40:]:
            if not isinstance(req, dict):
                continue
            import datetime
            ts = req.get("ts") or req.get("time")
            when = (datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")
                    if isinstance(ts, (int, float)) else str(ts or ""))
            table.add_row(
                when,
                str(req.get("model") or "")[:44],
                str(req.get("status") or req.get("outcome") or ""),
                _fmt(req.get("duration_ms") or req.get("latency_ms"), " ms"),
                _fmt(req.get("tokens") or req.get("total_tokens")))
        try:
            table.move_cursor(row=cursor.row, column=cursor.column)
        except Exception:
            pass
        log = self.query_one("#mon-logs", RichLog)
        log.clear()
        for line in (logs.get("lines") or [])[-80:]:
            if isinstance(line, dict):
                log.write(f"{line.get('level', ''):<5} "
                          f"{line.get('msg') or line.get('message') or ''}"[:200])
            else:
                log.write(str(line)[:200])

    # ------------------------------------------------------------------ chat
    # Launcher only. No session list, preview, scroll, or composer
    # of our own — New/Resume exec the native harness TUI under
    # Textual suspend; exiting it returns to Atlas.
    launch_runner = None  # injectable for tests; default subprocess.run

    @on(Button.Pressed, "#harness-claude,#harness-codex,#harness-hermes")
    def _pick_harness(self, event: Button.Pressed) -> None:
        self.harness = (event.button.id or "").removeprefix("harness-")
        for h in HARNESSES:
            self.query_one(f"#harness-{h}", Button).set_class(
                h == self.harness, "-primary")
        self.query_one("#chat-status", Static).update("")

    @on(Button.Pressed, "#chat-new")
    def _launch_new(self) -> None:
        self._launch("new")

    @on(Button.Pressed, "#chat-resume")
    def _launch_resume(self) -> None:
        self._launch("resume")

    def _suspended(self):
        """Textual suspend (hand terminal to native harness).
        Headless/pilot environments can't suspend — run anyway so
        the launch path stays testable; real terminals suspend."""
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            try:
                with self.suspend():
                    yield
            except Exception as exc:
                if "not supported" not in str(exc):
                    raise
                yield
        return _ctx()

    def _launch(self, mode: str) -> None:
        spec = launch_spec(self.harness, mode)
        status = self.query_one("#chat-status", Static)
        try:
            with self._suspended():
                runner = self.launch_runner
                if runner is None:
                    import subprocess
                    runner = subprocess.run
                runner(spec["argv"], cwd=spec["cwd"], env=spec["env"])
        except FileNotFoundError:
            status.update(
                f"{spec['argv'][0]} not found — run: "
                f"atlas setup {self.harness}")
            return
        except Exception as exc:  # noqa: BLE001 - shown to operator
            status.update(f"Launch failed: {exc}")
            return
        status.update(
            f"Back from {HARNESS_LABEL[self.harness]} — "
            "New/Resume to go again, Esc for sidebar.")
        self._focus("#chat-new")

    def _render_messages(self, log_id: str, messages: list) -> None:
        """Room timeline render (Multi-Chat is the one home-built
        chat; single-harness chat is native-launched)."""
        if self._unchanged(f"messages{log_id}", repr(messages[-60:])):
            return
        log = self.query_one(log_id, RichLog)
        log.clear()
        prev_author = None
        for m in rr.dedupe_messages(messages[-80:]):
            if not isinstance(m, dict):
                continue
            seq = m.get("seq")
            if self._room_cleared_seq and isinstance(seq, (int, float)) \
                    and seq <= self._room_cleared_seq:
                continue
            rendered = rr.render_message(m, self._room_expanded)
            if not rendered.strip():
                continue
            author = str(m.get("author") or "").lower()
            kind = str(m.get("kind") or "text")
            # Group chat: same author speaking again = no repeated
            # header, no blank-line chasm between fragments.
            if author == prev_author and kind in (
                    "text", "tool_group", "result", "delegation"):
                lines = rendered.splitlines()
                if lines and ("│" not in lines[0]):
                    lines = lines[1:]
                rendered = "\n".join(lines)
            else:
                if prev_author is not None:
                    log.write("")
            log.write(rendered)
            if kind not in ("status", "system_note"):
                prev_author = author
        log.scroll_end(animate=False)

    # ------------------------------------------------------------------ room
    def _render_rooms(self, data: dict) -> None:
        self._rooms = data.get("rooms") or []
        view = self.query_one("#room-list", ListView)
        if self._unchanged("rooms", repr(
                [(r.get("id"), r.get("title")) for r in self._rooms])):
            return
        index = view.index
        view.clear()
        for room in self._rooms[:30]:
            title = str(room.get("title") or room.get("id")
                        or "untitled")[:34]
            view.append(ListItem(Label(title)))
        if self._rooms:
            view.index = min(index or 0, len(self._rooms[:30]) - 1)
        if self._rooms and not self.room_id:
            self.room_id = str(self._rooms[0].get("id") or "") or None
            if self.room_id:
                self._load_room(self.room_id)

    @on(ListView.Selected, "#room-list")
    def _room_picked(self, event: ListView.Selected) -> None:
        idx = self.query_one("#room-list", ListView).index
        if idx is None or idx >= len(self._rooms):
            return
        self.room_id = str(self._rooms[idx].get("id") or "") or None
        self.query_one("#room-list").display = False
        self._focus("#room-input")
        if self.room_id:
            self._load_room(self.room_id)

    @work(thread=True, exclusive=True, group="room-load")
    def _load_room(self, room_id: str) -> None:
        try:
            timeline = self.client.room_timeline(room_id)
            tasks = self.client.room_tasks(room_id)
            approvals = self.client.room_approvals(room_id)
            detail = {}
            try:
                detail = self.client.room_detail(room_id)
            except Exception:
                detail = {}
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(lambda: self.query_one(
                "#room-log", RichLog).write(f"[red]{exc}[/red]"))
            return
        items = timeline.get("items") or timeline.get("messages") or []
        self._room_detail = detail or self._room_detail
        self.call_from_thread(self._render_room_chrome)
        self.call_from_thread(self._render_messages, "#room-log", items)
        self._flush_queue()
        self.call_from_thread(self._render_board, tasks)
        pending = [a for a in (approvals.get("approvals") or [])
                   if isinstance(a, dict)
                   and str(a.get("decision") or a.get("status")
                           or "pending").lower()
                   in ("pending", "awaiting", "")]
        self.pending_approval = (str(pending[0].get("id"))
                                 if pending else None)
        label = ""
        if pending:
            a = pending[0]
            glyph, colour, name, _ = rr.identity(str(a.get('agent', '?')))
            label = (f"[#e07b39][b]⚠ Approval[/b][/#e07b39]  "
                     f"[{colour}]{glyph} {name}[/{colour}] wants "
                     f"[b]{a.get('tool') or a.get('action') or 'an action'}[/b]"
                     + (f"\n{a.get('reason')}" if a.get('reason') else "")
                     + "\n[1] Allow  [2] Don't ask again  [3] Deny  (Enter = allow)")
        def _show(label=label):
            w = self.query_one("#room-approval", Static)
            w.update(label)
            w.display = bool(label)
            if label and not self._approval_focused:
                self._approval_focused = True
                self._focus("#room-approve")
            if not label:
                self._approval_focused = False
            # Buttons only exist while an approval is pending —
            # no orphan Allow/Deny row (Dominic screenshot).
            self.query_one("#room-actions").display = bool(label)
        self.call_from_thread(_show)

    def _render_board(self, tasks: dict) -> None:
        self.query_one("#room-board", Static).update(
            "[b #f0a35e]Task board[/b #f0a35e]  "
            "[#8a7f72](/board or Esc to close)[/#8a7f72]\n"
            + rr.render_board(tasks))
        self.query_one("#room-board-summary", Static).update(
            rr.board_summary(tasks))

    # -- room chrome: status line, spinner, queue, completions ----------
    def _render_room_chrome(self) -> None:
        try:
            self.query_one("#room-head", Static).update(
                rr.header_line(self._room_detail, self.overview_data,
                               self._rooms, self.room_id))
            status = rr.status_line(self._room_detail,
                                    len(self._room_queue),
                                    compact=self._narrow)
            suffix = ("  [#8a7f72]· / · @ · Esc[/#8a7f72]"
                      if self._narrow else
                      "  [#8a7f72]· / commands · @ mentions · "
                      "? /help · Esc back[/#8a7f72]")
            self.query_one("#room-status", Static).update(
                status + suffix
                if status else
                "[#8a7f72]/ commands · @ mentions · Esc back[/#8a7f72]")
        except Exception:
            pass
        self._room_tick()

    def _room_tick(self) -> None:
        self._tick += 1
        try:
            self.query_one("#room-spinner", Static).update(
                rr.spinner_line(self._room_detail.get("members") or [],
                                self._tick, queued=len(self._room_queue)))
        except Exception:
            pass
        if self._tick % 8 == 0 and self.logged_in and \
                self._current_pane() == "room" and self.room_id:
            self._load_room(self.room_id)

    def _flush_queue(self) -> None:
        if self._room_queue and not rr.busy_members(
                self._room_detail.get("members") or []):
            text = self._room_queue.pop(0)
            if self.room_id:
                self._room_send_worker(self.room_id, text)

    def action_toggle_expand(self) -> None:
        if self._current_pane() != "room":
            return
        self._room_expanded = not self._room_expanded
        self._render_sig.pop("messages#room-log", None)
        if self.room_id:
            self._load_room(self.room_id)

    def _complete_visible(self) -> bool:
        try:
            return self.query_one("#room-complete", OptionList).display
        except Exception:
            return False

    def _hide_complete(self) -> None:
        self.query_one("#room-complete", OptionList).display = False

    @on(Input.Changed, "#room-input")
    def _room_complete(self, event: Input.Changed) -> None:
        cands = rr.completions(event.value)
        comp = self.query_one("#room-complete", OptionList)
        if not cands:
            comp.display = False
            return
        comp.clear_options()
        for value, desc in cands:
            comp.add_option(Option(f"{value}  [#8a7f72]{desc}[/#8a7f72]",
                                   id=value))
        comp.highlighted = 0
        comp.display = True

    @on(OptionList.OptionSelected, "#room-complete")
    def _complete_picked(self, event: OptionList.OptionSelected) -> None:
        self._apply_completion(event.option.id or "")

    def _apply_completion(self, value: str) -> None:
        inp = self.query_one("#room-input", Input)
        text = inp.value
        if value.startswith("@"):
            import re as _re
            text = _re.sub(r"@\w*$", value + " ", text)
        else:
            text = value + " "
        inp.value = text
        inp.cursor_position = len(text)
        self._hide_complete()
        inp.focus()

    @on(Input.Submitted, "#room-input")
    def _room_send(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text or not self.room_id:
            return
        # Enter on a partial @mention//slash completes it first.
        cands = rr.completions(text)
        if self._complete_visible() and cands and \
                not any(text.endswith(c[0]) for c in cands):
            comp = self.query_one("#room-complete", OptionList)
            if comp.highlighted is not None:
                opt = comp.get_option_at_index(comp.highlighted)
                if opt.id:
                    self._apply_completion(opt.id)
                    return
        event.input.value = ""
        self._room_history.append(text)
        self._hist_idx = None
        self._hide_complete()
        if text.startswith("/") and self._room_slash(text):
            return
        if rr.busy_members(self._room_detail.get("members") or []):
            self._room_queue.append(text)  # Claude-style queued message
            self._render_room_chrome()
            # Re-wrap timeline at the new width (RichLog wraps at
            # write time; stale width truncated mid-word).
            self._render_sig.pop("messages#room-log", None)
            if self.room_id and self._current_pane() == "room":
                self._load_room(self.room_id)
            self.query_one("#room-log", RichLog).write(
                f"[#8a7f72]● queued: {text}[/#8a7f72]")
            return
        self._room_send_worker(self.room_id, text)

    def _room_slash(self, text: str) -> bool:
        cmd = text.split()[0].lower()
        log = self.query_one("#room-log", RichLog)
        if cmd == "/stop":
            self.action_stop_all()
        elif cmd == "/status":
            log.write(rr.status_line(self._room_detail,
                                     len(self._room_queue)))
        elif cmd == "/board":
            board = self.query_one("#room-board")
            board.display = not board.display
        elif cmd == "/new":
            title = text[4:].strip() or "New room"
            self._room_new_worker(title)
        elif cmd == "/rooms":
            rooms = self.query_one("#room-list")
            rooms.display = not rooms.display
            if rooms.display:
                rooms.focus()
        elif cmd == "/approve":
            self.action_approve()
        elif cmd == "/deny":
            self.action_deny()
        elif cmd == "/clear":
            log.clear()
        elif cmd == "/help":
            log.write("[b]Commands[/b]  " + "  ".join(
                f"{c} {d}" for c, d in rr.SLASH))
            log.write("[#8a7f72]@hermes/@claude/@codex address · "
                      "Esc back/interrupt · o expand tools · "
                      "a/d approve/deny[/#8a7f72]")
        else:
            return False
        return True

    @work(thread=True, group="room-new")
    def _room_new_worker(self, title: str) -> None:
        try:
            created = self.client.room_create(title)
            room = created.get("room") or created
            self.room_id = str(room.get("id") or "") or self.room_id
            self._render_sig.pop("messages#room-log", None)
            if self.room_id:
                self._load_room(self.room_id)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(lambda: self.query_one(
                "#room-log", RichLog).write(f"[red]New room failed: {exc}[/red]"))

    @work(thread=True, exclusive=True, group="room-send")
    def _room_send_worker(self, room_id: str, text: str) -> None:
        try:
            self.client.room_post(room_id, text)
            self._load_room(room_id)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(lambda: self.query_one(
                "#room-log", RichLog).write(f"[red]Send failed: {exc}[/red]"))

    @on(Button.Pressed, "#room-approve")
    def _approve_btn(self) -> None:
        self.action_approve()

    @on(Button.Pressed, "#room-always")
    def _always_btn(self) -> None:
        self._decide("always")

    @on(Button.Pressed, "#room-deny")
    def _deny_btn(self) -> None:
        self.action_deny()

    @on(Button.Pressed, "#room-stop")
    def _stop_btn(self) -> None:
        self.action_stop_all()

    def action_approve(self) -> None:
        self._decide("allow")

    def action_deny(self) -> None:
        self._decide("deny")

    def _decide(self, decision: str) -> None:
        if self.room_id and self.pending_approval:
            self._decide_worker(self.room_id, self.pending_approval,
                                decision)

    @work(thread=True, group="room-decide")
    def _decide_worker(self, room_id: str, approval_id: str,
                       decision: str) -> None:
        try:
            self.client.room_approval(room_id, approval_id, decision)
            self.pending_approval = None
            self._load_room(room_id)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(lambda: self.query_one(
                "#room-approval", Static).update(f"Decision failed: {exc}"))

    def action_stop_all(self) -> None:
        if self.room_id:
            self._stop_worker(self.room_id)

    @work(thread=True, group="room-stop")
    def _stop_worker(self, room_id: str) -> None:
        try:
            self.client.room_stop_all(room_id)
            self._load_room(room_id)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(lambda: self.query_one(
                "#room-log", RichLog).write(f"[red]Stop failed: {exc}[/red]"))


def run() -> int:
    AtlasTUI().run()
    return 0
