"""Room router (partition D): auth/CSRF, mention parsing, service seam.

The room backend (store/dispatcher) is built in parallel partitions;
these tests inject a fake service through the router's documented seam
and verify the HTTP face. No live agents.
"""
from __future__ import annotations

import pytest

from _chat_helpers import signed_in_client
from dashboard.api.routers import room as room_router
from dashboard.api.routers.room import board_from_tasks, parse_mentions

PW = "room-router-test-pw-1"


class FakeRoomService:
    def __init__(self):
        self.rooms = {}
        self.messages = []
        self.approvals = [{"id": "ap1", "agent": "claude", "status": "pending",
                           "action": "npm test", "risk": "ask"}]
        self.stopped = []
        self.seq = 0

    def list_rooms(self, owner, q, archived, limit, offset):
        rooms = [r for r in self.rooms.values()
                 if bool(r.get("archived")) == archived
                 and (not q or q.lower() in r["title"].lower())]
        return {"rooms": rooms[offset:offset + limit], "total": len(rooms)}

    def create_room(self, owner, title, cwd, permission_modes, budgets):
        room = {"id": "room1", "title": title or "Untitled room", "cwd": cwd,
                "status": "idle", "archived": False,
                "permission_modes": permission_modes, "budgets": budgets}
        self.rooms["room1"] = room
        return {"room": room}

    def get_room(self, owner, room_id):
        if room_id not in self.rooms:
            raise KeyError(room_id)
        return {"room": self.rooms[room_id],
                "members": [{"agent": a, "status": "idle"}
                            for a in ("hermes", "claude", "codex")],
                "budget": {"steps": 0, "soft_steps": 12, "hard_steps": 20,
                           "tokens": 0, "cycles": 0, "max_cycles": 3},
                "counts": {"pending_approvals": 1}}

    def update_room(self, owner, room_id, patch):
        self.rooms[room_id].update(patch)
        return {"room": self.rooms[room_id]}

    def archive_room(self, owner, room_id):
        self.rooms[room_id]["archived"] = True
        return {"room": self.rooms[room_id]}

    def restore_room(self, owner, room_id):
        self.rooms[room_id]["archived"] = False
        return {"room": self.rooms[room_id]}

    def delete_room(self, owner, room_id):
        del self.rooms[room_id]
        return {"ok": True}

    def post_human_message(self, owner, room_id, content, mentions,
                           unknown, routed, reply_to):
        self.seq += 1
        msg = {"id": f"m{self.seq}", "seq": self.seq, "author": "dominic",
               "kind": "text", "body": content, "mentions": mentions}
        self.messages.append(msg)
        return {"message": msg, "routed_to": routed}

    def get_timeline(self, owner, room_id, after_seq, limit):
        return {"items": [m for m in self.messages if m["seq"] > after_seq][:limit]}

    def list_tasks(self, owner, room_id):
        return {"tasks": [
            {"id": "t1", "state": "in_progress", "intent": "Implement"},
            {"id": "t2", "state": "done", "intent": "Review"},
            {"id": "t3", "state": "cancelled", "intent": "Old"},
        ]}

    def get_task(self, owner, room_id, task_id):
        return {"task": {"id": task_id, "state": "in_progress",
                         "envelope": {"intent": "Implement"}}}

    def list_approvals(self, owner, room_id, status):
        return {"approvals": self.approvals}

    def resolve_approval(self, owner, room_id, approval_id, decision):
        self.approvals[0]["status"] = decision
        return {"ok": True, "approval": self.approvals[0]}

    def stop_agent(self, owner, room_id, agent):
        self.stopped.append(agent)
        return {"ok": True}

    def stop_all(self, owner, room_id):
        self.stopped.append("all")
        return {"ok": True}

    def resume_room(self, owner, room_id, agent, task_id, budget_raise):
        return {"ok": True, "resumed": agent, "budget_raise": budget_raise}

    def redirect_room(self, owner, room_id, content, agent, mentions, routed):
        return {"ok": True, "routed_to": routed}

    def set_member_permission(self, owner, room_id, agent, mode):
        return {"member": {"agent": agent, "permission_mode": mode}}

    def list_checkpoints(self, owner, room_id):
        return {"checkpoints": [{"id": "cp1", "summary": "export button"}]}

    def compare_checkpoints(self, owner, room_id, a, b):
        return {"files": [{"path": "x.py", "additions": 3, "deletions": 1}]}

    def request_rollback(self, owner, room_id, checkpoint_id):
        return {"approval": {"id": "ap-rb", "kind": "rollback",
                             "checkpoint_id": checkpoint_id, "status": "pending"}}

    def get_digest(self, owner, room_id):
        return {"digest": {"working_on": [], "blocked": [], "version": 1}}


@pytest.fixture()
def client(_db_env):
    fake = FakeRoomService()
    room_router.set_room_service(fake)
    try:
        yield signed_in_client(PW, step_up=True), fake
    finally:
        room_router.set_room_service(None)


# --- mention grammar (§2.4) -------------------------------------------------

def test_mentions_default_to_hermes():
    assert parse_mentions("add an export button") == ([], [], ["hermes"])


def test_mentions_order_dedupe_and_unknown():
    mentions, unknown, routed = parse_mentions("@Codex then @claude, @codex again @bob")
    assert mentions == ["codex", "claude"]
    assert unknown == ["bob"]
    assert routed == ["codex", "claude"]


def test_mentions_all_expands_roster_order():
    assert parse_mentions("@all standup")[2] == ["hermes", "claude", "codex"]


def test_mentions_in_code_and_quotes_never_route():
    text = "run `@claude` please\n```\n@codex\n```\n> @hermes quoted"
    assert parse_mentions(text) == ([], [], ["hermes"])
    assert parse_mentions(text + "\n@claude real")[2] == ["claude"]


def test_board_column_mapping():
    board = board_from_tasks([
        {"id": "1", "state": "proposed"}, {"id": "2", "state": "verifying"},
        {"id": "3", "state": "approved"}, {"id": "4", "state": "timed_out"},
        {"id": "5", "state": "blocked"}, {"id": "6", "state": "in_progress"},
    ])
    assert [t["id"] for t in board["pending"]] == ["1"]
    assert [t["id"] for t in board["awaiting_review"]] == ["2"]
    assert [t["id"] for t in board["completed"]] == ["3"]
    assert [t["id"] for t in board["failed"]] == ["4"]


# --- HTTP face ---------------------------------------------------------------

def test_room_crud_search_archive(client):
    c, _ = client
    r = c.post("/api/room/rooms", json={"title": "Export button", "cwd": "/tmp/x"})
    assert r.status_code == 200, r.text
    assert r.json()["room"]["id"] == "room1"
    assert c.get("/api/room/rooms").json()["total"] == 1
    assert c.get("/api/room/search?q=export").json()["total"] == 1
    assert c.get("/api/room/search?q=zzz").json()["total"] == 0
    r = c.patch("/api/room/rooms/room1", json={"title": "Renamed"})
    assert r.json()["room"]["title"] == "Renamed"
    c.post("/api/room/rooms/room1/archive")
    assert c.get("/api/room/rooms").json()["total"] == 0
    assert c.get("/api/room/rooms?archived=true").json()["total"] == 1
    c.post("/api/room/rooms/room1/restore")
    assert c.get("/api/room/rooms").json()["total"] == 1
    assert c.delete("/api/room/rooms/room1").status_code == 200
    assert c.get("/api/room/rooms/room1").status_code == 404


def test_post_message_parses_mentions_server_side(client):
    c, _ = client
    c.post("/api/room/rooms", json={"title": "r"})
    r = c.post("/api/room/rooms/room1/messages",
               json={"content": "@claude implement it, cc @nobody"})
    body = r.json()
    assert body["mentions"] == ["claude"]
    assert body["unknown_mentions"] == ["nobody"]
    assert body["routed_to"] == ["claude"]
    # No mention -> Hermes; reply implicit mention -> that agent.
    r = c.post("/api/room/rooms/room1/messages", json={"content": "go"})
    assert r.json()["routed_to"] == ["hermes"]
    r = c.post("/api/room/rooms/room1/messages",
               json={"content": "and the tests?", "reply_to": "m1",
                     "reply_to_agent": "codex"})
    assert r.json()["routed_to"] == ["codex"]
    items = c.get("/api/room/rooms/room1/timeline?after_seq=1").json()["items"]
    assert [i["seq"] for i in items] == [2, 3]


def test_tasks_board_approvals_controls(client):
    c, fake = client
    c.post("/api/room/rooms", json={"title": "r"})
    board = c.get("/api/room/rooms/room1/tasks").json()["board"]
    assert [t["id"] for t in board["in_progress"]] == ["t1"]
    assert [t["id"] for t in board["awaiting_review"]] == ["t2"]
    assert [t["id"] for t in board["failed"]] == ["t3"]
    assert c.get("/api/room/rooms/room1/tasks/t1").json()["task"]["id"] == "t1"
    assert c.get("/api/room/rooms/room1/approvals").json()["approvals"]
    r = c.post("/api/room/rooms/room1/approvals/ap1", json={"decision": "allow_once"})
    assert r.json()["approval"]["status"] == "allow_once"
    assert c.post("/api/room/rooms/room1/approvals/ap1",
                  json={"decision": "maybe"}).status_code == 400
    c.post("/api/room/rooms/room1/stop", json={"agent": "claude"})
    c.post("/api/room/rooms/room1/stop-all")
    assert fake.stopped == ["claude", "all"]
    assert c.post("/api/room/rooms/room1/stop",
                  json={"agent": "bob"}).status_code == 400
    r = c.post("/api/room/rooms/room1/resume", json={"budget_raise": 5})
    assert r.json()["budget_raise"] == 5
    r = c.post("/api/room/rooms/room1/redirect",
               json={"content": "@codex check auth instead"})
    assert r.json()["routed_to"] == ["codex"]


def test_checkpoints_digest_and_codex_readonly(client):
    c, _ = client
    c.post("/api/room/rooms", json={"title": "r"})
    assert c.get("/api/room/rooms/room1/checkpoints").json()["checkpoints"]
    r = c.get("/api/room/rooms/room1/checkpoints/compare?a=cp1&b=cp2")
    assert r.json()["files"][0]["path"] == "x.py"
    r = c.post("/api/room/rooms/room1/checkpoints/cp1/rollback-request")
    assert r.json()["approval"]["kind"] == "rollback"
    assert c.get("/api/room/rooms/room1/digest").json()["digest"]["version"] == 1
    # Codex full access is refused at the router (§2.1.1).
    r = c.patch("/api/room/rooms/room1/members/codex",
                json={"permission_mode": "full"})
    assert r.status_code == 400
    r = c.patch("/api/room/rooms/room1/members/claude",
                json={"permission_mode": "full"})
    assert r.status_code == 200


def test_auth_and_csrf_required(client):
    c, _ = client
    c.cookies.clear()
    assert c.get("/api/room/rooms").status_code == 401


def test_csrf_required_for_mutations(_db_env):
    room_router.set_room_service(FakeRoomService())
    try:
        c = signed_in_client(PW, step_up=True)
        del c.headers["x-csrf-token"]
        assert c.post("/api/room/rooms", json={"title": "x"}).status_code == 403
    finally:
        room_router.set_room_service(None)


def test_backend_absent_is_honest_503(_db_env, monkeypatch):
    monkeypatch.setattr(room_router, "get_room_service", lambda: None)
    c = signed_in_client(PW, step_up=True)
    r = c.get("/api/room/rooms")
    assert r.status_code == 503
    assert "not available" in r.json()["error"]["detail"]


def test_store_adapter_end_to_end(_db_env, monkeypatch):
    """Real partition-A store behind the router (no fake): CRUD, message
    persistence with honest dispatch-unavailable, board, digest."""
    from dashboard.api.services.room.dispatcher import AgentEvent
    from dashboard.api.services.room.service import RoomService
    from tests.test_room_service import FakeAdapter
    adapters = {a: FakeAdapter(a, lambda ag, ctx: [
        AgentEvent.text_event("ok"), AgentEvent.result("DONE", "ok")])
        for a in ("hermes", "claude", "codex")}
    svc = RoomService(adapter_factory=lambda room: adapters)
    room_router.set_room_service(svc)
    c = signed_in_client(PW, step_up=True)
    r = c.post("/api/room/rooms", json={"title": "Real room", "cwd": "/tmp"})
    assert r.status_code == 200, r.text
    rid = r.json()["room"]["id"]
    assert [m["agent"] for m in r.json()["members"]] == [
        "hermes", "claude", "codex"]
    r = c.post(f"/api/room/rooms/{rid}/messages",
               json={"content": "@claude implement the export button"})
    assert r.json()["routed_to"] == ["claude"]
    assert r.json()["dispatch"] == "started"
    svc.wait_idle(rid)
    items = c.get(f"/api/room/rooms/{rid}/timeline").json()["items"]
    assert items[0]["author"] == "dominic"
    board = c.get(f"/api/room/rooms/{rid}/tasks").json()["board"]
    assert set(board) == {"pending", "in_progress", "awaiting_review",
                          "blocked", "completed", "failed"}
    assert c.get(f"/api/room/rooms/{rid}/digest").json()["digest"]["content"]
    assert c.get(f"/api/room/rooms/{rid}/approvals").json()["available"] is True
    assert c.post(f"/api/room/rooms/{rid}/stop-all").status_code == 200
    room_router.set_room_service(None)
    detail = c.get(f"/api/room/rooms/{rid}").json()
    assert detail["budget"]["soft_steps"] == 12
    assert detail["budget"]["hard_steps"] == 20
    # Foreign/unknown room is invisible.
    assert c.get("/api/room/rooms/nope").status_code == 404
