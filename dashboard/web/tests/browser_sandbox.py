"""Self-seeding browser sandbox for browser_regressions.py.

Boots a throwaway dashboard on a free port with a temp data dir, creates
its own admin + session cookie, seeds ~46 codex history sessions (fake
transcript files under a temp CODEX_HOME) + a long claude transcript,
then runs browser_regressions.py against it and tears everything down.

Usage:
  .venv/bin/python dashboard/web/tests/browser_sandbox.py
Env: CHROME_PATH, ATLAS_PLAYWRIGHT_NO_SANDBOX=1 (containers).
Exit code mirrors the regression script.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def seed_codex_home(root: Path, count: int = 46) -> None:
    """Fake codex transcript store: sessions/YYYY/MM/DD/rollout-<id>.jsonl."""
    base = root / ".codex" / "sessions" / "2026" / "12" / "09"
    base.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        sid = f"01900000-0000-7000-8000-{i:012d}"
        lines = [
            json.dumps({"timestamp": "2026-12-09T10:00:00Z", "type": "session_meta",
                        "payload": {"id": sid, "cwd": str(REPO)}}),
            json.dumps({"timestamp": "2026-12-09T10:00:01Z", "type": "response_item",
                        "payload": {"type": "message", "role": "user",
                                    "content": [{"type": "input_text", "text": f"question number {i} with some length to take space"}]}}),
            json.dumps({"timestamp": "2026-12-09T10:00:02Z", "type": "response_item",
                        "payload": {"type": "message", "role": "assistant",
                                    "content": [{"type": "output_text", "text": "answer " + "x" * 200}]}}),
        ]
        (base / f"rollout-2026-12-09T10-00-00-{sid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def seed_claude_home(root: Path) -> None:
    """One long claude transcript for touch-scroll checks."""
    slug = "-root-atlas"
    proj = root / ".claude" / "projects" / slug
    proj.mkdir(parents=True, exist_ok=True)
    sid = "11111111-2222-3333-4444-555555555555"
    lines = []
    for i in range(60):
        lines.append(json.dumps({"type": "user", "sessionId": sid,
                                 "timestamp": "2026-12-09T10:00:00Z",
                                 "message": {"role": "user", "content": f"question number {i} with some length to take space"}}))
        lines.append(json.dumps({"type": "assistant", "sessionId": sid,
                                 "timestamp": "2026-12-09T10:00:01Z",
                                 "message": {"role": "assistant", "content": [{"type": "text", "text": "answer " + "y" * 300}]}}))
    (proj / f"{sid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="atlas-sandbox-"))
    data_dir = tmp / "dashboard"
    data_dir.mkdir(parents=True)
    seed_codex_home(tmp)
    seed_claude_home(tmp)
    port = free_port()
    env = {
        **os.environ,
        "DASHBOARD_DATA_DIR": str(data_dir),
        "DASHBOARD_PORT": str(port),
        "DASHBOARD_TOTP_KEY": "sandbox-totp-key-for-tests-only-32b!!",
        "DASHBOARD_AUDIT_HMAC_KEY": "sandbox-audit-key-for-tests",
        "HOME": str(tmp),
        "ATLAS_AGENT_WORKSPACE": str(tmp),
    }
    # Create admin + session via the dashboard's own security module.
    sys.path.insert(0, str(REPO))
    os.environ.update({k: env[k] for k in ("DASHBOARD_DATA_DIR", "DASHBOARD_TOTP_KEY", "DASHBOARD_AUDIT_HMAC_KEY")})
    from dashboard.api import db, security
    db.init_db()
    ok, msg = security.create_admin("admin", "sandbox-password-123")
    assert ok, msg
    sid = security.create_session("127.0.0.1", "sandbox")
    with db.connect() as conn:
        csrf = conn.execute("SELECT csrf_token FROM sessions WHERE id = ?",
                            (security._hash_token(sid),)).fetchone()["csrf_token"]
    cookies_path = tmp / "cookies.json"
    cookies_path.write_text(json.dumps({"atlas_session": sid, "atlas_csrf": csrf}), encoding="utf-8")

    venv_py = REPO / ".venv" / "bin" / "python"
    proc = subprocess.Popen([str(venv_py), "-m", "dashboard.api.main"],
                            cwd=str(REPO), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/api/health", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        else:
            print("sandbox dashboard did not come up", file=sys.stderr)
            return 2
        # Warm harness detect cache (hermes probe is slow on cold processes).
        script = Path(__file__).with_name("browser_regressions.py")
        env2 = {**os.environ}
        r = subprocess.run([sys.executable, str(script), base, str(cookies_path)], env=env2)
        return r.returncode
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
