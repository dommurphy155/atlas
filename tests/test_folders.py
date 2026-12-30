"""Working-folder picker: validation, recents, search, cwd threading."""
from __future__ import annotations

import os

import pytest

from _chat_helpers import signed_in_client
from dashboard.api.services.chat import folders


@pytest.fixture()
def store_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    return store


@pytest.fixture()
def authed(store_env):
    return signed_in_client("pw-Folder-Test123!", step_up=True)


def test_username_and_home_detected():
    assert folders.username()
    assert os.path.isdir(folders.home_dir())


def test_validate_folder(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    assert folders.validate_folder(str(d)) == str(d.resolve())
    # Traversal resolves to the real target.
    assert folders.validate_folder(str(d / ".." / "proj")) == str(d.resolve())
    # Symlink resolves too.
    link = tmp_path / "link"
    link.symlink_to(d)
    assert folders.validate_folder(str(link)) == str(d.resolve())
    with pytest.raises(ValueError):
        folders.validate_folder(str(tmp_path / "nope"))
    f = tmp_path / "file.txt"
    f.write_text("x")
    with pytest.raises(ValueError):
        folders.validate_folder(str(f))
    with pytest.raises(ValueError):
        folders.validate_folder("")


def test_recents_persist_and_default(store_env, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(); b.mkdir()
    assert folders.default_folder("owner1") == folders.home_dir()
    folders.record_recent("owner1", str(a))
    folders.record_recent("owner1", str(b))
    assert folders.recent_folders("owner1") == [str(b), str(a)]
    assert folders.default_folder("owner1") == str(b)
    # Per-user: another owner sees none of it.
    assert folders.recent_folders("owner2") == []
    # Re-picking moves it back to the front; root is never recorded.
    folders.record_recent("owner1", str(a))
    folders.record_recent("owner1", "/")
    assert folders.recent_folders("owner1")[0] == str(a)
    assert "/" not in folders.recent_folders("owner1")


def test_resolve_cwd_never_root(store_env, tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    assert folders.resolve_cwd("o", str(d)) == str(d)
    assert folders.resolve_cwd("o", "/") == folders.home_dir()
    assert folders.resolve_cwd("o", "") == folders.home_dir()
    assert folders.resolve_cwd("o", str(tmp_path / "gone")) == folders.home_dir()


def test_search_folders(store_env, tmp_path, monkeypatch):
    root = tmp_path / "home"
    (root / "atlas-proj").mkdir(parents=True)
    (root / "other" / "atlas-nested").mkdir(parents=True)
    (root / ".hidden-atlas").mkdir()
    (root / "node_modules" / "atlas-dep").mkdir(parents=True)
    monkeypatch.setattr(folders, "home_dir", lambda: str(root))
    hits = folders.search_folders("o", "atlas")
    assert str(root / "atlas-proj") in hits
    assert str(root / "other" / "atlas-nested") in hits
    assert not any(".hidden" in h for h in hits)
    assert not any("node_modules" in h for h in hits)
    # Path-like query browses children.
    hits = folders.search_folders("o", str(root) + "/atl")
    assert hits[0] == str(root / "atlas-proj")


def test_folders_endpoints(authed, tmp_path):
    d = tmp_path / "picked"
    d.mkdir()
    r = authed.get("/api/chat/folders")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["username"] == folders.username()
    assert body["default"] != "/"

    r = authed.post("/api/chat/folders/recent", json={"path": str(d)})
    assert r.status_code == 200, r.text
    assert r.json()["recents"][0]["path"] == str(d)
    assert r.json()["default"] == str(d)

    r = authed.post("/api/chat/folders/recent",
                    json={"path": str(tmp_path / "nope")})
    assert r.status_code == 400

    r = authed.get("/api/chat/folders/search", params={"q": "picked"})
    assert r.status_code == 200
    # tmp_path is outside home; path search still finds it.
    r = authed.get("/api/chat/folders/search",
                   params={"q": str(tmp_path) + "/pick"})
    assert r.json()["results"][0]["path"] == str(d)


def test_new_session_cwd_defaults_and_patch(authed, store_env, tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    # Pick first: new chat defaults to last used, not / or agent-workspace.
    authed.post("/api/chat/folders/recent", json={"path": str(d)})
    r = authed.post("/api/chat/sessions", json={"agent": "claude"})
    assert r.status_code == 200, r.text
    sess = r.json()["session"]
    assert sess["cwd"] == str(d)

    other = tmp_path / "other"
    other.mkdir()
    r = authed.patch(f"/api/chat/sessions/{sess['id']}",
                     json={"cwd": str(other)})
    assert r.status_code == 200, r.text
    assert store_env.get_session(sess["id"])["cwd"] == str(other)
    # Recents updated by the pick.
    r = authed.get("/api/chat/folders")
    assert r.json()["recents"][0]["path"] == str(other)

    r = authed.patch(f"/api/chat/sessions/{sess['id']}",
                     json={"cwd": "/definitely/not/here"})
    assert r.status_code == 400

    # Explicit cwd at creation (draft materialise) is honoured.
    r = authed.post("/api/chat/sessions",
                    json={"agent": "codex", "cwd": str(d)})
    assert r.json()["session"]["cwd"] == str(d)


def test_resolve_cwd_notice_only_when_picked_folder_vanished(store_env, tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    cwd, note = folders.resolve_cwd_notice("o", str(d))
    assert cwd == str(d) and note == ""
    gone = str(tmp_path / "gone")
    cwd, note = folders.resolve_cwd_notice("o", gone)
    assert cwd == folders.home_dir()
    assert gone in note and cwd in note and "no longer exists" in note
    # Empty/root picks are not a disappearance: no note.
    assert folders.resolve_cwd_notice("o", "")[1] == ""
    assert folders.resolve_cwd_notice("o", "/")[1] == ""


def test_child_env_pwd_matches_spawn_cwd(monkeypatch):
    from dashboard.api.services.chat import providers

    monkeypatch.setenv("PWD", "/stale/dashboard/folder")
    env = providers.child_env("claude", "ask", cwd="/root/atlas")
    assert env["PWD"] == "/root/atlas"
    # Unknown cwd drops the stale value rather than lying.
    env = providers.child_env("claude", "ask")
    assert "PWD" not in env


def test_pi_session_file_follows_folder_change(tmp_path, monkeypatch):
    """Pi --session-id only searches the current folder's slug; Atlas
    must resume the exact session file so history survives a folder
    change instead of silently starting fresh."""
    from unittest.mock import patch

    from dashboard.api.services.chat import providers

    monkeypatch.setenv("HOME", str(tmp_path))
    slug_a = tmp_path / ".pi" / "agent" / "sessions" / "--root-a--"
    slug_b = tmp_path / ".pi" / "agent" / "sessions" / "--root-b--"
    slug_a.mkdir(parents=True)
    slug_b.mkdir(parents=True)
    older = slug_a / "2026-01-01T00-00-00Z_sess-1.jsonl"
    older.write_text("{}\n")
    assert providers.pi_session_file("sess-1") == str(older)
    # A fork created by the old behaviour in another slug: newest wins.
    newer = slug_b / "2026-01-02T00-00-00Z_sess-1.jsonl"
    newer.write_text("{}\n")
    os.utime(older, (1000, 1000))
    os.utime(newer, (2000, 2000))
    assert providers.pi_session_file("sess-1") == str(newer)
    assert providers.pi_session_file("missing") == ""
    assert providers.pi_session_file("--evil") == ""

    adapter = providers.PiAdapter()
    turn = providers.Turn(prompt="hi", ref="sess-1", cwd="/root/b",
                          session_file=str(older))
    with patch.object(adapter, "available", return_value="/bin/pi"), \
            patch.object(providers, "permission_mode",
                         return_value="approve_for_me"):
        argv = adapter.argv(turn)
    assert argv[argv.index("--session") + 1] == str(older)
    assert "--session-id" not in argv
    # Current Pi rejects a `--` separator outright.
    assert "--" not in argv
    assert argv[-1] == "hi"


def test_opencode_relocate_session_moves_directory(tmp_path, monkeypatch):
    """OpenCode resume ignores spawn cwd/--dir and works in the
    session's creation folder; Atlas relocates the stored directory
    so a folder change actually moves the agent, history intact."""
    import sqlite3

    from dashboard.api.services.chat import providers

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    db_dir = tmp_path / "opencode"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "opencode.db"))
    for table in ("session", "session_v2"):
        conn.execute(
            f"CREATE TABLE {table} (id TEXT, directory TEXT, path TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES (?, ?, ?)",
                     ("ses_1", "/root/a", "root/a"))
    conn.commit()
    conn.close()

    assert providers.opencode_relocate_session("ses_1", "/root/b") is True
    conn = sqlite3.connect(str(db_dir / "opencode.db"))
    for table in ("session", "session_v2"):
        assert conn.execute(
            f"SELECT directory, path FROM {table} WHERE id='ses_1'"
        ).fetchone() == ("/root/b", "root/b")
    conn.close()
    # Already there: no change. Unknown/unsafe refs: no-op.
    assert providers.opencode_relocate_session("ses_1", "/root/b") is False
    assert providers.opencode_relocate_session("ses_nope", "/root/c") is False
    assert providers.opencode_relocate_session("--evil", "/root/c") is False
