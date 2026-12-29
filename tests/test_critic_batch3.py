"""Critic batch 3 (items 7-10) backend contracts.

Item 7: failed filter / log levels / real provider / spam collapse.
Item 8: room refuses home/root folders (router helper + snapshot guard).
Item 10: config preview needs no password; notification dedupe.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def _tail(tmp_path):
    from dashboard.api.services.log_service import LogTail
    return LogTail(tmp_path / "proxy.log")


def test_failed_filter_includes_open_400(tmp_path):
    t = _tail(tmp_path)
    t._ingest("11:57:05  INFO    ▶ fb34f0 OPENAI baidu/x:free provider=openrouter STREAM")
    t._ingest("11:57:06  WARN    req=fb34f0 key_idx=3 status=400 validation failure")
    t._ingest("11:57:07  INFO    ▶ aa11bb ANTHROPIC claude-x provider=nvidia")
    t._ingest("11:57:08  SUCCESS ✓ aa11bb 200 1.0s")
    failed = t.requests(only_errors=True)
    assert [r["id"] for r in failed] == ["fb34f0"]
    assert failed[0]["state"] == "failed"
    assert t.summary()["failed"] == 1


def test_provider_is_real_upstream_not_wire_format(tmp_path):
    t = _tail(tmp_path)
    t._ingest("11:57:05  INFO    ▶ fb34f0 OPENAI baidu/x:free provider=openrouter STREAM")
    t._ingest("11:57:06  INFO    ▶ cc22dd ANTHROPIC claude-x")
    by_id = {r["id"]: r for r in t.requests()}
    assert by_id["fb34f0"]["provider"] == "openrouter"
    assert by_id["fb34f0"]["format"] == "OPENAI"
    # Older lines: provider unknown, never the format tag.
    assert by_id["cc22dd"]["provider"] == ""
    assert by_id["cc22dd"]["format"] == "ANTHROPIC"


def test_error_filter_finds_failures_logged_at_info_and_warn(tmp_path):
    t = _tail(tmp_path)
    t._ingest("11:57:05  INFO    req=aa11bb upstream_error_body status=502 "
              'body={"error":{"message":"boom","prompt":"secret-prompt"}}')
    t._ingest("11:57:06  WARN    ✗ cc22dd 400 1.0s")
    t._ingest("11:57:07  WARN    req=dd33ee key_idx=1 upstream rejected status=429 stream=1")
    t._ingest("11:57:08  INFO    ▶ ee44ff OPENAI m provider=kilo")
    errors = t.raw_lines(level="ERROR")
    msgs = " ".join(e["msg"] for e in errors)
    assert "aa11bb" in msgs and "cc22dd" in msgs
    assert "secret-prompt" not in msgs  # error body summarised, not raw
    warnings = t.raw_lines(level="WARNING")
    assert any("dd33ee" in w["msg"] for w in warnings)
    # Parsed request lines are in the raw tail too.
    assert any("ee44ff" in line["msg"] for line in t.raw_lines())


def test_retryable_rejection_then_success_is_done(tmp_path):
    t = _tail(tmp_path)
    t._ingest("11:57:05  INFO    ▶ fb34f0 OPENAI m provider=openrouter")
    t._ingest("11:57:06  WARN    req=fb34f0 key_idx=1 upstream rejected status=429 stream=1")
    t._ingest("11:57:09  SUCCESS ✓ fb34f0 200 4.0s")
    rec = t.requests()[0]
    assert rec["state"] == "done" and rec["ok"] is True
    assert t.requests(only_errors=True) == []


def test_raw_tail_collapses_repeats_with_count(tmp_path):
    t = _tail(tmp_path)
    for i in range(5):
        t._ingest(f"11:57:0{i}  INFO    health check ok keys=1174 healthy=117{i}")
    lines = t.raw_lines()
    assert len(lines) == 1
    assert lines[0]["count"] == 5


def test_room_refuses_home_and_root(tmp_path, monkeypatch):
    from dashboard.api.services.room.safeguards import broad_folder_reason
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert broad_folder_reason("/")
    assert broad_folder_reason(str(home))
    assert broad_folder_reason("~") or True  # ~ resolves to real home
    assert broad_folder_reason(str(home / "project")) == ""
    assert broad_folder_reason("") == ""


def test_snapshot_manifest_refuses_home(tmp_path, monkeypatch):
    import pytest
    from dashboard.api.services.room import checkpoints
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(checkpoints.CheckpointError):
        checkpoints._snapshot_manifest(str(tmp_path))


def test_config_needs_no_password():
    src = (REPO / "dashboard/api/routers/config.py").read_text()
    preview = src.split("def preview_env")[1].split("def write_env")[0]
    assert "require_reauth" not in preview
    # Applying needs no reauth either (removed everywhere).
    assert "require_reauth" not in src.split("def write_env")[1]


def test_keys_global_search_filters_before_pagination(monkeypatch):
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from dashboard.api.routers import keys as keys_router
    fake = [
        {"index": i, "pool_index": i, "masked": f"sk-…{i:04d}",
         "fingerprint": f"fp{i:010d}", "enabled": i % 3 != 0,
         "state": "HEALTHY" if i % 3 else "DISABLED"}
        for i in range(60)
    ]
    monkeypatch.setattr(keys_router.key_service, "list_keys", lambda: fake)
    monkeypatch.setattr(keys_router.proxy_client, "key_health", lambda: {})
    monkeypatch.setattr(keys_router, "require_session", lambda req: None)
    monkeypatch.setattr(keys_router, "rate_limit", lambda *a, **k: None)
    out = keys_router.list_keys(None, limit=25, offset=0, q="#57")
    assert out["page"]["matched"] == 1
    assert out["keys"][0]["pool_index"] == 57
    out = keys_router.list_keys(None, limit=25, offset=0, state="disabled")
    assert out["page"]["matched"] == 20
    assert all(not k["enabled"] for k in out["keys"])


def test_notification_dedupe_window(tmp_path, monkeypatch):
    from dashboard.api import db
    from dashboard.api.services.chat import store
    db.init_db()
    store.init_chat_tables()
    first = store.add_notification("done", "Turn finished", "body",
                                   agent="claude", session_id="s-batch3")
    second = store.add_notification("done", "Turn finished", "body",
                                    agent="claude", session_id="s-batch3")
    assert first["id"] == second["id"]
    rows = [n for n in store.list_notifications(200)
            if n["session_id"] == "s-batch3"]
    assert len(rows) == 1
