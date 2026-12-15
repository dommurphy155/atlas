"""TUI local backend: works with no dashboard configured/running.

Each test runs in a subprocess with a throwaway DB/log and
ATLAS_TUI_URL pointing at a dead port, proving the local path never
touches dashboard HTTP or auth.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(code: str, tmp_path) -> dict:
    env = {**os.environ,
           "DASHBOARD_DB": str(tmp_path / "atlas.db"),
           "DASHBOARD_DATA_DIR": str(tmp_path),
           "ATLAS_PROXY_LOG": str(tmp_path / "proxy.log"),
           "ATLAS_TUI_URL": "http://127.0.0.1:9/dead-dashboard"}
    # make_backend must ignore the dead URL only when unset; local tests
    # construct LocalBackend directly, as `atlas tui` does by default.
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_overview_monitoring_no_dashboard(tmp_path):
    out = _run("""
import json
from tui.local import LocalBackend
b = LocalBackend()
assert b.local_login()
o = b.overview()
print(json.dumps({"keys": o["live"]["keys"], "metrics": o["metrics"],
                  "provider": o["runtime_provider"],
                  "live": len(b.live()["requests"]),
                  "logs": len(b.logs()["lines"]),
                  "usage": len(b.harness_usage()["harnesses"])}))
""", tmp_path)
    assert "healthy" in out["keys"] and "active_requests" in out["metrics"]
    assert out["usage"] == 3


def test_chat_and_room_roundtrip_no_dashboard(tmp_path):
    out = _run("""
import json
from tui.local import LocalBackend
b = LocalBackend()
s = b.new_session("claude")
sid = s["id"]
assert b.session(sid)["session"]["agent"] == "claude"
assert any(r["id"] == sid for r in b.sessions("claude")["sessions"])
room = b._room().create_room(b._owner(), "tui room", "", {}, {})
rid = room["room"]["id"]
assert any(r["id"] == rid for r in b.rooms()["rooms"])
assert b.room_timeline(rid)["items"] == []
assert "board" in b.room_tasks(rid)
print(json.dumps({"sid": bool(sid), "rid": bool(rid)}))
""", tmp_path)
    assert out == {"sid": True, "rid": True}


def test_make_backend_local_by_default(monkeypatch):
    monkeypatch.delenv("ATLAS_TUI_URL", raising=False)
    sys.path.insert(0, str(ROOT))
    from tui.local import LocalBackend, make_backend
    assert isinstance(make_backend(), LocalBackend)
