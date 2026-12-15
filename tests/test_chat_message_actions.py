"""Message actions: edit-and-resend / retry truncation + rewind honesty."""
from __future__ import annotations

import time

import pytest

# Importing the dashboard app pulls opentelemetry, whose _logs module
# emits a DeprecationWarning at import; the suite's error filter would
# fail whichever endpoint test imports the app first in the process.
pytestmark = pytest.mark.filterwarnings(
    "ignore:The opentelemetry._logs module is deprecated:DeprecationWarning")


@pytest.fixture
def store(_db_env):
    from dashboard.api.services.chat import store as s
    s.init_chat_tables()
    return s


def _seed(store, agent="claude", owner="alice"):
    sess = store.create_session(agent, owner=owner)
    sid = sess["id"]
    msgs = []
    for i, (role, text) in enumerate([
            ("user", "first question"), ("assistant", "first answer"),
            ("user", "second question"), ("assistant", "second answer"),
            ("user", "third question"), ("assistant", "third answer")]):
        msgs.append(store.add_message(sid, role, text,
                                      turn_id=f"t{i // 2}"))
    for i in range(3):
        store.add_event(sid, "tool_use", text=f"call{i}", turn_id=f"t{i}")
        store.add_event(sid, "done", status="done", turn_id=f"t{i}")
    return sid, msgs


def test_truncate_from_removes_later_messages_and_turn_events(store):
    sid, msgs = _seed(store)
    out = store.truncate_from(sid, msgs[2]["id"])  # second question
    assert out["removed_messages"] == 3
    assert [m["content"] for m in store.list_messages(sid)] == [
        "first question", "first answer", "second question"]
    # Events of turns t1/t2 gone, t0 kept.
    assert {e["turn_id"] for e in store.list_events(sid)} == {"t0"}
    assert [m["content"] for m in out["prior"]] == [
        "first question", "first answer"]


def test_truncate_first_message_keeps_only_it(store):
    sid, msgs = _seed(store)
    out = store.truncate_from(sid, msgs[0]["id"])
    assert out["removed_messages"] == 5
    assert store.list_events(sid) == []
    assert len(store.list_messages(sid)) == 1


def test_list_messages_limit_keeps_chronological_order(store):
    # Regression: the limited query ordered by the subquery's synthetic
    # rowid and returned the tail reversed.
    sid, _ = _seed(store)
    rows = store.list_messages(sid, limit=4)
    assert [m["content"] for m in rows] == [
        "second question", "second answer",
        "third question", "third answer"]


def test_truncate_unknown_message_is_none(store):
    sid, _ = _seed(store)
    assert store.truncate_from(sid, "nope") is None
    assert len(store.list_messages(sid)) == 6


def test_update_message_replaces_in_place(store):
    sid, msgs = _seed(store)
    assert store.update_message(sid, msgs[0]["id"], "edited")
    rows = store.list_messages(sid)
    assert rows[0]["id"] == msgs[0]["id"]
    assert rows[0]["content"] == "edited"
    assert len(rows) == 6  # no duplicate


def test_seed_prompt_carries_surviving_history_only():
    from dashboard.api.services.chat import rewind
    prior = [{"role": "user", "content": "keep me"},
             {"role": "assistant", "content": "kept answer"}]
    prompt = rewind.seed_prompt(prior, "edited question")
    assert "keep me" in prompt and "kept answer" in prompt
    assert prompt.rstrip().endswith("edited question")
    assert "never having happened" in prompt
    assert rewind.seed_prompt([], "solo") == "solo"


def test_codex_fork_point_requires_exact_mapping():
    from dashboard.api.services.chat import rewind

    def turn(tid, text):
        return {"id": tid, "items": [
            {"type": "userMessage",
             "content": [{"type": "text", "text": text}]}]}

    turns = [turn("a", "first question"), turn("b", "second question"),
             turn("c", "third question")]
    assert rewind.codex_fork_point(
        turns, ["first question"], "second question") == "a"
    # Seeded prompt in the thread: mapping must refuse, not guess.
    seeded = [turn("a", "[Context note] first question"),
              turn("b", "second question")]
    assert rewind.codex_fork_point(
        seeded, ["first question"], "second question") is None
    # No surviving prior turn: caller starts fresh instead.
    assert rewind.codex_fork_point(turns, [], "first question") is None


def _client_and_session(store, monkeypatch, agent="claude"):
    from tests._chat_helpers import signed_in_client
    client = signed_in_client("pw-message-actions", step_up=True)
    sid, msgs = _seed(store, agent=agent, owner=store.owner_key())
    store.update_session(sid, agent_ref="old-ref")
    sent = []

    async def fake_send(session_id, prompt, attachments=None, **kw):
        sent.append({"sid": session_id, "prompt": prompt, **kw})
        return {"ok": True}

    from dashboard.api.routers.chat_pkg import sessions as routes
    monkeypatch.setattr(routes.agent_svc, "send", fake_send)
    return client, sid, msgs, sent


def _wait_sent(sent):
    for _ in range(100):
        if sent:
            return sent[0]
        time.sleep(0.02)
    raise AssertionError("resend turn never started")


def test_edit_endpoint_truncates_seeds_and_resends(store, monkeypatch):
    client, sid, msgs, sent = _client_and_session(store, monkeypatch)
    r = client.post(f"/api/chat/sessions/{sid}/messages/{msgs[2]['id']}/edit",
                    json={"content": "second question, edited"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mechanism"] == "fresh-seeded"  # Claude cannot truncate
    assert body["removed_messages"] == 3
    rows = store.list_messages(sid)
    assert [m["content"] for m in rows] == [
        "first question", "first answer", "second question, edited"]
    assert rows[-1]["id"] == msgs[2]["id"]  # replaced, not duplicated
    assert {e["turn_id"] for e in store.list_events(sid)} <= {"t0", ""}
    # Fresh harness session: old ref cleared, seed carries survivors.
    assert store.get_session(sid)["agent_ref"] == ""
    call = _wait_sent(sent)
    assert call["reuse_message_id"] == msgs[2]["id"]
    assert "first question" in call["harness_prompt"]
    assert "third question" not in call["harness_prompt"]
    assert call["harness_prompt"].rstrip().endswith(
        "second question, edited")


def test_retry_endpoint_rewinds_to_preceding_user(store, monkeypatch):
    client, sid, msgs, sent = _client_and_session(store, monkeypatch)
    r = client.post(
        f"/api/chat/sessions/{sid}/messages/{msgs[3]['id']}/retry")
    assert r.status_code == 200, r.text
    assert [m["content"] for m in store.list_messages(sid)] == [
        "first question", "first answer", "second question"]
    call = _wait_sent(sent)
    assert call["prompt"] == "second question"


def test_edit_first_message_is_fresh_without_seed(store, monkeypatch):
    client, sid, msgs, sent = _client_and_session(store, monkeypatch)
    r = client.post(f"/api/chat/sessions/{sid}/messages/{msgs[0]['id']}/edit",
                    json={"content": "brand new first"})
    assert r.status_code == 200, r.text
    assert r.json()["mechanism"] == "fresh"
    assert [m["content"] for m in store.list_messages(sid)] == [
        "brand new first"]
    assert _wait_sent(sent)["harness_prompt"] is None


def test_edit_requires_auth_csrf_and_ownership(store, monkeypatch):
    from fastapi.testclient import TestClient
    from dashboard.api.main import app
    client, sid, msgs, _sent = _client_and_session(store, monkeypatch)
    anon = TestClient(app)
    r = anon.post(f"/api/chat/sessions/{sid}/messages/{msgs[0]['id']}/edit",
                  json={"content": "x"})
    assert r.status_code == 401
    # CSRF: strip the header the helper set.
    client.headers.pop("x-csrf-token", None)
    r = client.post(f"/api/chat/sessions/{sid}/messages/{msgs[0]['id']}/edit",
                    json={"content": "x"})
    assert r.status_code in (400, 403)
    # Foreign-owned session is invisible.
    other_sid, other_msgs = _seed(store, owner="someone-else")
    from tests._chat_helpers import signed_in_client
    client2 = signed_in_client("pw-message-actions", step_up=True)
    r = client2.post(
        f"/api/chat/sessions/{other_sid}/messages/{other_msgs[0]['id']}/edit",
        json={"content": "x"})
    assert r.status_code == 404
    assert len(store.list_messages(other_sid)) == 6  # untouched
