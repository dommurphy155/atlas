"""Coverage: chat providers env/parsers + windows runtime stop/logs tails.

Providers: codex env_key resolution, child_env secret stripping, JSON
line parsing, adapter parse() event normalisation for claude/codex/hermes.
Windows runtime: stop/taskkill races, logs tail, cleanup, powershell probe.
All subprocess seams mocked; config fixtures under tmp.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))


# ---------------------------------------------------------------------------
# providers: env resolution
# ---------------------------------------------------------------------------
def test_codex_env_key_and_auth_source(tmp_path, monkeypatch):
    from dashboard.api.services.chat import providers as prov
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    assert prov.codex_env_key_name() == ""  # no config
    assert "no auth" in prov.codex_auth_source()
    (home / "config.toml").write_text(
        'model_provider = "atlas"\n[model_providers.atlas]\nenv_key = "MY_PROVIDER_KEY"\n')
    assert prov.codex_env_key_name() == "MY_PROVIDER_KEY"
    monkeypatch.delenv("MY_PROVIDER_KEY", raising=False)
    assert prov.codex_auth_source() == "env_key+dummy"
    monkeypatch.setenv("MY_PROVIDER_KEY", "real")
    assert prov.codex_auth_source() == "env-var"
    # auth.json fallback when no env_key declared.
    (home / "config.toml").write_text('model_provider = "atlas"\n[model_providers.atlas]\n')
    (home / "auth.json").write_text("{}")
    assert prov.codex_auth_source() == "auth.json"


def test_child_env_strips_secrets_and_sets_dummy(tmp_path, monkeypatch):
    from dashboard.api.services.chat import providers as prov
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "config.toml").write_text(
        'model_provider = "atlas"\n[model_providers.atlas]\nenv_key = "MY_PROVIDER_KEY"\n')
    monkeypatch.setenv("MY_PROVIDER_KEY", "operator-real-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret")
    monkeypatch.setenv("SOME_CUSTOM_API_KEY", "zzz")
    monkeypatch.setenv("DASHBOARD_TOTP_KEY", "totp-secret")
    env = prov.child_env("codex")
    # Dummy wins over the operator's real value (prompt-injection guard).
    assert env["MY_PROVIDER_KEY"] == prov.ATLAS_DUMMY_KEY
    for leaked in ("OPENROUTER_API_KEY", "SOME_CUSTOM_API_KEY", "DASHBOARD_TOTP_KEY", "OPENAI_API_KEY"):
        assert leaked not in env
    assert env["CODEX_NON_INTERACTIVE"] == "1"
    # Non-codex agent: no dummy injection, and *_KEY vars are stripped
    # entirely (a provider key must not leak into another agent's env).
    env2 = prov.child_env("claude")
    assert "MY_PROVIDER_KEY" not in env2
    assert "OPENAI_API_KEY" not in env2


def test_providers_misc_helpers(tmp_path, monkeypatch):
    from dashboard.api.services.chat import providers as prov
    monkeypatch.setenv("ATLAS_AGENT_WORKSPACE", str(tmp_path / "ws"))
    assert prov.agent_workspace() == str(tmp_path / "ws")
    monkeypatch.delenv("ATLAS_AGENT_WORKSPACE")
    assert prov.agent_workspace().endswith("agent-workspace")
    assert prov.permission_mode() in ("full", "workspace", "readonly")
    assert isinstance(prov.is_root(), bool)
    assert prov.which("python3") is not None or prov.which(sys.executable.split("/")[-1]) is not None
    assert prov.which("definitely-not-a-real-binary-xyz") is None
    assert prov.names() == ["claude", "codex", "hermes"]
    claude = prov.get("claude")
    assert claude is not None and claude.name == "claude"
    assert prov.get("bogus") is None
    assert prov._json("") is None
    assert prov._json("not json") is None
    assert prov._json("[1,2]") is None
    assert prov._json('{"a": 1}') == {"a": 1}
    long = "x" * (prov.MAX_TEXT_CHUNK + 10)
    assert prov._clip(long).endswith("[truncated]")
    assert prov._clip("short") == "short"
    assert list(prov._blocks([{"type": "x"}, "skip", 42])) == [{"type": "x"}]
    assert prov._input_summary("Read", {"file_path": "/tmp/x.py"}) != ""


def test_adapter_parsers_normalise_events():
    from dashboard.api.services.chat import providers as prov
    claude = prov.get("claude")
    codex = prov.get("codex")
    hermes = prov.get("hermes")
    assert claude and codex and hermes
    # Claude: assistant text + tool_use stream-json lines.
    evs = claude.parse(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "hello"}, {"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "x"}}]}}))
    kinds = [e.kind for e in evs]
    assert "text" in kinds or "text_delta" in kinds
    _g = claude.parse("garbage line")
    assert _g == [] or [e.kind for e in _g] == ["raw"]
    assert all(e.kind != "text_delta" for e in _g)
    # Codex: item.completed with agent_message.
    evs2 = codex.parse(json.dumps({"type": "item.completed", "item": {
        "type": "agent_message", "text": "done talking"}}))
    assert any("done talking" in (e.text or "") for e in evs2)
    # Hermes: assorted JSON shapes must never raise.
    for line in ('{"type":"message","content":"hi"}', '{"foo":1}', ""):
        assert isinstance(hermes.parse(line), list)
    # argv builders return lists (or None for malformed turns).
    for adapter in (claude, codex, hermes):
        argv = adapter.argv(prov.Turn(prompt="say hi"))
        # Binary may be absent in the test env (None) — but a returned
        # argv must be a non-empty list whose head is the binary path.
        assert argv is None or (isinstance(argv, list) and len(argv) > 0 and all(isinstance(a, str) for a in argv))


# ---------------------------------------------------------------------------
# windows runtime stop/logs/cleanup tails
# ---------------------------------------------------------------------------
class _R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def _win_rt(tmp_path):
    from runtime_pkg.base import RuntimeEnv
    from runtime_pkg.windows import WindowsRuntime
    env = RuntimeEnv(os="windows", is_root=False, sudo_works=False, has_systemctl=False,
                     systemd_pid1=False, has_user_systemd=False, has_loginctl=False,
                     tmux_bin=None, has_nohup=False, has_tasklist=True)
    return WindowsRuntime(env, tmp_path, "svc", tmp_path / "py.exe", tmp_path / "run.log")


def test_windows_stop_not_running_and_taskkill(tmp_path, monkeypatch):
    rt = _win_rt(tmp_path)
    # Identity guard: the fake pid names no readable process on this
    # host; assert it as verified-ours so the stop/taskkill flow (the
    # unit under test) runs. The guard itself is covered in
    # test_runtime_backends pid-identity tests.
    import runtime_pkg.base as _base
    monkeypatch.setattr(_base, "pid_identity_ok", lambda pid, markers=("python",): True)
    pidfile = tmp_path / "data" / "run.pid"
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    # No pidfile -> not running, ok.
    assert rt.stop() == (True, "not running")
    # Running pid + taskkill success.
    pidfile.write_text("4242")
    monkeypatch.setattr(rt, "status", lambda: (True, "running (pid=4242)"))
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: _R(0))
    ok, msg = rt.stop()
    assert ok is True and "stopped PID 4242" in msg
    assert not pidfile.exists()
    # taskkill fails but process exited meanwhile -> already stopped.
    pidfile.write_text("4242")
    monkeypatch.setattr(_sp, "run", lambda *a, **k: _R(1, err="not found"))
    seq = iter([(True, "running"), (False, "not running")])
    monkeypatch.setattr(rt, "status", lambda: next(seq))
    ok, msg = rt.stop()
    assert ok is True and "already stopped" in msg


def test_windows_logs_and_cleanup(tmp_path, monkeypatch, capsys):
    rt = _win_rt(tmp_path)
    assert rt.logs(follow=False) == 1  # no log yet
    rt.log_file.write_text("line-a\nline-b\n")
    monkeypatch.setattr(rt, "status", lambda: (True, "running"))
    assert rt.logs(follow=False) == 0
    out = capsys.readouterr().out
    assert "line-a" in out
    # cleanup: stop (mocked) + schtasks delete (mocked quiet) + pidfile removal.
    monkeypatch.setattr(rt, "stop", lambda: (True, "stopped"))
    import runtime_pkg.windows as win
    calls = []
    monkeypatch.setattr(win, "_run_quiet", lambda cmd, timeout=10.0: calls.append(cmd) or _R(0))
    pidfile = tmp_path / "data" / "run.pid"
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    pidfile.write_text("1")
    rt.cleanup()
    assert calls and "schtasks" in " ".join(calls[0])
    assert not pidfile.exists()


def test_windows_powershell_probe_none(monkeypatch):
    import shutil

    from runtime_pkg.windows import run_powershell_local
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert run_powershell_local("Get-Date") is None


def test_windows_startup_exit_reported(tmp_path, monkeypatch):
    import runtime_pkg.windows as win

    class Dead:
        pid = 5150

        def poll(self):
            return 3

    monkeypatch.setattr(win, "_popen_detached", lambda *a, **k: Dead())
    rt = _win_rt(tmp_path)
    monkeypatch.setattr(rt, "status", lambda: (False, "not running"))
    rt.log_file.write_text("boom on startup\n")
    ok, msg = rt.start()
    assert ok is False and "exited during startup" in msg


# ---------------------------------------------------------------------------
# chat runtime registry + session send (fake adapter + fake proc)
# ---------------------------------------------------------------------------
@pytest.fixture()
def chat_store_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    return store


class _FakeStream:
    def __init__(self, lines):
        self._lines = list(lines)

    async def readline(self):
        if not self._lines:
            return b""
        return self._lines.pop(0).encode() + b"\n"


class _FakeStdin:
    def __init__(self):
        self.closed = False
        self.written = []

    def write(self, data):
        self.written.append(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed


class _FakeProc:
    def __init__(self, lines):
        self.stdout = _FakeStream(lines)
        self.stdin = _FakeStdin()
        self.returncode = None

    def kill(self):
        self.returncode = -9

    def terminate(self):
        self.returncode = -15

    async def wait(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def test_runtime_registry_admission(chat_store_env):
    import asyncio as _aio

    from dashboard.api.services.chat import runtime as rt

    async def go():
        s1 = await rt.get_or_create("s1")
        s2 = await rt.get_or_create("s1")
        assert s1 is s2  # registry returns the same live session
        assert await rt.try_begin("s1") is True
        assert await rt.try_begin("s1") is False  # already claimed
        assert rt.is_busy("s1") is True
        assert "s1" in rt.busy_ids()
        rt.release("s1")
        assert rt.is_busy("s1") is False
        # Unknown session is claimable (row restored at boot).
        assert await rt.try_begin("never-seen") is True
        assert "s1" in rt.running_ids()
        assert await rt.cancel("never-seen") is False
        await rt.close_all()
        assert rt.running_ids() == []

    _aio.run(go())


def test_runtime_session_send_with_fake_adapter(chat_store_env, monkeypatch):
    import asyncio as _aio

    from dashboard.api.services.chat import providers as prov
    from dashboard.api.services.chat import runtime as rt

    row = chat_store_env.create_session("claude", "T", "m", "/tmp")
    sid = row["id"]

    class FakeAdapter(prov.Adapter):
        name = "claude"
        display = "Claude"
        executable = "claude"
        one_shot = True

        def argv(self, turn):
            return ["fake-claude", turn.prompt]

        def parse(self, line):
            if "TEXT:" in line:
                return [prov.Event(kind="text", text=line.split("TEXT:")[1].strip())]
            if "DONE" in line:
                return [prov.Event(kind="done", status="done")]
            return []

    monkeypatch.setattr(prov, "get", lambda name: FakeAdapter() if name == "claude" else None)

    async def fake_spawn(*argv, **kw):
        return _FakeProc(["TEXT:hello from fake", "DONE"])

    monkeypatch.setattr(rt.asyncio, "create_subprocess_exec", fake_spawn)

    async def go():
        s = await rt.get_or_create(sid)
        result = await s.send("hi there")
        assert result.get("ok") is True, result
        msgs = chat_store_env.list_messages(sid)
        assert any("hello from fake" in (m.get("content") or "") for m in msgs)
        await rt.close_all()

    _aio.run(go())


def test_runtime_session_unknown_agent(chat_store_env, monkeypatch):
    import asyncio as _aio

    from dashboard.api.services.chat import providers as prov
    from dashboard.api.services.chat import runtime as rt
    row = chat_store_env.create_session("bogusagent", "T", "", "/tmp")
    monkeypatch.setattr(prov, "get", lambda name: None)

    async def go():
        s = await rt.get_or_create(row["id"])
        result = await s.send("hi")
        assert result["ok"] is False
        await rt.close_all()

    _aio.run(go())
