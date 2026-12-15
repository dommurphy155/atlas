"""Empty chats must not appear in the session list.

A fresh chat is not a real session until its first message: the
dashboard keeps it as a local draft and only creates the backend row
on first send. The list endpoint is the safety net for rows created
any other way (older clients, direct API): message-less owned rows
with no agent_ref are filtered out, and stale ones are pruned.
Adopted history rows (agent_ref set) and sessions with messages are
real conversations and are never filtered or pruned.
"""
from __future__ import annotations

import time

import pytest

from _chat_helpers import signed_in_client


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
    return signed_in_client("pw-Empty-Test123!", step_up=True)


def _backdate(store, sid, seconds_ago):
    from dashboard.api import db

    ts = int(time.time()) - seconds_ago
    with db.connect() as conn:
        conn.execute(
            "UPDATE chat_session SET created_at=?, updated_at=? WHERE id=?",
            (ts, ts, sid))


def _listed_ids(client, agent="claude"):
    r = client.get(f"/api/chat/sessions?agent={agent}&limit=100")
    assert r.status_code == 200
    return [s["id"] for s in r.json()["sessions"]]


def test_empty_owned_session_hidden_until_first_message(authed, store_env):
    created = authed.post("/api/chat/sessions",
                          json={"agent": "claude"}).json()["session"]
    assert created["id"] not in _listed_ids(authed)
    store_env.add_message(created["id"], "user", "hello")
    assert created["id"] in _listed_ids(authed)


def test_preexisting_empties_hidden_real_sessions_kept(authed, store_env):
    empties = [store_env.create_session("claude")["id"] for _ in range(3)]
    real = store_env.create_session("claude", "real chat")
    store_env.add_message(real["id"], "user", "hi")
    listed = _listed_ids(authed)
    assert real["id"] in listed
    for sid in empties:
        assert sid not in listed


def test_adopted_history_row_listed_without_atlas_messages(authed, store_env):
    adopted = store_env.adopt_session(
        "claude", "from history", "/tmp",
        owner=store_env.owner_key(), agent_ref="hist-ref-1")
    assert adopted["id"] in _listed_ids(authed)


def test_prune_removes_only_stale_empties(store_env):
    stale_empty = store_env.create_session("claude")["id"]
    _backdate(store_env, stale_empty, 7200)
    fresh_empty = store_env.create_session("claude")["id"]
    stale_real = store_env.create_session("claude")["id"]
    store_env.add_message(stale_real, "user", "hi")
    _backdate(store_env, stale_real, 7200)
    stale_adopted = store_env.adopt_session(
        "claude", "hist", "/tmp", owner="owner-x", agent_ref="hist-ref-2")
    _backdate(store_env, stale_adopted["id"], 7200)

    removed = store_env.prune_empty_sessions()

    assert removed == 1
    assert store_env.get_session(stale_empty) is None
    # Fresh empty survives the grace window (create-then-send gap);
    # sessions with messages and adopted rows are never pruned.
    assert store_env.get_session(fresh_empty) is not None
    assert store_env.get_session(stale_real) is not None
    assert store_env.get_session(stale_adopted["id"]) is not None
