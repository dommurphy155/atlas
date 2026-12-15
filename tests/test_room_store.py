"""Room persistence tests (Phase 1 partition A): state machine, CAS, seq,
board mapping, ledger aggregation, archive/search, digest. No live agents.
"""
import pytest


@pytest.fixture()
def room_store(_db_env):
    from dashboard.api.services.room import store
    store.init_room_tables()
    store.init_room_tables()  # idempotent every boot
    return store


@pytest.fixture()
def room(room_store):
    return room_store.create_room("Fix auth", cwd="/srv/app", owner="alice",
                                  permission_modes={"claude": "ask",
                                                    "codex": "bogus"})


def _task(store, room_id, to="claude", intent="do it", **env):
    envelope = {"type": "implement", "from": "hermes", "to": to,
                "intent": intent, "objective": "done looks like tests pass",
                "scope_files": ["a.py"], "acceptance_criteria": ["tests pass"],
                "budget": {"max_harness_turns": 25}, **env}
    return store.create_task(room_id, envelope, chain_id="chain-1")


def _drive(store, task, *states):
    for state in states:
        task = store.transition_task(task["id"], state,
                                     expected_version=task["state_version"])
    return task


# ---------------------------------------------------------------- rooms
def test_create_room_defaults_and_owner_scoping(room_store, room):
    assert "owner" not in room
    assert room["cwd"] == "/srv/app" and room["status"] == "active"
    assert room["budgets"]["coordination_soft"] == 12
    assert room["budgets"]["coordination_hard"] == 20
    # Invalid permission mode normalises, never to full.
    assert room["permission_modes"] == {"claude": "ask",
                                        "codex": "approve_for_me"}
    assert room_store.get_room(room["id"], owner="alice") is not None
    assert room_store.get_room(room["id"], owner="bob") is None
    assert room_store.get_room(room["id"]) is not None  # internal read
    assert room_store.owned_by(room["id"], "alice") is True
    assert room_store.owned_by(room["id"], "") is False
    assert room_store.update_room(room["id"], owner="bob", title="x") is False
    assert room_store.update_room(room["id"], owner="alice",
                                  title="Renamed") is True
    with pytest.raises(ValueError):
        room_store.update_room(room["id"], archived_at=1)  # not allowlisted


def test_archive_search_and_restore(room_store, room):
    other = room_store.create_room("Other room", cwd="/srv/other",
                                   owner="alice")
    room_store.append_message(room["id"], "dominic", body="fix the login bug")
    _task(room_store, other["id"], intent="polish the dashboard")
    assert {r["id"] for r in room_store.list_rooms(owner="alice")} == \
        {room["id"], other["id"]}

    hits = room_store.search_rooms("alice", "login")
    assert [h["id"] for h in hits] == [room["id"]]
    assert "login" in hits[0]["snippet"] and hits[0]["match"] == "content"
    hits = room_store.search_rooms("alice", "polish")
    assert [h["id"] for h in hits] == [other["id"]]  # task intent searched
    assert room_store.search_rooms("bob", "login") == []  # owner-scoped
    assert room_store.search_rooms("alice", "%") == []  # wildcard escaped

    assert room_store.archive_room(room["id"], owner="bob") is False
    assert room_store.archive_room(room["id"], owner="alice") is True
    assert room["id"] not in {r["id"] for r in
                              room_store.list_rooms(owner="alice")}
    assert room["id"] in {r["id"] for r in room_store.list_rooms(
        owner="alice", include_archived=True)}
    assert room_store.search_rooms("alice", "login") == []
    assert room_store.unarchive_room(room["id"], owner="alice") is True
    assert room_store.get_room(room["id"])["status"] == "active"
    # State retained through archive: timeline still there.
    assert len(room_store.list_messages(room["id"])) == 1


def test_members(room_store, room):
    m = room_store.upsert_member(room["id"], "claude", chat_session_id="s1",
                                 role="writer", model="m1")
    assert m["status"] == "idle"
    m = room_store.upsert_member(room["id"], "claude", chat_session_id="s2",
                                 role="writer", status="active", model="m2")
    assert m["chat_session_id"] == "s2" and m["model"] == "m2"
    assert len(room_store.list_members(room["id"])) == 1  # upsert, not dup
    assert room_store.update_member(room["id"], "claude", status="blocked")
    with pytest.raises(ValueError):
        room_store.upsert_member(room["id"], "gpt")
    with pytest.raises(room_store.RoomError):
        room_store.upsert_member("nope", "claude")


# ------------------------------------------------------------- timeline
def test_message_seq_monotonic_hash_and_idempotency(room_store, room):
    other = room_store.create_room("B", owner="alice")
    msgs = [room_store.append_message(room["id"], "dominic", body=f"m{i}",
                                      mentions=["claude", "nobody"])
            for i in range(5)]
    assert [m["seq"] for m in msgs] == [1, 2, 3, 4, 5]
    assert msgs[0]["mentions"] == ["claude"]  # unknown mention dropped
    assert msgs[0]["content_hash"] == room_store.content_hash(
        "dominic", "text", "m0")
    # Per-room seq: the other room starts at 1.
    assert room_store.append_message(other["id"], "hermes",
                                     body="hi")["seq"] == 1
    replay = room_store.append_message(room["id"], "hermes", kind="plan",
                                       body="plan", idempotency_key="k1")
    again = room_store.append_message(room["id"], "hermes", kind="plan",
                                      body="plan", idempotency_key="k1")
    assert again["id"] == replay["id"] and again["seq"] == replay["seq"] == 6
    assert [m["seq"] for m in room_store.list_messages(
        room["id"], after_seq=4)] == [5, 6]
    assert [m["seq"] for m in room_store.list_messages(
        room["id"], limit=2)] == [5, 6]  # latest tail, oldest-first
    with pytest.raises(ValueError):
        room_store.append_message(room["id"], "mallory", body="x")
    with pytest.raises(ValueError):
        room_store.append_message(room["id"], "claude", kind="rant", body="x")


# ---------------------------------------------------------------- tasks
def test_task_happy_path_and_reject_cycle(room_store, room):
    task = _task(room_store, room["id"], idempotency_key="d1")
    assert task["state"] == "proposed" and task["state_version"] == 0
    assert task["envelope"]["task_id"] == task["id"]
    assert task["envelope"]["scope_files"] == ["a.py"]  # verbatim envelope
    dup = _task(room_store, room["id"], idempotency_key="d1")
    assert dup["id"] == task["id"]  # idempotent replay, no second task
    assert len(room_store.list_tasks(room["id"])) == 1

    task = _drive(room_store, task, "assigned", "accepted", "in_progress")
    task = room_store.transition_task(
        task["id"], "blocked", expected_version=task["state_version"],
        blocker={"reason": "needs API key", "needs": "key", "from": "dominic"})
    assert task["blocker"]["reason"] == "needs API key"
    task = _drive(room_store, task, "in_progress")
    assert task["blocker"] == {}  # cleared on unblock
    task = room_store.transition_task(
        task["id"], "done", expected_version=task["state_version"],
        result={"summary": "did it", "files_changed": ["a.py"]})
    assert task["result"]["summary"] == "did it"
    task = _drive(room_store, task, "verifying")
    task = room_store.transition_task(
        task["id"], "rejected", expected_version=task["state_version"],
        verdict={"verdict": "fail", "findings": ["a.py:1 bug"]})
    assert task["cycle"] == 1 and task["board_column"] == "Pending"
    task = _drive(room_store, task, "in_progress", "done", "verifying",
                  "approved")
    assert task["state"] == "approved" and task["cycle"] == 1
    # Lifecycle audit trail landed in room_event.
    events = room_store.list_events(room["id"], task_id=task["id"])
    assert [e["status"] for e in events] == [
        "assigned", "accepted", "in_progress", "blocked", "in_progress",
        "done", "verifying", "rejected", "in_progress", "done",
        "verifying", "approved"]


def test_invalid_transitions_and_terminal(room_store, room):
    task = _task(room_store, room["id"])
    for bad in ("accepted", "in_progress", "done", "approved", "proposed"):
        with pytest.raises(room_store.InvalidTransition):
            room_store.transition_task(task["id"], bad)
    with pytest.raises(room_store.InvalidTransition):
        room_store.transition_task(task["id"], "exploded")
    task = _drive(room_store, task, "cancelled")  # abort from proposed
    with pytest.raises(room_store.InvalidTransition):
        room_store.transition_task(task["id"], "assigned")  # terminal
    with pytest.raises(room_store.RoomError):
        room_store.transition_task("t_missing", "assigned")
    with pytest.raises(ValueError):
        _task(room_store, room["id"], to="gpt")
    with pytest.raises(ValueError):
        _task(room_store, room["id"], type="yolo")


def test_cas_conflict_changes_nothing(room_store, room):
    task = _task(room_store, room["id"])
    stale = task["state_version"]
    task = _drive(room_store, task, "assigned")
    with pytest.raises(room_store.StateVersionConflict):
        room_store.transition_task(task["id"], "accepted",
                                   expected_version=stale)
    after = room_store.get_task(task["id"])
    assert after["state"] == "assigned"
    assert after["state_version"] == task["state_version"]
    # Correct version still works after the conflict.
    assert _drive(room_store, after, "accepted")["state"] == "accepted"


def test_board_mapping(room_store, room):
    paths = {
        "Pending": [],
        "In progress": ["assigned", "accepted", "in_progress"],
        "Awaiting review": ["assigned", "accepted", "in_progress", "done"],
        "Blocked": ["assigned", "accepted", "in_progress", "blocked"],
        "Completed": ["assigned", "accepted", "in_progress", "done",
                      "verifying", "approved"],
        "Failed": ["failed"],
    }
    for column, path in paths.items():
        _drive(room_store, _task(room_store, room["id"], intent=column), *path)
    cancelled = _drive(room_store, _task(room_store, room["id"],
                                         intent="cancelled"), "cancelled")
    board = room_store.board(room["id"])
    assert list(board) == list(room_store.BOARD_COLUMNS)
    for column in paths:
        assert [t["intent"] for t in board[column]] == \
            ([column, "cancelled"] if column == "Failed" else [column])
    assert board["Failed"][1]["muted"] is True  # cancelled muted (§2.13)
    assert board["Failed"][0]["muted"] is False
    assert cancelled["board_column"] == "Failed"
    card = board["Completed"][0]
    assert card["elapsed_s"] >= 0 and card["tokens_in"] == 0
    assert card["checkpoint_ref"] == ""


# --------------------------------------------------------------- ledger
def test_ledger_aggregation(room_store, room):
    task = _task(room_store, room["id"])
    for i in range(3):
        room_store.record_ledger(room["id"], "coordination_step",
                                 agent="hermes", chain_id="chain-1",
                                 task_id=task["id"])
    room_store.record_ledger(room["id"], "activation", agent="claude",
                             chain_id="chain-1", task_id=task["id"],
                             tokens_in=100, tokens_out=50, tool_calls=4,
                             harness_turns=7, wall_clock_ms=9000,
                             model="m", provider="p", outcome="done")
    room_store.record_ledger(room["id"], "activation", agent="codex",
                             chain_id="chain-2", tokens_in=10, tokens_out=5)
    room_store.record_ledger(room["id"], "harness_turn", agent="claude",
                             chain_id="chain-1", task_id=task["id"],
                             harness_turns=1)

    agg = room_store.ledger_aggregate(room["id"], chain_id="chain-1")
    assert agg["coordination_steps"] == 3 and agg["activations"] == 1
    assert agg["tokens_total"] == 150 and agg["tool_calls"] == 4
    assert agg["harness_turns"] == 8 and agg["wall_clock_ms"] == 9000
    assert agg["by_agent"]["claude"]["activations"] == 1
    assert agg["by_agent"]["hermes"]["coordination_steps"] == 3
    assert "codex" not in agg["by_agent"]  # chain-scoped

    room_agg = room_store.ledger_aggregate(room["id"])
    assert room_agg["activations"] == 2 and room_agg["tokens_total"] == 165
    task_agg = room_store.ledger_aggregate(room["id"], task_id=task["id"])
    assert task_agg["coordination_steps"] == 3
    empty = room_store.ledger_aggregate(room["id"], chain_id="nope")
    assert empty["rows"] == 0 and empty["tokens_total"] == 0
    with pytest.raises(ValueError):
        room_store.record_ledger(room["id"], "vibes")


# -------------------------------------------------- checkpoints / events
def test_checkpoints_and_events(room_store, room):
    task = _task(room_store, room["id"])
    cp = room_store.record_checkpoint(
        room["id"], task_id=task["id"], ref="abc123", summary="auth fix",
        created_by="claude", diff_stats={"files": 2, "insertions": 10})
    assert cp["diff_stats"]["files"] == 2 and cp["kind"] == "git"
    assert room_store.list_checkpoints(room["id"], task_id=task["id"])[0][
        "id"] == cp["id"]
    assert room_store.update_checkpoint(cp["id"],
                                        rollback_state="pre_rollback")
    assert room_store.get_checkpoint(cp["id"])["rollback_state"] == \
        "pre_rollback"
    card = room_store.board(room["id"])["Pending"][0]
    assert card["checkpoint_ref"] == "abc123"

    e1 = room_store.append_event(room["id"], "claude", "tool_call",
                                 task_id=task["id"], name="edit",
                                 meta={"path": "a.py"})
    e2 = room_store.append_event(room["id"], "codex", "tool_call",
                                 name="read")
    assert e2["seq"] == e1["seq"] + 1 and e1["meta"]["path"] == "a.py"
    assert [e["agent"] for e in room_store.list_events(
        room["id"], agent="codex")] == ["codex"]


# ---------------------------------------------------------------- digest
def test_digest_content_versioning_and_cap(room_store, room):
    from dashboard.api.services.room import digest
    room_store.upsert_member(room["id"], "claude", role="writer",
                             status="active", model="m1")
    room_store.upsert_member(room["id"], "hermes", role="lead")
    room_store.update_room(room["id"], plan=[
        {"text": "fix auth", "owner": "claude", "done": True},
        {"text": "review it", "owner": "codex"}],
        pinned_decisions=["Codex is read-only"])
    room_store.append_message(room["id"], "dominic", body="go")

    working = _drive(room_store, _task(room_store, room["id"],
                                       intent="fix auth"),
                     "assigned", "accepted", "in_progress")
    blocked = _drive(room_store, _task(room_store, room["id"], to="codex",
                                       intent="review auth"),
                     "assigned", "accepted", "in_progress")
    room_store.transition_task(blocked["id"], "blocked",
                               blocker={"reason": "waiting on diff",
                                        "needs": "diff", "from": "claude"})
    done_task = _drive(room_store, _task(room_store, room["id"],
                                         intent="write tests"),
                       "assigned", "accepted", "in_progress", "done",
                       "verifying", "approved")
    room_store.record_checkpoint(room["id"], task_id=done_task["id"],
                                 ref="deadbeefcafe", created_by="claude")
    for _ in range(13):  # past soft limit 12
        room_store.record_ledger(room["id"], "coordination_step",
                                 agent="hermes", chain_id="chain-1")
    room_store.record_ledger(room["id"], "activation", agent="claude",
                             chain_id="chain-1", tokens_in=1000,
                             tokens_out=500)

    built = digest.build_digest(room["id"])
    content = built["content"]
    assert "Working on:" in content and "fix auth" in content
    assert "Finished:" in content and "write tests" in content
    assert "checkpoint deadbeefcafe" in content
    assert "Blocked:" in content and "waiting on diff" in content
    assert "needs diff from claude" in content
    assert "past soft limit 13/12" in content  # needs attention
    assert "- [x] fix auth (claude)" in content
    assert "- [ ] review it (codex)" in content
    assert "Codex is read-only" in content
    assert "write-owner claude" in content
    assert "chain steps 13/20" in content and "tokens 1500" in content
    assert built["data"]["board_counts"]["Blocked"] == 1
    assert built["data"]["budget"]["coordination_steps_worst_chain"] == 13
    assert built["source_seq"] == 1
    # Deterministic: same state + same now -> identical content.
    assert digest.build_digest(room["id"], now=built and 1_700_000_000)[
        "content"] == digest.build_digest(room["id"],
                                          now=1_700_000_000)["content"]

    saved = digest.regenerate_digest(room["id"])
    assert saved["version"] == 1 and saved["source_seq"] == 1
    room_store.append_message(room["id"], "claude", body="progress")
    saved2 = digest.regenerate_digest(room["id"])
    assert saved2["version"] == 2 and saved2["source_seq"] == 2
    assert room_store.get_latest_digest(room["id"])["version"] == 2
    assert [d["version"] for d in room_store.list_digests(room["id"])] == [2, 1]

    capped = digest.build_digest(room["id"], max_chars=300)
    assert len(capped["content"]) <= 300
    assert capped["content"].endswith("[digest truncated]")
    assert working["state"] == "in_progress"  # digest is read-only
    with pytest.raises(room_store.RoomError):
        digest.build_digest("nope")


def test_message_seq_unique_under_concurrent_writers(room_store, room):
    import threading
    errors = []

    def writer(n):
        try:
            for i in range(10):
                room_store.append_message(room["id"], "claude",
                                          body=f"w{n}-{i}")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    seqs = [m["seq"] for m in room_store.list_messages(room["id"])]
    assert seqs == list(range(1, 41))
