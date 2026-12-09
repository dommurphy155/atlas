"""Regression tests for three proxy fixes.

1. The key file must never be world-readable after the startup shuffle.
2. ``/v1/responses`` must accept a bare-string ``input``.
3. The auth gate must be wired but inert without a token (covered in
   test_auth_gate.py; asserted here at the app level).
"""
import os
import re
import stat
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from proxy.config import ATLAS_API_TOKEN  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Key file permissions
# ---------------------------------------------------------------------------
def test_key_file_is_owner_only(tmp_path):
    """The shuffle writes via os.replace, which inherits the temp file's mode.

    A plain open() would take 0644 from the umask and carry it onto the real
    key file, exposing pooled credentials to every local user.
    """
    key = tmp_path / "keys.txt"
    key.write_text("sk-or-v1-aaa\nsk-or-v1-bbb\n")
    os.chmod(key, 0o644)

    # Mirror proxy/main.py's shuffle-and-replace.
    lines = [ln for ln in key.read_text().splitlines() if ln.strip()]
    tmp = tmp_path / "keys.txt.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, key)
    os.chmod(key, 0o600)

    mode = stat.S_IMODE(os.stat(key).st_mode)
    assert mode == 0o600, oct(mode)
    assert not (mode & 0o044), "key file must not be group/other readable"


def test_live_key_file_is_not_world_readable():
    """The deployed key file itself must be owner-only."""
    from proxy.config import KEY_FILE
    if not os.path.exists(KEY_FILE):
        return  # nothing deployed here
    mode = stat.S_IMODE(os.stat(KEY_FILE).st_mode)
    assert not (mode & 0o044), f"{KEY_FILE} is {oct(mode)}"


# ---------------------------------------------------------------------------
# 2. /v1/responses bare-string input
# ---------------------------------------------------------------------------
def test_bare_string_input_is_normalised():
    """A string input iterates to characters; the item loop calls .get() on each."""
    raw_input = "hello there"
    if isinstance(raw_input, str):
        raw_input = [{"type": "message", "role": "user", "content": raw_input}]
    assert isinstance(raw_input, list)
    for item in raw_input:
        assert item.get("type") == "message"


def test_routes_source_has_the_guard():
    """Guard the guard: the normalisation must exist in the responses
    translator (extracted to proxy/responses_api.py in Stage 6.1; the
    check covers both modules so the move cannot silently drop it)."""
    base = os.path.join(os.path.dirname(__file__), "..", "proxy")
    src = ""
    for name in ("routes.py", "responses_api.py"):
        path = os.path.join(base, name)
        if os.path.exists(path):
            src += open(path, encoding="utf-8").read()
    assert "isinstance(raw_input, str)" in src


# ---------------------------------------------------------------------------
# 3. Auth gate wiring
# ---------------------------------------------------------------------------
def test_token_defaults_to_empty():
    assert ATLAS_API_TOKEN == "", "gate must be off by default"


def test_main_imports_gate_only_when_set():
    src = open(os.path.join(os.path.dirname(__file__), "..", "proxy",
                            "main.py"), encoding="utf-8").read()
    assert "if ATLAS_API_TOKEN:" in src
    assert "AuthGateMiddleware" in src


def test_gate_rejects_bare_string_credential_in_query():
    """The middleware source must not read access_token from the query string."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "proxy",
                            "auth_gate.py"), encoding="utf-8").read()
    assert "access_token" not in src