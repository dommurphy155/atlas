"""Session search, per-session usage, diff payload, terminal cwd."""
from __future__ import annotations

import json

import pytest

from _chat_helpers import signed_in_client
from dashboard.api.services.chat import providers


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
    return signed_in_client("pw-Search-Test123!", step_up=True)


def _seed(store, owner=""):
    a = store.create_session("claude", "Alpha refactor", "", "/tmp",
                             owner=owner)
    store.add_message(a["id"], "user", "please fix the ZebraQuirk parser")
    store.add_message(a["id"], "assistant", "done, zebraquirk handled")
    b = store.create_session("codex", "Beta notes", "", "/tmp", owner=owner)
    store.add_message(b["id"], "user", "unrelated content 100% literal")
    return a, b


def test_search_title_and_content(store_env):
    owner = "owner-search"
    a, b = _seed(store_env, owner)
    hits = store_env.search_sessions(owner, "zebraquirk")
    assert [h["id"] for h in hits] == [a["id"]]
    assert hits[0]["match"] == "content"
    assert "ZebraQuirk" in hits[0]["snippet"]
    hits = store_env.search_sessions(owner, "beta")
    assert [h["id"] for h in hits] == [b["id"]]
    assert hits[0]["match"] == "title"
    # LIKE wildcards are literal, short queries return nothing.
    assert [h["id"] for h in store_env.search_sessions(owner, "100%")] == [b["id"]]
    assert store_env.search_sessions(owner, "z") == []
    assert store_env.search_sessions(owner, "zebraquirk", agent="codex") == []
    # Foreign owner sees nothing.
    assert store_env.search_sessions("someone-else", "zebraquirk") == []


def test_usage_aggregation(store_env):
    owner = "owner-usage"
    a, _b = _seed(store_env, owner)
    assert store_env.session_usage(a["id"])["has_usage"] is False
    store_env.add_event(a["id"], "done", status="done", meta=json.dumps({
        "usage": {"input_tokens": 1000, "output_tokens": 200,
                  "cache_read_tokens": 800, "cache_creation_tokens": 50},
        "cost_usd": 0.0123}))
    store_env.add_event(a["id"], "done", status="done", meta=json.dumps({
        "usage": {"input_tokens": 500, "output_tokens": 100}}))
    store_env.add_event(a["id"], "done", status="done", meta="not json")
    u = store_env.session_usage(a["id"])
    assert u["has_usage"] is True and u["turns"] == 2
    assert u["input_tokens"] == 1500 and u["output_tokens"] == 300
    assert u["cache_read_tokens"] == 800
    assert u["cost_usd"] == pytest.approx(0.0123)


def test_search_and_usage_endpoints(authed, store_env):
    owner = store_env.owner_key()
    a, _b = _seed(store_env, owner)
    r = authed.get("/api/chat/search", params={"q": "zebraquirk"})
    assert r.status_code == 200, r.text
    assert [x["id"] for x in r.json()["results"]] == [a["id"]]
    r = authed.get(f"/api/chat/sessions/{a['id']}/usage")
    assert r.status_code == 200 and r.json()["usage"]["has_usage"] is False
    assert authed.get("/api/chat/sessions/nope/usage").status_code == 404
    assert authed.get("/api/chat/search",
                      params={"q": "zz", "agent": "nope"}).status_code == 400


def test_diff_payload_and_usage_meta():
    payload = json.loads(providers._input_summary("Edit", {
        "file_path": "/tmp/x.py", "old_string": "a = 1", "new_string": "a = 2"}))
    assert payload == {"diff": 1, "path": "/tmp/x.py",
                       "edits": [{"old": "a = 1", "new": "a = 2"}]}
    payload = json.loads(providers._input_summary("Write", {
        "file_path": "/tmp/y.txt", "content": "hello\n"}))
    assert payload["edits"] == [{"old": "", "new": "hello\n"}]
    # Non-edit tools keep the one-line summary.
    assert providers._input_summary("Read", {"file_path": "/tmp/x.py"}) == "/tmp/x.py"
    assert providers._input_summary("Bash", {"command": "ls"}) == "ls"

    claude = providers.ClaudeAdapter().parse(json.dumps({
        "type": "result", "is_error": False, "result": "ok",
        "total_cost_usd": 0.05,
        "usage": {"input_tokens": 10, "output_tokens": 5,
                  "cache_read_input_tokens": 90,
                  "cache_creation_input_tokens": 20}}))
    meta = json.loads(claude[0].meta)
    assert meta["usage"]["input_tokens"] == 120  # cache included in total
    assert meta["cost_usd"] == 0.05

    codex = providers.CodexAdapter().parse(json.dumps({
        "type": "turn.completed",
        "usage": {"input_tokens": 100, "cached_input_tokens": 80,
                  "output_tokens": 7}}))
    meta = json.loads(codex[0].meta)
    assert meta["usage"]["input_tokens"] == 100  # cached already a subset
    assert "cost_usd" not in meta


def test_terminal_cwd_validated_and_echoed(authed, tmp_path):
    work = tmp_path / "proj"
    work.mkdir()
    r = authed.post("/api/chat/terminals", json={
        "cwd": str(work), "shell": "/bin/sh",
        "password": "pw-Search-Test123!"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cwd"] == str(work.resolve())
    listed = authed.get("/api/chat/terminals").json()["terminals"]
    assert any(t["id"] == body["id"] and t["cwd"] == str(work.resolve())
               for t in listed)
    authed.request("DELETE", f"/api/chat/terminals/{body['id']}", json={})
    r = authed.post("/api/chat/terminals", json={
        "cwd": str(tmp_path / "gone"), "shell": "/bin/sh",
        "password": "pw-Search-Test123!"})
    assert r.status_code == 400


def test_codex_file_change_diff_and_token_usage():
    adapter = providers.CodexAdapter()
    ev = adapter.parse(json.dumps({
        "method": "item/completed",
        "params": {"threadId": "th", "item": {
            "type": "fileChange", "id": "fc1", "status": "completed",
            "changes": [{"path": "src/a.ts", "kind": "update",
                         "diff": "@@ -1 +1 @@\n-old\n+new\n"}]}}}))[0]
    assert ev.kind == "tool_result" and ev.name == "file_change"
    payload = json.loads(ev.meta)
    assert payload["changes"][0]["path"] == "src/a.ts"
    assert "+new" in payload["changes"][0]["diff"]

    ev = adapter.parse(json.dumps({
        "method": "thread/tokenUsage/updated",
        "params": {"threadId": "th", "tokenUsage": {
            "total": {"inputTokens": 1000, "cachedInputTokens": 800,
                      "outputTokens": 50},
            "last": {"inputTokens": 300, "cachedInputTokens": 200,
                     "outputTokens": 20}}}}))[0]
    assert ev.kind == "usage"
    assert json.loads(ev.meta)["total"]["inputTokens"] == 1000
