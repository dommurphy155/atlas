"""Dashboard prompt must wait; CRLF typeahead must not auto-answer."""
import os, pty, select, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "atlas" / "bin"))

def _pty_run(code, sends, wait_after=0.6):
    pid, fd = pty.fork()
    if pid == 0:
        os.execvp(sys.executable, [sys.executable, "-c", code])
    out = b""
    def drain(t):
        nonlocal out
        end = time.time() + t
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.05)
            if r:
                try: out += os.read(fd, 4096)
                except OSError: break
    drain(1.5)
    for s in sends:
        os.write(fd, s); drain(wait_after)
    drain(1.0)
    try: os.kill(pid, 9)
    except ProcessLookupError: pass
    os.waitpid(pid, 0)
    return out.decode(errors="replace")

WIZ = """
from pathlib import Path
from setup import wizard
r = wizard._dashboard_section(Path('/tmp'), Path(sys.executable))
print('RESULT', r)
""" .replace("sys.executable", "__import__('sys').executable")

def test_dashboard_prompt_waits_and_n_skips():
    out = _pty_run(WIZ, [b"n\n"])
    assert "Configure the dashboard now?" in out
    assert "declined" in out

def test_crlf_typeahead_does_not_auto_answer():
    # Queue CRLF before prompt appears would be consumed by drain;
    # simulate leftover \\n arriving just before prompt via pre-send.
    slow = WIZ.replace("r = wizard", "__import__('time').sleep(2)\nr = wizard")
    out = _pty_run(slow, [b"\n", b"n\n"], wait_after=2.2)
    # Either drain ate the stray newline and n declined, or first
    # empty answer was default-yes then password prompt — must NOT
    # silently configure: declined is the only acceptable result.
    assert "declined" in out, out

def test_selector_swallows_crlf_pair():
    code = """
import sys; sys.path.insert(0, "atlas/bin")
import selector, os, tty; tty.setcbreak(0)
print('KEY', selector._read_key_posix(0))
print('NEXT', os.read(0, 1))
"""
    out = _pty_run(code, [b"\r\nZ"])
    assert "KEY enter" in out, out
    assert "NEXT b'Z'" in out, out

def test_systemd_unit_redirects_logs_to_file():
    src = Path("atlas/bin/runtime_pkg/systemd.py").read_text()
    assert src.count('StandardOutput={"append:"') == 2
    assert src.count('StandardError={"append:"') == 2
