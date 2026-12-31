"""TUI smoke tests: import, nav structure, pilot boot with a fake client."""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pytest.importorskip("textual")

from tui.app import NAV, PANE_ORDER, AtlasTUI, _bar, _fmt  # noqa: E402
from tui.client import AtlasClient  # noqa: E402


class FakeClient(AtlasClient):
    def __init__(self):
        self.csrf = "x"
        self.username = "dominic"

    def login_from_env(self):
        return True

    def overview(self):
        return {
            "live": {"reachable": True,
                     "keys": {"healthy": 1174, "total": 1174,
                              "cooling": 0, "suspended": 0}},
            "metrics": {"active_requests": 1, "avg_latency_ms": 900,
                        "error_rate_pct": 0.0, "session_requests": 10,
                        "session_failed": 0},
            "runtime_provider": {"provider": "openrouter",
                                 "model": "meta/muse-ember-1.1:free"},
            "config": {"listen": "127.0.0.1:8788"},
            "errors": [], "audit": [{"action": "login_success"}],
        }

    def harness_usage(self):
        return {"harnesses": [
            {"harness": "claude", "sessions": 3, "requests": 9,
             "tokens": 1000},
            {"harness": "hermes", "sessions": 1, "requests": 2,
             "tokens": 200}]}

    def live(self):
        return {"summary": {"total": 10, "failed": 0, "avg_latency_ms": 5},
                "requests": [{"time": "12:00:00", "model": "m",
                              "status": 200, "latency_ms": 5,
                              "tokens": 10}]}

    def logs(self):
        return {"lines": ["hello log"]}

    def sessions(self, agent, limit=30):
        return {"sessions": [{"id": "s1", "title": "first chat"}]}

    def rooms(self):
        return {"rooms": [{"id": "r1", "title": "room one"}]}

    def room_timeline(self, room_id):
        return {"items": [{"author": "hermes", "content": "hello"}]}

    def room_tasks(self, room_id):
        return {"board": {"pending": [{"title": "do thing"}],
                          "completed": []}}

    def room_approvals(self, room_id):
        return {"approvals": []}


def test_nav_mirrors_web_grouping():
    assert [g for g, _ in NAV] == ["INFRASTRUCTURE", "WORKSPACE",
                                   "CONFIGURATION", "OBSERVABILITY",
                                   "ACCOUNT"]
    assert PANE_ORDER == ["overview", "chat", "room", "providers",
                          "settings", "monitoring", "security"]


def test_helpers():
    assert _fmt(None) == "—"
    assert _fmt(5, " ms") == "5 ms"
    assert len(_bar(1, 2)) == 18


def test_pilot_boots_and_navigates():
    async def run():
        app = AtlasTUI(client=FakeClient())
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause(0.5)
            assert app.logged_in
            # digits type in room composer; Esc exits room first
            for key in ("2", "3", "escape", "6", "1"):
                await pilot.press(key)
                await pilot.pause(0.3)
            from textual.widgets import ContentSwitcher
            assert app.query_one("#main", ContentSwitcher).current == \
                "overview"
    asyncio.run(run())


def test_arrow_enter_only_flow():
    """Full navigation with arrows + Enter (+Esc back). No digits/letters
    for navigation; typing only for the message text itself."""
    sent = {}

    class Client(FakeClient):
        def session(self, sid):
            return {"session": {"id": sid}, "busy": False,
                    "messages": [{"role": "assistant", "content": "hi"}]}

        def send_message(self, sid, content):
            sent[sid] = content
            return {"ok": True}

        def room_post(self, room_id, content):
            sent[room_id] = content
            return {"ok": True}

    async def run():
        from textual.widgets import ContentSwitcher
        app = AtlasTUI(client=Client())
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause(0.6)
            assert app.focused.id == "nav"
            # Down to Chat, Enter opens launcher, focus New
            await pilot.press("down", "enter"); await pilot.pause(0.5)
            assert app.query_one("#main", ContentSwitcher).current == "chat"
            assert app.focused.id == "chat-new"
            # Down to Resume, Up to harness row, Right+Enter = Codex
            await pilot.press("down"); await pilot.pause(0.2)
            assert app.focused.id == "chat-resume"
            await pilot.press("up", "up"); await pilot.pause(0.3)
            assert app.focused.id == "harness-claude"
            await pilot.press("right", "enter"); await pilot.pause(0.4)
            assert app.harness == "codex"
            # Left off harness row / Esc -> sidebar; Down to Multi-Chat
            await pilot.press("escape"); await pilot.pause(0.3)
            assert app.focused.id == "nav"
            await pilot.press("down", "enter"); await pilot.pause(0.6)
            assert app.query_one("#main", ContentSwitcher).current == "room"
            # Full-screen room: no sidebar, composer focused
            assert not app.query_one("#sidebar").display
            assert app.focused.id == "room-input"
            await pilot.press("y", "o", "enter"); await pilot.pause(0.6)
            assert sent.get("r1") == "yo"
            # Esc exits room to shell; navigate to Monitoring
            await pilot.press("escape"); await pilot.pause(0.3)
            assert app.focused.id == "nav"
            await pilot.press("down", "down", "down", "enter")
            await pilot.pause(0.6)
            assert app.query_one("#main", ContentSwitcher).current == \
                "monitoring"
            assert app.focused.id == "mon-table"
            await pilot.press("right"); await pilot.pause(0.3)
            assert app.focused.id == "mon-logs"
            await pilot.press("backspace"); await pilot.pause(0.3)
            assert app.focused.id == "nav"
    asyncio.run(run())


def test_arrows_survive_tap_stolen_focus_and_lf_enter():
    """iPad SSH: tapping to summon the arrow pad clicks the main pane
    and steals focus; arrows/Enter must still navigate. Enter sent as
    LF (ctrl+j) must work too."""
    async def run():
        from textual.widgets import ContentSwitcher, OptionList
        app = AtlasTUI(client=FakeClient())
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause(0.6)
            await pilot.click("#overview", offset=(20, 5))  # the tap
            await pilot.pause(0.3)
            assert app.focused.id == "overview"
            await pilot.press("down", "enter")  # -> Chat
            await pilot.pause(0.5)
            assert app.query_one("#main", ContentSwitcher).current == "chat"
            assert app.focused.id == "chat-new"
            # Number jump, then arrows (focus used to be None here)
            await pilot.press("1"); await pilot.pause(0.4)
            await pilot.press("escape", "ctrl+j")  # LF enter opens highlighted Chat
            await pilot.pause(0.5)
            assert app.query_one("#main", ContentSwitcher).current == "chat"
    asyncio.run(run())


def test_clicks_and_typing():
    """Mouse/touch: sidebar, harness tabs, room buttons, refresh.
    Typing in chat input keeps digits/cursor/backspace."""
    sent, decided = {}, {}

    class Client(FakeClient):
        def session(self, sid):
            return {"session": {"id": sid}, "busy": False, "messages": []}

        def send_message(self, sid, content):
            sent[sid] = content
            return {"ok": True}

        def room_approvals(self, room_id):
            return {"approvals": [{"id": "a1", "agent": "claude",
                                   "tool": "edit", "status": "pending"}]}

        def room_approval(self, room_id, approval_id, decision):
            decided[approval_id] = decision
            return {"ok": True}

    async def run():
        from textual.widgets import ContentSwitcher, Input
        app = AtlasTUI(client=Client())
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause(0.6)
            # Click Chat in sidebar (options: groups interleaved)
            await pilot.click("#nav", offset=(4, 3)); await pilot.pause(0.5)
            assert app.query_one("#main", ContentSwitcher).current == "chat"
            # Click Hermes harness tab
            await pilot.click("#harness-hermes"); await pilot.pause(0.4)
            assert app.harness == "hermes"
            await pilot.click("#harness-claude"); await pilot.pause(0.4)
            # Tap Resume: Atlas picker launched (fake runner), back here
            launched = []
            app.launch_runner = lambda argv, cwd, env: launched.append(argv)
            await pilot.click("#chat-resume"); await pilot.pause(0.5)
            assert launched and launched[0][1:3] == ["resume", "claude"]
            assert app.focused.id == "chat-new"
            # Click Multi-Chat, Approve
            await pilot.click("#nav", offset=(4, 4)); await pilot.pause(0.6)
            assert app.query_one("#main", ContentSwitcher).current == "room"
            await pilot.click("#room-approve"); await pilot.pause(0.5)
            assert decided.get("a1") == "allow"
            await pilot.press("escape"); await pilot.pause(0.4)
            await pilot.click("#side-refresh"); await pilot.pause(0.4)
    asyncio.run(run())


def test_idless_input_focus_never_crashes():
    """Crash repro (Dominic, iPad Termius): focused=CommandInput
    id=None, key=escape -> AttributeError fid.startswith. Any id-less
    widget + any arrow/Enter/Esc must be safe; palette disabled."""
    async def run():
        from textual.widgets import Input
        app = AtlasTUI(client=FakeClient())
        assert app.ENABLE_COMMAND_PALETTE is False
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause(0.6)
            await pilot.press("2"); await pilot.pause(0.4)  # chat pane
            stray = Input()  # no id, like CommandInput
            await app.mount(stray)
            stray.focus(); await pilot.pause(0.2)
            assert app.focused.id is None
            for key in ("escape", "up", "down", "left", "right",
                        "enter", "backspace"):
                stray.focus(); await pilot.pause(0.1)
                await pilot.press(key); await pilot.pause(0.15)
            await stray.remove()
    asyncio.run(run())


def test_key_matrix_every_pane_no_crash():
    """Arrows/Enter/Esc from every focus state in every pane,
    including focus=None (tap-stolen) — never crash, always land
    somewhere focusable."""
    async def run():
        from textual.widgets import ContentSwitcher
        app = AtlasTUI(client=FakeClient())
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause(0.6)
            for pane in PANE_ORDER:
                app.action_go(pane); await pilot.pause(0.4)
                for key in ("up", "down", "left", "right", "enter",
                            "escape", "backspace", "ctrl+j"):
                    await pilot.press(key); await pilot.pause(0.12)
                # focus stolen to nothing, arrows must recover
                app.set_focus(None); await pilot.pause(0.1)
                await pilot.press("down", "enter"); await pilot.pause(0.3)
                assert app.focused is not None, pane
            assert app.query_one("#main", ContentSwitcher).current
    asyncio.run(run())


def test_refresh_preserves_list_cursor():
    """5s auto-refresh must not reset room cursor (buggy arrows)."""
    async def run():
        from textual.widgets import ListView
        app = AtlasTUI(client=FakeClient())
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause(0.6)
            data = {"rooms": [{"id": f"r{i}", "title": f"room {i}"}
                              for i in range(5)]}
            app._render_rooms(data); await pilot.pause(0.2)
            view = app.query_one("#room-list", ListView)
            view.index = 3
            app._render_rooms(data)  # identical refresh
            await pilot.pause(0.2)
            assert view.index == 3
            data2 = {"rooms": data["rooms"] + [
                {"id": "r9", "title": "new"}]}
            app._render_rooms(data2); await pilot.pause(0.2)
            assert view.index == 3  # changed list keeps cursor too
    asyncio.run(run())


def test_launcher_commands():
    """New = native; Resume = Atlas picker (native pickers hide
    dashboard sdk-cli / non-interactive / oneshot sessions)."""
    from tui.launcher import build_command, launch_spec
    which = lambda name: f"/usr/local/bin/{name}"  # noqa: E731
    assert build_command("claude", "new", which) == ["/usr/local/bin/claude"]
    assert build_command("claude", "resume", which) == \
        ["/usr/local/bin/atlas", "resume", "claude", "--all"]
    assert build_command("codex", "new", which) == ["/usr/local/bin/codex"]
    assert build_command("codex", "resume", which) == \
        ["/usr/local/bin/atlas", "resume", "codex", "--all"]
    assert build_command("hermes", "new", which) == \
        ["/usr/local/bin/hermes", "--tui"]
    assert build_command("hermes", "resume", which) == \
        ["/usr/local/bin/atlas", "resume", "hermes", "--all"]
    spec = launch_spec("claude", "resume")
    assert spec["argv"][1:3] == ["resume", "claude"] and spec["cwd"]
    assert ".local/bin" in spec["env"]["PATH"]


def test_launch_suspends_and_returns():
    """Enter on New execs native harness (fake), returns to Atlas."""
    async def run():
        from textual.widgets import ContentSwitcher
        app = AtlasTUI(client=FakeClient())
        launched = []
        app.launch_runner = lambda argv, cwd, env: launched.append(
            (argv, cwd))
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause(0.6)
            await pilot.press("2"); await pilot.pause(0.4)
            assert app.focused.id == "chat-new"
            await pilot.press("enter"); await pilot.pause(0.5)
            assert launched and launched[0][0][0].endswith("claude")
            assert app.query_one("#main", ContentSwitcher).current == "chat"
            assert app.focused.id == "chat-new"  # back in Atlas
            # Tap Codex tab, tap Resume -> Atlas resume picker for codex
            await pilot.click("#harness-codex"); await pilot.pause(0.3)
            await pilot.click("#chat-resume"); await pilot.pause(0.5)
            assert launched[-1][0][1:] == ["resume", "codex", "--all"]
            assert "atlas" in launched[-1][0][0]
    asyncio.run(run())


def test_room_render_blend():
    from tui import room_render as rr
    msg = rr.render_message({"author": "claude", "kind": "text",
                             "body": "done [not markup]", "ts": 1700000000})
    assert "✳" in msg and "Claude" in msg and "coder" in msg
    assert "\\[not markup]" in msg  # escaped
    tool = rr.render_message({"author": "codex", "kind": "tool_group",
                              "body": "Read",
                              "meta": {"tool": "Read",
                                       "args": {"file_path": "app.py"}}})
    assert "⏺" in tool and "Read" in tool and "app.py" in tool
    # Write never shows content; Edit shows a small diff.
    write = rr.render_message({"author": "claude", "kind": "tool_group",
                               "body": "Write",
                               "meta": {"tool": "Write", "args": {
                                   "file_path": "/root/test.txt",
                                   "content": "hello world secret"}}})
    assert "Write" in write and "secret" not in write
    edit = rr.render_message({"author": "claude", "kind": "tool_group",
                              "body": "Edit",
                              "meta": {"tool": "Edit", "args": {
                                  "file_path": "x.py",
                                  "old_string": "a = 1",
                                  "new_string": "a = 2"}}})
    assert "Update" in edit and "- a = 1" in edit and "+ a = 2" in edit
    # Markdown-lite + boilerplate/id stripping (group chat).
    chat = rr.render_message({"author": "hermes", "kind": "text",
                              "body": "Sent.\n- **Claude** "
                              "(`t_0123456789abcdef0123`): write it\n"
                              "No result yet — dispatch confirmation."})
    assert "**" not in chat and "t_0123" not in chat
    assert "dispatch confirmation" not in chat
    # Thinking tail in spinner line.
    spin = rr.spinner_line([{"agent": "claude", "status": "thinking",
                             "started_at": 0,
                             "thinking": "checking the file first"}],
                            tick=1, now=10)
    assert "checking the file" in spin
    assert "more" not in rr.render_message(
        {"author": "codex", "kind": "tool_group",
         "body": "Read(x)\na\nb\nc\nd"}, expanded=True)
    diff = rr.render_message({"author": "claude", "kind": "result",
                              "body": "Verdict: PASS\ndiff --git a/x b/x\n"
                                      "@@ -1 +1 @@\n-old\n+new"})
    assert "✓ PASS" in diff and "diff --git" not in diff
    plan = rr.render_message({"author": "hermes", "kind": "plan",
                              "body": "[x] plan it\nwrite code"})
    assert "☑" in plan and "☐" in plan
    members = [{"agent": "claude", "status": "working",
                "elapsed_s": 42, "tokens": 900}]
    line = rr.spinner_line(members, tick=3)
    assert "Claude" in line and "42s" in line and "Esc" in line
    assert rr.spinner_line([], 0) == ""
    detail = {"room": {"title": "r", "cwd": "/tmp"},
              "members": members,
              "budget": {"steps": 13, "soft_steps": 12, "hard_steps": 20,
                         "tokens": 5000}}
    st = rr.status_line(detail, queued=2)
    assert "steps 13/12" in st and "2 queued" in st
    assert rr.completions("@cl")[0][0] == "@claude"
    assert rr.completions("/st")[0][0] == "/stop"
    assert rr.completions("hello") == []
    board = rr.render_board({"board": {"in_progress": [
        {"title": "fix it", "to_agent": "claude"}]}})
    assert "◐" in board and "Claude" in board


def test_room_slash_queue_and_approval_card():
    decided, stopped = {}, []
    class Client(FakeClient):
        def room_detail(self, room_id):
            return {"room": {"title": "room one", "cwd": "/tmp"},
                    "members": [{"agent": "claude", "status": "working",
                                 "elapsed_s": 5}],
                    "budget": {"steps": 3, "soft_steps": 12,
                               "hard_steps": 20}}
        def room_timeline(self, room_id):
            return {"items": [
                {"author": "hermes", "kind": "delegation",
                 "body": "Claude: implement hello.py", "seq": 1},
                {"author": "claude", "kind": "tool_group",
                 "body": "Write(hello.py)\ncreated", "seq": 2}]}
        def room_approvals(self, room_id):
            return {"approvals": [{"id": "a1", "agent": "claude",
                                   "tool": "bash", "status": "pending",
                                   "reason": "run tests"}]}
        def room_approval(self, room_id, approval_id, decision):
            decided[approval_id] = decision
            return {"ok": True}
        def room_stop_all(self, room_id):
            stopped.append(room_id)
            return {"ok": True}
        def room_post(self, room_id, content):
            decided["posted"] = content
            return {"ok": True}
    async def run():
        from textual.widgets import Input, Static
        app = AtlasTUI(client=Client())
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause(0.6)
            await pilot.press("3"); await pilot.pause(0.8)
            assert app.query_one("#room-approval", Static).display
            assert "steps 3/12" in str(
                app.query_one("#room-status", Static).render())
            # tap Don't ask again
            await pilot.click("#room-always"); await pilot.pause(0.5)
            assert decided.get("a1") == "always"
            # busy room: message queues instead of posting
            inp = app.query_one("#room-input", Input)
            inp.focus(); inp.value = "later please"
            await pilot.press("enter"); await pilot.pause(0.4)
            assert app._room_queue == ["later please"]
            assert "posted" not in decided
            # slash /stop
            inp.value = "/stop"
            await pilot.press("enter"); await pilot.pause(0.5)
            assert stopped == ["r1"]
            # @ completion: type @cl, Enter completes, not sends
            inp.value = "@cl"
            await pilot.pause(0.3)
            assert app._complete_visible()
            await pilot.press("enter"); await pilot.pause(0.3)
            assert inp.value.startswith("@claude")
    asyncio.run(run())


def test_dedupe_duplicate_agent_bubble():
    from tui.room_render import dedupe_messages, board_summary
    msgs = [
        {"author": "hermes", "content": "Hello Dominic", "ts": 1000},
        {"author": "hermes", "content": "Hello Dominic", "ts": 1005},
        {"author": "hermes", "content": "Hello Dominic", "ts": 5000},
        {"author": "claude", "content": "Hello Dominic", "ts": 1006},
    ]
    out = dedupe_messages(msgs)
    assert len(out) == 3  # near-duplicate collapsed, later repeat kept
    assert "pending 1" in board_summary(
        {"board": {"pending": [{"title": "x"}], "completed": []}})


def test_narrow_room_single_column():
    """iPad portrait ~80 cols: no squeezed columns, no orphan
    approval buttons, timeline wraps full-width."""
    class Client(FakeClient):
        def room_timeline(self, room_id):
            return {"items": [
                {"author": "dominic", "content": "Hello", "ts": 1},
                {"author": "hermes", "ts": 2, "content":
                 "Hello Dominic — Hermes here, ready when you are. "
                 "What are we working on today?"},
                {"author": "hermes", "ts": 3, "content":
                 "Hello Dominic — Hermes here, ready when you are. "
                 "What are we working on today?"}]}

        def room_detail(self, room_id):
            return {"room": {"title": "Hello", "cwd": "/root"},
                    "members": [], "budget": {"steps": 1}}

    async def run():
        from textual.widgets import RichLog
        app = AtlasTUI(client=Client())
        async with app.run_test(size=(80, 40)) as pilot:
            await pilot.pause(0.6)
            assert app._narrow
            await pilot.press("3"); await pilot.pause(0.8)
            assert not app.query_one("#room-list").display
            assert not app.query_one("#room-board").display
            assert not app.query_one("#sidebar").display  # full-screen
            assert not app.query_one("#room-actions").display
            assert not app.query_one("#room-approval").display
            log = app.query_one("#room-log", RichLog)
            assert log.region.width >= 70  # full-width timeline
            assert app.focused.id == "room-input"
            from textual.widgets import Static
            head = str(app.query_one("#room-head", Static).render())
            assert "Atlas Room" in head
    asyncio.run(run())
