"""Per-row ownership tests for chat sessions and terminals (IDOR regression).

Chat sessions used to have no owner column: any authenticated session could
read/rename any transcript, list every PTY, and kill a shell it did not open.
"""

import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api.services.chat import store as s
    s.init_chat_tables()
    return s


def test_session_is_stamped_with_owner(store):
    s = store.create_session("claude", owner="alice")
    # The owner digest must never be serialized back to clients: routers
    # return these dicts verbatim, and the owner is derived from the
    # session cookie. Matching still works at the store layer.
    assert "owner" not in s
    assert store.owned_by(s["id"], "alice") is True
    assert store.owned_by(s["id"], "bob") is False
    assert store.owned_by(s["id"], "") is False
    assert all("owner" not in r for r in store.list_sessions(owner="alice"))


def test_get_session_hides_foreign_rows(store):
    s = store.create_session("claude", owner="alice")
    assert store.get_session(s["id"], owner="alice") is not None
    assert store.get_session(s["id"], owner="bob") is None
    # Unscoped read still works for internal callers holding the id.
    assert store.get_session(s["id"]) is not None


def test_list_sessions_filters_by_owner(store):
    a = store.create_session("claude", owner="alice")
    b = store.create_session("claude", owner="bob")
    ids = {x["id"] for x in store.list_sessions(owner="alice")}
    assert a["id"] in ids and b["id"] not in ids


def test_list_terminals_filters_by_owner():
    from dashboard.api.services.chat import terminal as t
    a = t.create(owner="alice")
    b = t.create(owner="bob")
    try:
        assert a["ok"] and b["ok"]
        ids = {x["id"] for x in t.list_terminals(owner="alice")}
        assert a["id"] in ids and b["id"] not in ids
        assert t.owned_by(a["id"], "alice") is True
        assert t.owned_by(a["id"], "bob") is False
    finally:
        t.kill(a["id"])
        t.kill(b["id"])


def test_terminal_requires_owner():
    from dashboard.api.services.chat import terminal as t
    res = t.create(owner="")
    assert res["ok"] is False
    assert "owner" in res["error"]