"""Atlas Operator backend tests (Phases 0-3, backend lane).

Fake-brain transport seam only — no network, no real keys.
"""
from __future__ import annotations

import asyncio
import json

import pytest


@pytest.fixture()
def atlas_db(_db_env):
    from dashboard.api.services.atlas import store as atlas_store
    from dashboard.api.services.chat import store as chat_store
    chat_store.init_chat_tables()
    atlas_store.ensure()
    return _db_env


def _cand(provider="kilo", model="free/model", tier="no_api_key",
          cost="keyless", **kw):
    from dashboard.api.services.atlas.brain import Candidate
    defaults = dict(provider=provider, model=model, tier=tier,
                    cost_class=cost, tool_evidence="yes",
                    context_length=128000)
    defaults.update(kw)
    return Candidate(**defaults)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------
class TestRegistration:
    def test_runnable_agents_consolidated(self):
        from dashboard.api.routers.chat_pkg import discovery, meta, sessions, terminals, ws
        from dashboard.api.services.chat.agents import HARNESS_AGENTS, RUNNABLE_AGENTS
        assert RUNNABLE_AGENTS[0] == "atlas"
        assert set(HARNESS_AGENTS) == {"claude", "codex", "hermes",
                                       "opencode", "pi"}
        for mod in (discovery, meta, sessions, terminals, ws):
            assert mod.RUNNABLE_AGENTS is RUNNABLE_AGENTS

    def test_atlas_not_a_harness_adapter(self):
        from dashboard.api.services.chat import providers
        assert providers.get("atlas") is None
        assert "atlas" not in providers.names()

    def test_atlas_model_lane_validation(self):
        from dashboard.api.services.chat.agents import valid_atlas_model
        assert valid_atlas_model("")
        assert valid_atlas_model("kilo/kilo-auto/free")
        assert valid_atlas_model("openrouter/meta/muse:free")
        assert not valid_atlas_model("justamodel")
        assert not valid_atlas_model("provider/")
        assert not valid_atlas_model("/model")
        assert not valid_atlas_model("provider/model with spaces")
        assert not valid_atlas_model("-provider/model")

    def test_agents_endpoint_lists_atlas_first(self, atlas_db, monkeypatch):
        from tests._chat_helpers import signed_in_client
        client = signed_in_client("correct horse battery", step_up=False)
        resp = client.get("/api/chat/agents")
        assert resp.status_code == 200
        agents = resp.json()["agents"]
        assert agents[0]["name"] == "atlas"
        assert agents[0]["installed"] is True
        assert "configured" in agents[0]

    def test_create_atlas_session_and_pin_validation(self, atlas_db):
        from tests._chat_helpers import signed_in_client
        client = signed_in_client("correct horse battery", step_up=False)
        ok = client.post("/api/chat/sessions",
                         json={"agent": "atlas", "model": ""})
        assert ok.status_code == 200, ok.text
        assert ok.json()["session"]["agent"] == "atlas"
        pinned = client.post(
            "/api/chat/sessions",
            json={"agent": "atlas", "model": "kilo/kilo-auto/free"})
        assert pinned.status_code == 200, pinned.text
        bad = client.post("/api/chat/sessions",
                          json={"agent": "atlas", "model": "nope"})
        assert bad.status_code == 400
        bad_provider = client.post(
            "/api/chat/sessions",
            json={"agent": "atlas", "model": "nosuchprovider/model"})
        assert bad_provider.status_code == 400

    def test_default_agent_can_be_atlas(self, atlas_db):
        from tests._chat_helpers import signed_in_client
        client = signed_in_client("correct horse battery", step_up=False)
        resp = client.post("/api/chat/settings",
                           json={"values": {"chat_default_agent": "atlas"}})
        assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Brain router gates / paid boundary
# ---------------------------------------------------------------------------
class TestBrainRouter:
    def test_auto_free_never_selects_paid(self, atlas_db):
        from dashboard.api.services.atlas import brain
        paid = _cand("openai", "gpt-x", tier="paid", cost="paid",
                     prompt_price=0.00001, completion_price=0.00003)
        free = _cand()
        choice = brain.choose("planner", candidates=[paid, free],
                              excluded=[])
        assert choice.selected.provider == "kilo"
        assert choice.paid_boundary.provider == "openai"

    def test_unknown_pricing_never_free(self, atlas_db):
        from dashboard.api.services.atlas import brain
        unknown = _cand("nvidia", "some/model", tier="free",
                        cost="unknown", prompt_price=None,
                        completion_price=None)
        choice = brain.choose("planner", candidates=[unknown], excluded=[])
        assert choice.selected is None
        assert choice.paid_boundary is not None
        assert choice.paid_boundary.cost_label == "Price unknown"
        assert unknown.estimate_cost(1000, 1000) is None

    def test_catalogue_unknown_pricing_classified_unknown(self, atlas_db):
        from dashboard.api.services.atlas.brain import candidate_from_catalogue
        # NVIDIA shape: no pricing published, is_free defaults True.
        item = {"id": "meta/llama", "is_free": True,
                "pricing_known": False, "prompt_price": 0.0,
                "completion_price": 0.0, "context_length": 0,
                "modalities": ["text"], "tool_calling": None}
        cand = candidate_from_catalogue("nvidia", "free", item, 0)
        assert cand.cost_class == "unknown"
        # Verified $0 pricing is free.
        item2 = {**item, "pricing_known": True, "tool_calling": True}
        cand2 = candidate_from_catalogue("openrouter", "free", item2, 0)
        assert cand2.cost_class == "free"
        # Priced model on a free-tier provider counts as paid.
        item3 = {**item, "pricing_known": True, "prompt_price": 0.001,
                 "completion_price": 0.002, "is_free": False}
        cand3 = candidate_from_catalogue("openrouter", "free", item3, 0)
        assert cand3.cost_class == "paid"

    def test_hard_gates(self, atlas_db):
        from dashboard.api.services.atlas import brain
        no_tools = _cand(model="a", tool_evidence="no")
        small_ctx = _cand(model="b", context_length=4000)
        choice = brain.choose("planner",
                              candidates=[no_tools, small_ctx], excluded=[])
        assert choice.selected is None
        reasons = " ".join(c.excluded for c in choice.excluded)
        assert "tool-calling" in reasons
        assert "context" in reasons

    def test_cooldown_gate(self, atlas_db):
        from dashboard.api.services.atlas import brain, store
        store.route_record("kilo", "free/model", outcome="rate_limited",
                           cooldown_s=600)
        choice = brain.choose("planner", candidates=[_cand()], excluded=[])
        assert choice.selected is None
        assert "cooldown" in choice.excluded[0].excluded

    def test_voice_vs_planner_lane(self, atlas_db):
        from dashboard.api.services.atlas import brain, store
        fast = _cand("kilo", "fast", catalogue_rank=5)
        strong = _cand("groq", "strong", tier="free", cost="free",
                       catalogue_rank=0, context_length=1000000)
        store.route_record("kilo", "fast", outcome="success",
                           latency_ms=200)
        store.route_record("groq", "strong", outcome="success",
                           latency_ms=9000)
        voice = brain.choose("voice", candidates=[strong, fast],
                             excluded=[])
        planner = brain.choose("planner", candidates=[fast, strong],
                               excluded=[])
        assert voice.selected.model == "fast"
        assert planner.selected.model == "strong"

    def test_pin_beats_scoring_but_not_paid_boundary(self, atlas_db):
        from dashboard.api.services.atlas import brain
        free = _cand()
        other = _cand("openrouter", "other", tier="free", cost="free",
                      catalogue_rank=0)
        choice = brain.choose("planner", pin="kilo/free/model",
                              candidates=[other, free], excluded=[])
        assert choice.selected.provider == "kilo"
        paid = _cand("openai", "gpt-x", tier="paid", cost="paid",
                     prompt_price=0.001, completion_price=0.002)
        choice2 = brain.choose("planner", pin="openai/gpt-x",
                               candidates=[free, paid], excluded=[])
        assert choice2.selected is None
        assert choice2.paid_boundary.provider == "openai"

    def test_auto_best_requires_allowlist_and_consent(self, atlas_db):
        from dashboard.api.services.atlas import brain, store
        store.set_settings({"atlas_brain_policy": "auto_best",
                            "atlas_paid_allowlist": "openai"})
        paid = _cand("openai", "gpt-x", tier="paid", cost="paid",
                     prompt_price=0.000001, completion_price=0.000002)
        choice = brain.choose("planner", candidates=[paid], excluded=[])
        assert choice.selected is None  # no consent yet
        store.consent_add("openai", 0.5)
        choice2 = brain.choose("planner", candidates=[
            _cand("openai", "gpt-x", tier="paid", cost="paid",
                  prompt_price=0.000001, completion_price=0.000002)],
            excluded=[])
        assert choice2.selected is not None
        assert choice2.selected.cost_class == "paid"

    def test_gather_skips_unconfigured_providers(self, atlas_db):
        from dashboard.api.services.atlas import brain
        fetched = []

        def catalogue(provider):
            fetched.append(provider)
            return {"ok": True, "models": [{
                "id": "m1", "pricing_known": True, "prompt_price": 0.0,
                "completion_price": 0.0, "is_free": True,
                "context_length": 64000, "modalities": ["text"],
                "tool_calling": True, "score_hint": 0}]}

        rows = [
            {"key": "openrouter", "tier": "free", "requires_key": True,
             "enabled": 0},
            {"key": "kilo", "tier": "no_api_key", "requires_key": False,
             "enabled": 0},
            {"key": "openai", "tier": "paid", "requires_key": True,
             "enabled": 0},
        ]
        candidates, excluded = brain.gather_candidates(
            provider_rows=rows, catalogue_fn=catalogue,
            local_settings_fn=lambda: {})
        assert fetched == ["kilo"]
        assert [c.provider for c in candidates] == ["kilo"]
        assert any("no enabled key" in c.excluded for c in excluded)


# ---------------------------------------------------------------------------
# Agent loop with fake transport
# ---------------------------------------------------------------------------
def _scripted_transport(script):
    """script: list of chunk-lists, one per model call. Records payloads."""
    calls = []

    async def transport(payload):
        calls.append(payload)
        chunks = script[min(len(calls) - 1, len(script) - 1)]
        for chunk in chunks:
            yield chunk

    transport.calls = calls
    return transport


def _text_chunk(text, usage=None):
    return {"choices": [{"delta": {"content": text},
                         "finish_reason": "stop"}],
            "usage": usage or {"prompt_tokens": 100,
                               "completion_tokens": 50}}


def _tool_chunk(name, args, call_id="call_1"):
    return {"choices": [{"delta": {"tool_calls": [{
        "index": 0, "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]},
        "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10}}


@pytest.fixture()
def atlas_session(atlas_db):
    from dashboard.api.services.chat import store as chat_store
    owner = chat_store.owner_key() or "owner-test"
    # owner_key needs an admin row; fall back to a fixed owner and
    # monkeypatch where needed. create_session stamps what we pass.
    created = chat_store.create_session(
        "atlas", "Atlas test", "", "/tmp", owner=owner,
        permission_mode="ask")
    return created


class TestLoop:
    def test_loop_tool_call_and_done_meta(self, atlas_db, atlas_session,
                                          monkeypatch):
        from dashboard.api.services.atlas import brain, loop
        from dashboard.api.services.chat import runtime
        transport = _scripted_transport([
            [_tool_chunk("atlas_agents_status", {})],
            [_text_chunk("Claude is idle.")],
        ])
        loop.set_transport(transport)
        choice = brain.BrainChoice(
            lane="planner", policy="auto_free",
            chain=[_cand(reason="test brain")])
        monkeypatch.setattr(brain, "choose",
                            lambda lane, pin="": choice)
        try:
            result = asyncio.run(runtime.send(
                atlas_session["id"], "what are my agents doing?"))
        finally:
            loop.set_transport(None)
        assert result["ok"], result
        # _atlas_route contract on every model call
        for payload in transport.calls:
            assert payload["_atlas_route"] == {
                "provider": "kilo", "model": "free/model"}
            assert payload["parallel_tool_calls"] is False
        from dashboard.api.services.chat import store as chat_store
        messages = chat_store.list_messages(atlas_session["id"])
        assert messages[-1]["role"] == "assistant"
        assert "Claude is idle" in messages[-1]["content"]
        events = chat_store.list_events(atlas_session["id"], limit=100)
        kinds = [e["kind"] for e in events]
        assert "tool_use" in kinds and "tool_result" in kinds
        tool_result = next(e for e in events if e["kind"] == "tool_result")
        meta = json.loads(tool_result["meta"])
        assert meta["card"]["kind"] == "agents"
        done = next(e for e in events if e["kind"] == "done")
        done_meta = json.loads(done["meta"])
        assert done_meta["usage"]["input_tokens"] == 200
        assert done_meta["cost_usd"] == 0.0
        assert done_meta["brain"]["provider"] == "kilo"
        # Audit row for the tool call
        from dashboard.api.services.atlas import store as atlas_store
        actions = atlas_store.audit_list()
        assert actions and actions[0]["tool"] == "atlas.agents.status"
        assert actions[0]["decision"] == "allowed"
        assert actions[0]["tier"] == 0

    def test_voice_can_chain_more_than_four_distinct_tools(
            self, atlas_db, atlas_session, monkeypatch):
        from dashboard.api.services.atlas import brain, loop
        from dashboard.api.services.chat import runtime
        script = [[_tool_chunk("atlas_agents_status", {"probe": i})]
                  for i in range(6)]
        script.append([_text_chunk("All six checks are done.")])
        transport = _scripted_transport(script)
        loop.set_transport(transport)
        choice = brain.BrainChoice(lane="voice", policy="auto_free", chain=[_cand()])
        monkeypatch.setattr(brain, "choose", lambda lane, pin="": choice)
        try:
            result = asyncio.run(runtime.send(atlas_session["id"], "check six things", lane="voice"))
        finally:
            loop.set_transport(None)
        assert result["ok"], result
        assert len(transport.calls) == 7

    def test_same_tool_call_five_times_stops_loop(
            self, atlas_db, atlas_session, monkeypatch):
        from dashboard.api.services.atlas import brain, loop
        from dashboard.api.services.chat import runtime, store as chat_store
        transport = _scripted_transport([[_tool_chunk("atlas_agents_status", {})]])
        loop.set_transport(transport)
        choice = brain.BrainChoice(lane="voice", policy="auto_free", chain=[_cand()])
        monkeypatch.setattr(brain, "choose", lambda lane, pin="": choice)
        try:
            result = asyncio.run(runtime.send(atlas_session["id"], "check agents", lane="voice"))
        finally:
            loop.set_transport(None)
        assert result["ok"], result
        assert len(transport.calls) == 5
        events = chat_store.list_events(atlas_session["id"], limit=100)
        assert any("repeated the same tool call five times" in (e.get("text") or "") for e in events)

    def test_paid_boundary_asks_and_denial_spends_nothing(
            self, atlas_db, atlas_session, monkeypatch):
        from dashboard.api.services.atlas import brain, loop
        from dashboard.api.services.chat import runtime
        transport = _scripted_transport([[_text_chunk("paid answer")]])
        loop.set_transport(transport)
        paid = _cand("openai", "gpt-x", tier="paid", cost="paid",
                     prompt_price=0.001, completion_price=0.002)
        paid.excluded = "paid boundary"
        choice = brain.BrainChoice(lane="planner", policy="auto_free",
                                   chain=[], paid_boundary=paid)
        monkeypatch.setattr(brain, "choose",
                            lambda lane, pin="": choice)
        try:
            async def run():
                task = asyncio.create_task(runtime.send(
                    atlas_session["id"], "hello"))
                # Wait for the approval card, then deny it.
                for _ in range(200):
                    await asyncio.sleep(0.01)
                    pending = runtime.pending_approvals(
                        atlas_session["id"])
                    if pending:
                        await runtime.resolve_approval(
                            atlas_session["id"], pending[0], "deny")
                        break
                return await asyncio.wait_for(task, 10)
            result = asyncio.run(run())
        finally:
            loop.set_transport(None)
        assert result["ok"]  # turn completes with explanation
        assert transport.calls == []  # never called the paid brain
        from dashboard.api.services.chat import store as chat_store
        messages = chat_store.list_messages(atlas_session["id"])
        assert "paid boundary" in messages[-1]["content"]

    def test_fallback_switch_on_429(self, atlas_db, atlas_session,
                                    monkeypatch):
        from dashboard.api.services.atlas import brain, loop
        from dashboard.api.services.chat import runtime
        calls = {"n": 0}

        async def transport(payload):
            calls["n"] += 1
            if calls["n"] == 1:
                raise loop.BrainError("rate limited", status=429,
                                      kind="rate_limited")
                yield  # pragma: no cover
            yield _text_chunk("fallback answer")

        loop.set_transport(transport)
        choice = brain.BrainChoice(
            lane="planner", policy="auto_free",
            chain=[_cand(), _cand("openrouter", "other", tier="free",
                                  cost="free")])
        monkeypatch.setattr(brain, "choose",
                            lambda lane, pin="": choice)
        try:
            result = asyncio.run(runtime.send(atlas_session["id"], "hi"))
        finally:
            loop.set_transport(None)
        assert result["ok"], result
        from dashboard.api.services.chat import store as chat_store
        messages = chat_store.list_messages(atlas_session["id"])
        assert "fallback answer" in messages[-1]["content"]

    def test_cancel_atlas_turn(self, atlas_db, atlas_session, monkeypatch):
        from dashboard.api.services.atlas import brain, loop
        from dashboard.api.services.chat import runtime

        async def transport(payload):
            await asyncio.sleep(30)
            yield _text_chunk("too late")

        loop.set_transport(transport)
        choice = brain.BrainChoice(lane="planner", policy="auto_free",
                                   chain=[_cand()])
        monkeypatch.setattr(brain, "choose",
                            lambda lane, pin="": choice)
        try:
            async def run():
                assert await runtime.try_begin(atlas_session["id"])
                task = asyncio.create_task(runtime.send(
                    atlas_session["id"], "slow"))
                await asyncio.sleep(0.2)
                assert await runtime.cancel(atlas_session["id"])
                result = await asyncio.wait_for(task, 10)
                runtime.release(atlas_session["id"])
                return result
            result = asyncio.run(run())
        finally:
            loop.set_transport(None)
        assert result["status"] == "failed"
        assert result["error"] == "cancelled"
        assert not runtime.is_busy(atlas_session["id"])


# ---------------------------------------------------------------------------
# Tools: tiers, audit, undo, memory, kill switch
# ---------------------------------------------------------------------------
def _ctx(atlas_session, mode="ask", approve=None):
    from dashboard.api.services.atlas.tools import ToolContext
    from dashboard.api.services.chat import store as chat_store
    return ToolContext(session_id=atlas_session["id"],
                       owner=chat_store.owner_key() or "owner-test",
                       cwd="/tmp", permission_mode=mode,
                       approve=approve)


class TestTools:
    def test_t1_appearance_set_and_undo(self, atlas_db, atlas_session):
        from dashboard.api.services import appearance_service
        from dashboard.api.services.atlas import tools
        before = appearance_service.read_state()
        result = asyncio.run(tools.execute(
            _ctx(atlas_session), "atlas_appearance_set",
            {"values": {"theme": "mono"}}))
        assert result["ok"], result
        assert appearance_service.read_state()["theme"] == "mono"
        assert result["undo_id"]
        undone = asyncio.run(tools.execute(
            _ctx(atlas_session), "atlas_undo_apply", {}))
        assert undone["ok"], undone
        assert appearance_service.read_state()["theme"] == before["theme"]

    def test_t2_cards_in_ask_and_denial_blocks(self, atlas_db,
                                               atlas_session):
        from dashboard.api.services.atlas import tools
        seen = []

        async def deny(payload):
            seen.append(payload)
            return "deny"

        result = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="ask", approve=deny),
            "atlas_models_switch_global",
            {"provider": "kilo", "model": "kilo-auto/free"}))
        assert not result["ok"]
        assert result["decision"] == "denied"
        assert seen and seen[0]["no_remembered"] is True
        from dashboard.api.services.atlas import store as atlas_store
        assert atlas_store.audit_list()[0]["decision"] == "denied"

    def test_t3_always_cards_even_in_full(self, atlas_db, atlas_session):
        from dashboard.api.services.atlas import tools
        seen = []

        async def deny(payload):
            seen.append(payload)
            return "deny"

        result = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full", approve=deny),
            "atlas_sessions_delete",
            {"session_id": "some-other-session"}))
        assert not result["ok"]
        assert seen, "T3 must card even in full mode"
        assert seen[0]["can_always"] is False

    def test_t4_hard_denies(self, atlas_db, atlas_session):
        from dashboard.api.services.atlas import tools
        # Secret path in args
        result = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full"),
            "atlas_vault_read", {"path": "../../.ssh/id_rsa"}))
        assert not result["ok"] and result["tier"] == 4
        # Config key outside allowlist
        result = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full"),
            "atlas_config_set", {"values": {"LD_PRELOAD": "/tmp/x.so"}}))
        assert not result["ok"] and result["tier"] == 4
        # Self-approval
        result = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full"),
            "atlas_approvals_decide",
            {"session_id": atlas_session["id"], "approval_id": "x",
             "decision": "allow"}))
        assert not result["ok"] and result["tier"] == 4
        # Unknown tool
        result = asyncio.run(tools.execute(
            _ctx(atlas_session), "atlas_keys_remove", {}))
        assert not result["ok"]

    def test_kill_switch_blocks_mutations_not_reads(
            self, atlas_db, atlas_session):
        from dashboard.api.services.atlas import store as atlas_store
        from dashboard.api.services.atlas import tools
        atlas_store.set_kill_switch(True)
        try:
            read = asyncio.run(tools.execute(
                _ctx(atlas_session), "atlas_agents_status", {}))
            assert read["ok"]
            write = asyncio.run(tools.execute(
                _ctx(atlas_session), "atlas_appearance_set",
                {"values": {"theme": "mono"}}))
            assert not write["ok"]
            assert "kill switch" in write["error"]
        finally:
            atlas_store.set_kill_switch(False)

    def test_memory_remember_search_forget_undo(self, atlas_db,
                                                atlas_session):
        from dashboard.api.services.atlas import store as atlas_store
        from dashboard.api.services.atlas import tools
        result = asyncio.run(tools.execute(
            _ctx(atlas_session), "atlas_memory_remember",
            {"text": "Dominic prefers tea with two sugars",
             "kind": "preference", "explicit": True}))
        assert result["ok"], result
        mid = result["memory"]["id"]
        hits = atlas_store.memory_search("tea sugars")
        assert hits and hits[0]["id"] == mid
        forgotten = asyncio.run(tools.execute(
            _ctx(atlas_session), "atlas_memory_forget",
            {"memory_id": mid}))
        assert forgotten["ok"]
        assert atlas_store.memory_get(mid) is None
        undone = asyncio.run(tools.execute(
            _ctx(atlas_session), "atlas_undo_apply", {}))
        assert undone["ok"]
        assert atlas_store.memory_get(mid) is not None

    def test_memory_secret_scanner_refuses(self, atlas_db):
        from dashboard.api.services.atlas import store as atlas_store
        with pytest.raises(ValueError):
            atlas_store.memory_add("my key is sk-1234567890abcdef")
        with pytest.raises(ValueError):
            atlas_store.memory_add("password=hunter2")
        assert atlas_store.memory_list() == []

    def test_memory_retrieval_local_only(self, atlas_db):
        from dashboard.api.services.atlas import store as atlas_store
        atlas_store.memory_add("private local fact about tea",
                               local_only=True, pinned=True)
        cloud = atlas_store.memory_retrieve("tea", local_brain=False)
        local = atlas_store.memory_retrieve("tea", local_brain=True)
        assert cloud == []
        assert len(local) == 1

    def test_config_set_diff_backup_undo(self, atlas_db, atlas_session,
                                         monkeypatch, tmp_path):
        from dashboard.api import config as dash_config
        from dashboard.api.services import config_service
        env_file = tmp_path / ".env"
        env_file.write_text("MAX_RETRIES=5\n")
        monkeypatch.setattr(config_service, "ENV_FILE", env_file)
        monkeypatch.setattr(dash_config, "ENV_FILE", env_file)
        from dashboard.api.services.atlas import tools
        result = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full"), "atlas_config_set",
            {"values": {"MAX_RETRIES": "9"}}))
        assert result["ok"], result
        assert result["changes"] == [
            {"key": "MAX_RETRIES", "from": "5", "to": "9"}]
        assert "MAX_RETRIES=9" in env_file.read_text()
        undone = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full"), "atlas_undo_apply", {}))
        assert undone["ok"], undone
        assert "MAX_RETRIES=5" in env_file.read_text()

    def test_delegate_creates_session_and_sends(
            self, atlas_db, atlas_session, monkeypatch):
        from dashboard.api.services.atlas import tools
        from dashboard.api.services.chat import runtime
        from dashboard.api.services.chat import store as chat_store
        sent = {}

        async def fake_send(session_id, prompt, attachments=None, **kw):
            sent["session_id"] = session_id
            sent["prompt"] = prompt
            return {"ok": True, "status": "done"}

        monkeypatch.setattr(runtime, "send", fake_send)
        result = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full"), "atlas_agents_delegate",
            {"agent": "claude", "prompt": "fix the tests",
             "cwd": "/tmp"}))
        assert result["ok"], result
        assert result["session"]["agent"] == "claude"
        # Background task runs on the same loop; give it a tick.
        async def drain():
            await asyncio.sleep(0.05)
        asyncio.run(drain())
        row = chat_store.get_session(result["session"]["id"])
        assert row is not None and row["agent"] == "claude"

    def test_vault_index_search_write_inbox(self, atlas_db, atlas_session,
                                            tmp_path):
        from dashboard.api.services.atlas import store as atlas_store
        from dashboard.api.services.atlas import tools, vault
        (tmp_path / "Projects.md").write_text(
            "# Projects\n\n## Atlas\n\nAtlas is a proxy for coding agents.\n")
        atlas_store.set_settings({"atlas_vault_path": str(tmp_path)})
        result = vault.search("proxy coding agents")
        assert result["configured"]
        assert result["results"]
        assert result["results"][0]["path"] == "Projects.md"
        write = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full"), "atlas_vault_write_inbox",
            {"text": "Remember to dogfood Atlas voice.",
             "heading": "Dogfood"}))
        assert write["ok"], write
        inbox = (tmp_path / "Atlas Inbox.md").read_text()
        assert "dogfood Atlas voice" in inbox
        undone = asyncio.run(tools.execute(
            _ctx(atlas_session, mode="full"), "atlas_undo_apply", {}))
        assert undone["ok"]
        assert not (tmp_path / "Atlas Inbox.md").exists()


# ---------------------------------------------------------------------------
# Voice + brain endpoint
# ---------------------------------------------------------------------------
class TestVoiceAndBrainEndpoint:
    def test_voice_fallback_when_no_key(self, atlas_db, monkeypatch):
        from tests._chat_helpers import signed_in_client
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        from dashboard.api.services.atlas import voice
        monkeypatch.setattr(voice, "_api_key", lambda: "")
        monkeypatch.setattr(voice, "_nvidia_api_key", lambda: "")
        # No local/no-key legs either: browser fallback is the answer.
        monkeypatch.setattr(voice, "_has_module", lambda name: False)
        monkeypatch.setattr(voice, "_piper_voice_path",
                            lambda settings=None: "")
        client = signed_in_client("correct horse battery", step_up=False)
        boundary = "----testboundary"
        body = (f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; '
                'filename="a.webm"\r\n'
                "Content-Type: audio/webm\r\n\r\n").encode() \
            + b"\x1a\x45\xdf\xa3fakeaudio" \
            + f"\r\n--{boundary}--\r\n".encode()
        resp = client.post(
            "/api/chat/atlas/voice/transcribe", content=body,
            headers={"Content-Type":
                     f"multipart/form-data; boundary={boundary}"})
        assert resp.status_code == 501, resp.text
        assert resp.json()["fallback"] == "browser"
        resp2 = client.post("/api/chat/atlas/voice/tts",
                            json={"text": "hello"})
        assert resp2.status_code == 501
        assert resp2.json()["fallback"] == "browser"

    def test_voice_transcribe_with_key_never_echoes_it(
            self, atlas_db, monkeypatch):
        from dashboard.api.routers.chat_pkg import atlas as atlas_router
        from dashboard.api.services.atlas import voice
        from tests._chat_helpers import signed_in_client

        async def fake_transcribe(audio, filename, content_type, **kw):
            assert audio == b"fakeaudio"
            return {"text": "hello atlas", "provider": "openai",
                    "model": "whisper-1"}

        monkeypatch.setattr(voice, "transcribe", fake_transcribe)
        monkeypatch.setattr(atlas_router.voice_mod, "transcribe",
                            fake_transcribe)
        client = signed_in_client("correct horse battery", step_up=False)
        boundary = "----testboundary"
        body = (f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; '
                'filename="a.webm"\r\n'
                "Content-Type: audio/webm\r\n\r\n").encode() \
            + b"fakeaudio" + f"\r\n--{boundary}--\r\n".encode()
        resp = client.post(
            "/api/chat/atlas/voice/transcribe", content=body,
            headers={"Content-Type":
                     f"multipart/form-data; boundary={boundary}"})
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"text": "hello atlas",
                               "provider": "openai", "model": "whisper-1"}

    def test_brain_endpoint_shape(self, atlas_db, monkeypatch):
        from dashboard.api.services.atlas import brain
        from tests._chat_helpers import signed_in_client
        choice = brain.BrainChoice(
            lane="voice", policy="auto_free",
            chain=[_cand(reason="fast and free")])
        monkeypatch.setattr(brain, "choose",
                            lambda lane, pin="": choice)
        client = signed_in_client("correct horse battery", step_up=False)
        resp = client.get("/api/chat/atlas/brain?lane=voice")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        for key in ("provider", "model", "tier", "cost_label", "reason",
                    "available", "chain"):
            assert key in data
        assert data["provider"] == "kilo"
        assert data["chain"][0]["cost_label"] == "Free · no key"
        bad = client.get("/api/chat/atlas/brain?lane=sideways")
        assert bad.status_code == 400

    def test_atlas_settings_via_meta(self, atlas_db):
        from tests._chat_helpers import signed_in_client
        client = signed_in_client("correct horse battery", step_up=False)
        resp = client.post("/api/chat/settings", json={"values": {
            "atlas_brain_policy": "auto_best",
            "atlas_paid_daily_cap_usd": "5"}})
        assert resp.status_code == 200, resp.text
        assert resp.json()["settings"]["atlas_brain_policy"] == "auto_best"
        bad = client.post("/api/chat/settings", json={"values": {
            "atlas_brain_policy": "spend_everything"}})
        assert bad.status_code == 400


class TestVaultOptIn:
    def test_vault_tools_hidden_until_configured(self, atlas_db,
                                                 atlas_session, tmp_path):
        """Vault is Dominic's personal extra: off by default, not
        offered to the model, never on the critical path. Built-in
        memory tools are always present."""
        from dashboard.api.services.atlas import store as atlas_store
        from dashboard.api.services.atlas import tools
        names = {t["function"]["name"] for t in tools.tool_schemas()}
        assert not any(n.startswith("atlas_vault") for n in names)
        assert "atlas_memory_remember" in names
        denied = asyncio.run(tools.execute(
            _ctx(atlas_session), "atlas_vault_search", {"query": "x"}))
        assert not denied["ok"]
        assert "optional" in denied["error"]
        (tmp_path / "Note.md").write_text("# Note\n\nhello vault\n")
        atlas_store.set_settings({"atlas_vault_path": str(tmp_path)})
        names2 = {t["function"]["name"] for t in tools.tool_schemas()}
        assert "atlas_vault_search" in names2


class TestPaidConsentReuse:
    def test_approved_paid_brain_does_not_reask(self, atlas_db):
        from dashboard.api.services.atlas import brain
        from dashboard.api.services.atlas import store as atlas_store
        paid = _cand("openai", "gpt-paid", tier="paid",
                     cost="paid", prompt_price=1e-6,
                     completion_price=2e-6)
        atlas_store.consent_add("openai", 0.50)
        choice = brain.choose("planner", candidates=[paid])
        assert [c.model for c in choice.chain] == ["gpt-paid"]
        assert choice.paid_boundary is None


# ---------------------------------------------------------------------------
# Dogfood 2026-12-30 regressions: "not in context" refusal, garbled
# delegation ("Jonas Clor"), stale CSRF mid-call
# ---------------------------------------------------------------------------
class TestOperatorRefusalRegressions:
    def _run_turn_capture(self, atlas_session, monkeypatch, lane, prompt):
        from dashboard.api.services.atlas import brain, loop
        transport = _scripted_transport([[_text_chunk("ok")]])
        loop.set_transport(transport)
        choice = brain.BrainChoice(
            lane=lane, policy="auto_free",
            chain=[_cand(reason="test brain")])
        monkeypatch.setattr(brain, "choose",
                            lambda lane_, pin="": choice)
        try:
            result = asyncio.run(loop.run_turn(
                session_id=atlas_session["id"], turn_id="t-test",
                prompt=prompt, cwd="/tmp", permission_mode="ask",
                lane=lane, emit=lambda ev: None))
        finally:
            loop.set_transport(None)
        assert result["status"] == "done", result
        return transport.calls[0]

    @pytest.mark.parametrize("lane", ["voice", "planner"])
    def test_tools_always_offered_both_lanes(
            self, atlas_db, atlas_session, monkeypatch, lane):
        from dashboard.api.services.chat import store as chat_store
        # Long history must truncate history, never the system prompt
        # or the tool list.
        for i in range(40):
            chat_store.add_message(
                atlas_session["id"], "user", f"old question {i} " * 200)
            chat_store.add_message(
                atlas_session["id"], "assistant", f"old answer {i} " * 200)
        payload = self._run_turn_capture(
            atlas_session, monkeypatch, lane,
            "go and ask Claude to read the codex and atlas folder")
        names = {t["function"]["name"] for t in payload["tools"]}
        assert "atlas_agents_delegate" in names
        assert "atlas_folders_list" in names
        assert "atlas_agents_status" in names
        assert payload["tool_choice"] == "auto"
        system = payload["messages"][0]
        assert system["role"] == "system"
        assert "atlas_agents_delegate" in system["content"]
        assert "not in my context" in system["content"]
        assert "Jonas Clor" in system["content"]
        assert "~/atlas" in system["content"]
        # Final user turn carries the recency reminder.
        assert "tools are available this turn" in \
            payload["messages"][-1]["content"]
        if lane == "voice":
            # Room for a delegation tool call's arguments.
            assert payload["max_tokens"] >= 512

    def test_stt_garbled_delegation_corrected(self, atlas_db):
        from dashboard.api.services.atlas import voice
        fix = voice._correct_agent_names
        assert fix("Jonas Clor to read the Codex and Atlas folder") == \
            "ask Claude to read the Codex and Atlas folder"
        assert fix("ask clor to check the build") == \
            "ask Claude to check the build"
        assert fix("tell claw to fix it") == "tell Claude to fix it"
        assert fix("ask hermez to look") == "ask Hermes to look"
        # Ordinary speech untouched.
        assert fix("Jonas is coming for tea") == \
            "Jonas is coming for tea"
        assert fix("the cloud is grey over Wigan") == \
            "the cloud is grey over Wigan"

    def test_delegate_claude_reads_codex_and_atlas_folders(
            self, atlas_db, atlas_session, monkeypatch, tmp_path):
        from dashboard.api.services.atlas import tools
        from dashboard.api.services.chat import runtime
        from dashboard.api.services.chat import store as chat_store
        (tmp_path / "codex").mkdir()
        (tmp_path / "atlas").mkdir()
        sent = {}

        async def fake_send(session_id, prompt, attachments=None, **kw):
            sent["session_id"] = session_id
            sent["prompt"] = prompt
            return {"ok": True, "status": "done"}

        monkeypatch.setattr(runtime, "send", fake_send)
        ctx = _ctx(atlas_session, mode="full")
        ctx.cwd = str(tmp_path)
        result = asyncio.run(tools.execute(
            ctx, "atlas_agents_delegate",
            {"agent": "Claude Code",
             "prompt": f"Read the {tmp_path}/codex and "
                       f"{tmp_path}/atlas folders and summarise both."}))
        assert result["ok"], result
        # Actor is Claude (alias normalised), not Codex.
        assert result["session"]["agent"] == "claude"
        # cwd omitted -> inherits operator session folder (the common
        # parent), not the most-recent folder.
        row = chat_store.get_session(result["session"]["id"])
        assert row["cwd"] == str(tmp_path)
        async def drain():
            await asyncio.sleep(0.05)
        asyncio.run(drain())
        assert f"{tmp_path}/codex" in sent["prompt"]
        assert f"{tmp_path}/atlas" in sent["prompt"]
        assert "Home folder is" in sent["prompt"]


class TestCsrfHealing:
    def test_me_reissues_token_for_null_csrf_row(self, atlas_db):
        """Pre-v3 session rows (csrf_token NULL) 403'd every mutation
        forever; /auth/me now mints + returns + cookies the token."""
        from dashboard.api import db as dash_db
        from tests._chat_helpers import signed_in_client
        client = signed_in_client("correct horse battery", step_up=False)
        with dash_db.connect() as conn:
            conn.execute("UPDATE sessions SET csrf_token = NULL")
        # The server sets CSRF cookie with domain=testserver.local in TestClient.
        # Use the same domain so the stale cookie matches the new one's scope
        # and TestClient sends only the updated value after /auth/me.
        client.cookies.delete("atlas_csrf")
        client.cookies.set("atlas_csrf", "stale-value", domain="testserver.local")
        client.headers["x-csrf-token"] = "stale-value"
        bad = client.post("/api/chat/settings",
                          json={"values": {"chat_default_agent": "atlas"}})
        assert bad.status_code == 403, bad.text
        me = client.get("/api/auth/me")
        assert me.status_code == 200, me.text
        token = me.json()["csrf_token"]
        assert token and token != "stale-value"
        assert f"atlas_csrf={token}" in me.headers.get("set-cookie", "")
        # TestClient doesn't auto-update cookies from set-cookie on responses.
        # Manually sync the cookie jar so the next request sends the healed token.
        client.cookies.delete("atlas_csrf", domain="testserver.local")
        client.cookies.set("atlas_csrf", token, domain="testserver.local")
        client.headers["x-csrf-token"] = token
        ok = client.post("/api/chat/settings",
                         json={"values": {"chat_default_agent": "atlas"}})
        assert ok.status_code == 200, ok.text

    def test_me_returns_db_token_not_stale_cookie(self, atlas_db):
        from tests._chat_helpers import signed_in_client
        client = signed_in_client("correct horse battery", step_up=False)
        real = client.headers["x-csrf-token"]
        client.cookies.delete("atlas_csrf")
        client.cookies.set("atlas_csrf", "stale-value")
        me = client.get("/api/auth/me")
        assert me.status_code == 200, me.text
        assert me.json()["csrf_token"] == real
        assert f"atlas_csrf={real}" in me.headers.get("set-cookie", "")
