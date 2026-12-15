"""Room service bridge tests: fake adapters, real store+dispatcher."""
from __future__ import annotations

import asyncio

import pytest

from dashboard.api import db
from dashboard.api.services.room import store
from dashboard.api.services.room.dispatcher import AgentEvent
from dashboard.api.services.room.service import RoomService


class FakeAdapter:
    def __init__(self, agent, script):
        self.agent, self.script, self.calls = agent, script, []

    async def activate(self, room, agent, envelope, ctx):
        self.calls.append((agent, ctx.prompt, envelope))
        for ev in self.script(agent, ctx):
            yield ev

    async def interrupt(self, agent):
        return True

    async def stop(self, agent=None):
        return None


def _svc(tmp_path, monkeypatch, scripts):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    adapters = {a: FakeAdapter(a, scripts.get(a, lambda ag, ctx: [
        AgentEvent.text_event(f"{ag} reply"),
        AgentEvent.result("DONE", "ok")]))
        for a in ("hermes", "claude", "codex")}
    svc = RoomService(adapter_factory=lambda room: adapters)
    room = svc.create_room("owner1", "Test", str(tmp_path), {}, {})["room"]
    return svc, adapters, room


def test_post_wakes_hermes_and_persists(tmp_path, monkeypatch):
    svc, adapters, room = _svc(tmp_path, monkeypatch, {})
    out = svc.post_human_message("owner1", room["id"], "build it",
                                 [], [], ["hermes"], None)
    assert out["dispatch"] == "started"
    svc.wait_idle(room["id"])
    assert adapters["hermes"].calls
    bodies = [m["body"] for m in store.list_messages(room["id"])]
    assert "build it" in bodies and "hermes reply" in bodies


def test_delegation_creates_task_on_board(tmp_path, monkeypatch):
    env = {"from": "hermes", "to": "claude", "type": "implement",
           "intent": "add feature", "objective": "add x.py",
           "scope_files": ["x.py"], "acceptance_criteria": ["works"],
           "output_format": "summary + files changed",
           "budget": {"max_harness_turns": 5}}
    scripts = {"hermes": lambda ag, ctx: [
        AgentEvent.delegation(env), AgentEvent.result("DONE", "delegated")]}
    svc, adapters, room = _svc(tmp_path, monkeypatch, scripts)
    svc.post_human_message("owner1", room["id"], "go", [], [], ["hermes"], None)
    svc.wait_idle(room["id"])
    tasks = svc.list_tasks("owner1", room["id"])["tasks"]
    assert tasks and tasks[0]["to_agent"] == "claude"
    assert adapters["claude"].calls


def test_malformed_delegation_rejected(tmp_path, monkeypatch):
    scripts = {"hermes": lambda ag, ctx: [
        AgentEvent.delegation({"to": "claude"}),
        AgentEvent.result("DONE", "tried")]}
    svc, adapters, room = _svc(tmp_path, monkeypatch, scripts)
    svc.post_human_message("owner1", room["id"], "go", [], [], ["hermes"], None)
    svc.wait_idle(room["id"])
    assert not adapters["claude"].calls
    assert svc.list_tasks("owner1", room["id"])["tasks"] == []


def test_agent_prose_mention_never_routes(tmp_path, monkeypatch):
    scripts = {"hermes": lambda ag, ctx: [
        AgentEvent.text_event("@claude do it @codex check"),
        AgentEvent.result("DONE", "ok")]}
    svc, adapters, room = _svc(tmp_path, monkeypatch, scripts)
    svc.post_human_message("owner1", room["id"], "hi", [], [], ["hermes"], None)
    svc.wait_idle(room["id"])
    assert not adapters["claude"].calls and not adapters["codex"].calls


def test_stop_all_and_rollback_card(tmp_path, monkeypatch):
    svc, adapters, room = _svc(tmp_path, monkeypatch, {})
    assert svc.stop_all("owner1", room["id"])["ok"]
    cp = store.record_checkpoint(room["id"], ref="abc", summary="cp")
    out = svc.request_rollback("owner1", room["id"], cp["id"])
    assert out["approval"]["tool"] == "rollback"
    approvals = svc.list_approvals("owner1", room["id"], None)["approvals"]
    assert any(a["tool"] == "rollback" for a in approvals)


def test_foreign_room_refused(tmp_path, monkeypatch):
    svc, adapters, room = _svc(tmp_path, monkeypatch, {})
    with pytest.raises(KeyError):
        svc.post_human_message("other", room["id"], "hi", [], [], ["hermes"], None)
