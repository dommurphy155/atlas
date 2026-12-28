"""Onboarding state API: GET/POST /api/onboarding.

Pins the contract:
  * defaults are proxy 8788 / dashboard 8080, configured ports reported
    separately and honestly;
  * onboarding_complete + selected agents/providers persist in the
    dashboard DB (partial updates preserve the rest);
  * provider selection is recorded only — no active-provider switch, no
    key storage (a key field is rejected, key presence is reported);
  * agents configure only on explicit opt-in with strict re-auth,
    through harness_service.apply; OpenCode (no adapter) is skipped,
    never reported configured;
  * session + CSRF gates match the other dashboard routers.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from _chat_helpers import signed_in_client  # noqa: E402

PW = "pw-Long-Enough-1"


@pytest.fixture()
def client(_db_env):
    return signed_in_client(PW, step_up=True)


@pytest.fixture()
def anon(_db_env):
    from fastapi.testclient import TestClient

    from dashboard.api.main import app
    return TestClient(app)


def test_get_defaults_and_catalogues(client):
    r = client.get("/api/onboarding")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["onboarding_complete"] is False
    assert body["selected_agents"] == []
    assert body["selected_providers"] == []
    assert body["updated_at"] is None
    assert body["defaults"]["proxy_port"] == 8788
    assert body["defaults"]["dashboard_port"] == 8080
    assert body["ports"]["proxy"] >= 1
    assert body["ports"]["dashboard"] >= 1

    agents = {a["id"]: a for a in body["available_agents"]}
    assert set(agents) == {"claude", "codex", "hermes", "opencode"}
    # OpenCode has no harness adapter in this codebase: recorded-only.
    assert agents["opencode"]["harness_configurable"] is False
    assert agents["opencode"]["configured"] is None

    providers = {p["id"]: p for p in body["available_providers"]}
    assert {"openrouter", "nvidia", "kilo", "local", "openai"} <= set(providers)
    assert providers["openrouter"]["tier"] == "free"
    assert providers["openrouter"]["requires_key"] is True
    assert providers["openrouter"]["key_present"] in (True, False)
    assert providers["kilo"]["requires_key"] is False
    assert providers["kilo"]["key_present"] is None
    assert providers["openai"]["tier"] == "paid"


def test_post_persists_and_partial_update_preserves(client):
    r = client.post("/api/onboarding", json={
        "selected_agents": ["Claude", "codex", "claude"],
        "selected_providers": ["openrouter", "kilo"],
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    # Normalised + deduped, order preserved; not complete yet.
    assert body["selected_agents"] == ["claude", "codex"]
    assert body["selected_providers"] == ["openrouter", "kilo"]
    assert body["onboarding_complete"] is False
    assert body["updated_at"] is not None
    assert body["agent_config_started"] is False

    # Partial update: flip complete only, selections survive.
    r = client.post("/api/onboarding", json={"onboarding_complete": True})
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_complete"] is True
    assert r.json()["selected_agents"] == ["claude", "codex"]

    # Persisted, not in-memory: a fresh read (and the service) agree.
    got = client.get("/api/onboarding").json()
    assert got["onboarding_complete"] is True
    assert got["selected_providers"] == ["openrouter", "kilo"]
    from dashboard.api.services import onboarding_service
    assert onboarding_service.read_state()["selected_agents"] == ["claude", "codex"]

    # Aliases work too.
    r = client.post("/api/onboarding", json={"agents": ["hermes"],
                                             "providers": ["nvidia"]})
    assert r.status_code == 200, r.text
    assert r.json()["selected_agents"] == ["hermes"]
    assert r.json()["selected_providers"] == ["nvidia"]


def test_complete_requires_selections(client):
    r = client.post("/api/onboarding", json={"onboarding_complete": True})
    assert r.status_code == 400
    r = client.post("/api/onboarding", json={
        "onboarding_complete": True, "selected_agents": ["claude"]})
    assert r.status_code == 400  # still no provider
    assert client.get("/api/onboarding").json()["onboarding_complete"] is False


def test_unknown_agent_or_provider_rejected(client):
    r = client.post("/api/onboarding", json={"selected_agents": ["cursor"]})
    assert r.status_code == 400 and "cursor" in r.text
    r = client.post("/api/onboarding", json={"selected_providers": ["groq"]})
    assert r.status_code == 400 and "groq" in r.text
    # Nothing was recorded by the rejected writes.
    got = client.get("/api/onboarding").json()
    assert got["selected_agents"] == [] and got["selected_providers"] == []


def test_no_key_storage_and_no_fake_provider_switch(client, monkeypatch):
    from dashboard.api.services import config_service
    before = config_service.read_runtime_provider()
    # A key sent to onboarding is refused outright, never stored/ignored.
    r = client.post("/api/onboarding", json={
        "selected_providers": ["openrouter"], "api_key": "sk-test-123"})
    assert r.status_code == 400, r.text
    # Selecting a provider records the selection only: the active
    # provider file is untouched.
    r = client.post("/api/onboarding",
                    json={"selected_providers": ["anthropic"]})
    assert r.status_code == 200, r.text
    assert config_service.read_runtime_provider() == before
    providers = {p["id"]: p for p in r.json()["available_providers"]}
    assert providers["anthropic"]["selected"] is True
    assert "sk-test-123" not in r.text


def test_auth_and_csrf_gates(client, anon):
    assert anon.get("/api/onboarding").status_code in (401, 403)
    assert anon.post("/api/onboarding", json={}).status_code in (401, 403)
    # Session without the CSRF header cannot mutate.
    client.headers.pop("x-csrf-token", None)
    assert client.post("/api/onboarding", json={}).status_code == 403


def test_configure_agents_requires_reauth_and_uses_harness(
        client, monkeypatch):
    from dashboard.api.services import harness_service, onboarding_service

    calls = []

    def fake_apply(agent, install_missing=True):
        calls.append((agent, install_missing))
        return {"ok": True, "code": 0, "log": f"configured {agent}",
                "harness": agent}

    monkeypatch.setattr(harness_service, "apply", fake_apply)
    monkeypatch.setattr(harness_service, "list_harnesses",
                        lambda: ["claude", "codex", "hermes"])

    payload = {"selected_agents": ["claude", "opencode"],
               "selected_providers": ["kilo"],
               "onboarding_complete": True, "configure_agents": True}
    # No password / wrong password: strict re-auth, nothing configured,
    # nothing saved.
    assert client.post("/api/onboarding", json=payload).status_code == 403
    bad = {**payload, "password": "wrong-password"}
    assert client.post("/api/onboarding", json=bad).status_code == 403
    assert calls == []
    assert client.get("/api/onboarding").json()["onboarding_complete"] is False

    r = client.post("/api/onboarding", json={**payload, "password": PW})
    assert r.status_code == 200, r.text
    assert r.json()["agent_config_started"] is True

    deadline = time.time() + 10
    state = {}
    while time.time() < deadline:
        state = client.get("/api/onboarding").json()["agent_config"]
        if not state["running"] and state["results"]:
            break
        time.sleep(0.05)
    assert state["running"] is False
    # Claude went through the existing harness mechanism (configure-only
    # by default: install_missing=False); OpenCode was skipped honestly.
    assert calls == [("claude", False)]
    assert state["results"]["claude"]["ok"] is True
    assert state["results"]["opencode"]["skipped"] is True
    assert state["results"]["opencode"]["ok"] is False
    assert onboarding_service.read_state()["onboarding_complete"] is True


def test_configure_busy_conflict(client, monkeypatch):
    from dashboard.api.services import harness_service

    gate = threading.Event()
    monkeypatch.setattr(harness_service, "list_harnesses",
                        lambda: ["claude"])
    monkeypatch.setattr(
        harness_service, "apply",
        lambda agent, install_missing=True: (
            gate.wait(10), {"ok": True, "log": "", "harness": agent})[1])
    payload = {"selected_agents": ["claude"],
               "selected_providers": ["kilo"],
               "configure_agents": True, "password": PW}
    try:
        assert client.post("/api/onboarding", json=payload).status_code == 200
        # Second configure while the first runs: 409, no overlap.
        assert client.post("/api/onboarding", json=payload).status_code == 409
    finally:
        gate.set()


def test_web_gate_contract_selections_complete_skip(client):
    """The web gate's shapes: completed/agents/providers + sub-routes."""
    body = client.get("/api/onboarding").json()
    assert body["completed"] is False
    assert body["agents"] == [] and body["providers"] == []

    r = client.post("/api/onboarding/selections",
                    json={"agents": ["codex"], "providers": ["kilo"]})
    assert r.status_code == 200, r.text
    assert r.json()["agents"] == ["codex"]
    assert r.json()["completed"] is False

    r = client.post("/api/onboarding/complete",
                    json={"agents": ["codex"], "providers": ["kilo"],
                          "skipped": False})
    assert r.status_code == 200, r.text
    assert r.json()["completed"] is True
    assert r.json()["onboarding_complete"] is True

    # Skip completes even with an empty selection; non-skip does not.
    r = client.post("/api/onboarding/complete",
                    json={"agents": [], "providers": [], "skipped": False})
    assert r.status_code == 400
    r = client.post("/api/onboarding/complete",
                    json={"agents": [], "providers": [], "skipped": True})
    assert r.status_code == 200, r.text
    assert r.json()["completed"] is True
    assert r.json()["agents"] == []
