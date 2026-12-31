"""Dashboard cache lane: ETag/SWR JSON + precompressed statics.

Pins the contract the web SWR client (lib/api.ts) relies on: cacheable
GETs carry a strong ETag + private Cache-Control, If-None-Match gets a
bodyless 304, auth reads must-revalidate (never a stale authenticated
answer) while still healing the CSRF cookie on the 304, and static
files negotiate build-time .br/.gz variants with per-variant ETags.
"""
from __future__ import annotations

import gzip
import sys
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


def _revalidate(client, path, etag):
    return client.get(path, headers={"If-None-Match": etag})


def test_auth_status_and_me_etag_must_revalidate(client):
    for path in ("/api/auth/status", "/api/auth/me"):
        r = client.get(path)
        assert r.status_code == 200, path
        etag = r.headers["etag"]
        assert "private" in r.headers["cache-control"]
        assert "must-revalidate" in r.headers["cache-control"]
        r2 = _revalidate(client, path, etag)
        assert r2.status_code == 304, path
        assert r2.content == b""
        assert r2.headers["etag"] == etag
    # The CSRF heal cookie rides the 304 too.
    me = client.get("/api/auth/me")
    r2 = _revalidate(client, "/api/auth/me", me.headers["etag"])
    assert "atlas_csrf=" in r2.headers.get("set-cookie", "")


def test_overview_logs_live_swr_headers_and_304(client, monkeypatch):
    import dashboard.api.services.proxy_client as pc
    monkeypatch.setattr(pc, "live_summary",
                        lambda: {"reachable": False, "keys": {}})
    monkeypatch.setattr(pc, "key_health", lambda: {"keys": []})
    for path in ("/api/overview", "/api/logs?limit=5", "/api/live"):
        r = client.get(path)
        assert r.status_code == 200, path
        cc = r.headers["cache-control"]
        assert cc.startswith("private, max-age="), (path, cc)
        assert "stale-while-revalidate=" in cc, (path, cc)
        r2 = _revalidate(client, path, r.headers["etag"])
        assert r2.status_code == 304 and r2.content == b"", path


def test_models_providers_and_catalogue_etag(client, monkeypatch):
    from dashboard.api.services import model_service
    monkeypatch.setattr(
        model_service, "catalogue",
        lambda provider, refresh=False, free_only=True: {
            "provider": provider, "models": [{"id": "m1"}]})
    r = client.get("/api/models/providers")
    assert r.status_code == 200
    assert _revalidate(client, "/api/models/providers",
                       r.headers["etag"]).status_code == 304
    cat = client.get("/api/models/catalogue?provider=openrouter")
    assert cat.status_code == 200 and cat.json()["models"]
    assert "max-age=60" in cat.headers["cache-control"]
    assert _revalidate(
        client, "/api/models/catalogue?provider=openrouter",
        cat.headers["etag"]).status_code == 304
    # Explicit refresh is never cache-answered: no ETag contract.
    fresh = client.get(
        "/api/models/catalogue?provider=openrouter&refresh=true")
    assert fresh.status_code == 200
    assert "etag" not in fresh.headers


def test_chat_sessions_list_etag(client):
    from dashboard.api.services.chat import store
    store.init_chat_tables()
    r = client.get("/api/chat/sessions?agent=claude&limit=5&offset=0")
    assert r.status_code == 200
    assert "stale-while-revalidate=" in r.headers["cache-control"]
    r2 = _revalidate(client, "/api/chat/sessions?agent=claude&limit=5&offset=0",
                     r.headers["etag"])
    assert r2.status_code == 304 and r2.content == b""


def test_cached_json_weak_and_star_validators():
    from fastapi import Request

    from dashboard.api.http_cache import cached_json

    def req(headers):
        scope = {"type": "http", "method": "GET", "path": "/x",
                 "headers": [(k.lower().encode(), v.encode())
                             for k, v in headers.items()]}
        return Request(scope)

    r = cached_json(req({}), {"b": 1, "a": [1, 2]}, max_age=5, swr=9)
    etag = r.headers["etag"]
    assert r.headers["cache-control"] == (
        "private, max-age=5, stale-while-revalidate=9")
    # Key order does not change the tag (canonical JSON).
    r_same = cached_json(req({}), {"a": [1, 2], "b": 1}, max_age=5, swr=9)
    assert r_same.headers["etag"] == etag
    assert cached_json(req({"if-none-match": f"W/{etag}"}),
                       {"a": [1, 2], "b": 1},
                       max_age=5).status_code == 304
    assert cached_json(req({"if-none-match": "*"}),
                       {"a": 1}, max_age=5).status_code == 304
    assert cached_json(req({"if-none-match": "\"nope\""}),
                       {"a": 1}, max_age=5).status_code == 200


def test_accepted_encodings_q_values():
    from dashboard.api.main import _accepted_encodings
    assert _accepted_encodings("gzip, deflate, br") == {
        "gzip": 1.0, "deflate": 1.0, "br": 1.0}
    assert _accepted_encodings("br;q=0, gzip;q=0.5") == {
        "br": 0.0, "gzip": 0.5}
    assert _accepted_encodings("br;q=junk") == {"br": 0.0}
    assert _accepted_encodings("") == {}


def test_static_file_precompressed_negotiation(tmp_path):
    from fastapi import Request

    from dashboard.api.main import _static_file

    target = tmp_path / "index-abc.js"
    body = b"console.log(1);" * 200
    target.write_bytes(body)
    (tmp_path / "index-abc.js.gz").write_bytes(gzip.compress(body, 9))
    (tmp_path / "index-abc.js.br").write_bytes(b"BR" + body[:50])

    def req(headers):
        scope = {"type": "http", "method": "GET", "path": "/assets/x",
                 "headers": [(k.lower().encode(), v.encode())
                             for k, v in headers.items()]}
        return Request(scope)

    headers = {"Cache-Control": "public, max-age=31536000, immutable"}
    br = _static_file(req({"accept-encoding": "gzip, br"}), target, headers)
    assert br.headers["content-encoding"] == "br"
    assert br.media_type == "text/javascript"
    assert br.headers["vary"] == "Accept-Encoding"

    gz = _static_file(req({"accept-encoding": "gzip"}), target, headers)
    assert gz.headers["content-encoding"] == "gzip"
    # Per-variant ETags: br and gzip must not share a validator.
    assert br.headers["etag"] != gz.headers["etag"]

    identity = _static_file(req({}), target, headers)
    assert "content-encoding" not in identity.headers
    refused = _static_file(
        req({"accept-encoding": "br;q=0, gzip;q=0"}), target, headers)
    assert "content-encoding" not in refused.headers
    # Range requests are answered from the identity representation.
    ranged = _static_file(
        req({"accept-encoding": "br", "range": "bytes=0-9"}),
        target, headers)
    assert "content-encoding" not in ranged.headers

    # If-None-Match on the selected variant is a bodyless 304.
    hit = _static_file(
        req({"accept-encoding": "br",
             "if-none-match": br.headers["etag"]}), target, headers)
    assert hit.status_code == 304
    assert hit.headers["content-encoding"] == "br"
    # The identity tag does not validate the br variant.
    miss = _static_file(
        req({"accept-encoding": "br",
             "if-none-match": identity.headers["etag"]}), target, headers)
    assert miss.status_code == 200
