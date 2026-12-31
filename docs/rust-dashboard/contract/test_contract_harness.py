"""Unit tests for the golden contract harness (masking, diff, inventory).

These do not boot the dashboard: they pin the harness machinery itself and
the shape of the committed routes.json / cases.json / golden.json, so a
broken masker cannot silently record secrets or volatile values.
Run: .venv/bin/python -m pytest docs/rust-dashboard/contract -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness  # noqa: E402

HERE = Path(__file__).resolve().parent


def test_masker_hides_secrets_ids_times_and_paths(tmp_path):
    masker = harness.Masker(tmp_path)
    body = masker.value("", {
        "csrf_token": "abc123",
        "public_key": "BCfSx8Z7",
        "id": "a" * 32,
        "memory": {"id": "mem_0123456789abcdef"},
        "created_at": 1798719629,
        "expires_at": 0,
        "cwd": str(tmp_path / "home/project"),
        "username": "admin",
        "title": "Golden room",
        "nested": [{"updated_at": 1798719629, "ok": True}],
    })
    assert body["csrf_token"] == "$MASKED"
    assert body["public_key"] == "$MASKED"
    assert body["id"] == "$ID"
    assert body["memory"]["id"] == "$ID"
    assert body["created_at"] == "$TIME"
    assert body["expires_at"] == 0  # 0 means "never", not a timestamp
    assert body["cwd"] == "$SEED/home/project"
    assert body["username"] == "admin"
    assert body["title"] == "Golden room"
    assert body["nested"][0]["updated_at"] == "$TIME"


def test_mask_headers_keeps_contract_drops_transport(tmp_path):
    masker = harness.Masker(tmp_path)
    headers = harness.mask_headers([
        ("content-type", "application/json"),
        ("date", "Thu, 31 Dec 2026 12:00:00 GMT"),
        ("content-length", "123"),
        ("etag", '"abc"'),
        ("x-request-id", "deadbeef"),
        ("set-cookie", "atlas_session=sekrit; expires=Thu, 31 Dec 2026 12:00:00 GMT; Path=/; HttpOnly; SameSite=lax"),
        ("cache-control", "private, max-age=0, must-revalidate"),
    ], masker)
    assert headers["content-type"] == "application/json"
    assert "date" not in headers and "content-length" not in headers
    assert headers["etag"] == "$MASKED"
    assert headers["x-request-id"] == "$MASKED"
    assert headers["set-cookie"] == [
        "atlas_session=$MASKED; expires=$TIME; Path=/; HttpOnly; SameSite=lax"]
    assert "sekrit" not in json.dumps(headers)


def test_diff_reports_paths():
    assert harness.diff({"a": [1, {"b": 2}]}, {"a": [1, {"b": 2}]}) == []
    problems = harness.diff({"a": 1, "b": {"c": 2}}, {"a": 9, "b": {}})
    assert any(p.startswith("$.a") for p in problems)
    assert any(p.startswith("$.b.c") for p in problems)


def test_cases_are_unique_and_well_formed():
    cases = harness.load_cases()
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))
    assert len(cases) >= 80
    for case in cases:
        assert case["path"].startswith("/")
        assert case.get("client", "auth") in ("anon", "auth")
        if case.get("kind") == "ws":
            assert "send" in case
        else:
            assert case["method"] in ("GET", "POST", "PATCH", "DELETE", "HEAD")


def test_inventory_covers_all_routes():
    data = json.loads((HERE / "routes.json").read_text())
    routes = data["routes"]
    assert data["route_count"] == len(routes) == 166
    keys = [(tuple(r["methods"]), r["path"]) for r in routes]
    assert len(keys) == len(set(keys)), "duplicate method+path in inventory"
    ws = [r for r in routes if r["methods"] == ["WS"]]
    assert {r["path"] for r in ws} == {
        "/api/chat/ws", "/api/room/rooms/{room_id}/ws"}
    for route in routes:
        assert route["endpoint"].startswith("dashboard.")
        assert set(route["auth"]) == {
            "require_session", "require_csrf", "rate_limit"}


def test_golden_matches_cases_and_has_no_obvious_secrets():
    golden = json.loads((HERE / "golden.json").read_text())
    case_ids = {c["id"] for c in harness.load_cases()}
    assert set(golden["cases"]) == case_ids
    assert golden["meta"]["case_count"] == len(case_ids)
    text = (HERE / "golden.json").read_text()
    # Synthetic password appears only as the login request body; no live
    # paths, no unmasked session/csrf values (masked form is $MASKED).
    # Captured request etag is mtime-derived volatile: masked, not pinned.
    assert golden["cases"]["asset_js_if_none_match_304"]["request"]["headers"] == {
        "if-none-match": "$MASKED"}
    assert "/root/atlas/data" not in text
    assert "atlas_session=" not in text.replace("atlas_session=$MASKED", "")
    for entry in golden["cases"].values():
        response = entry["response"]
        if "status" in response:
            assert 100 <= response["status"] < 600
