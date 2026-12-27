"""HF search client: mocked Hub API fixtures, quant extraction,
split-shard grouping, cache + rate-limit/offline behaviour."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from localmodels import hf

SEARCH_FIXTURE = [
    {"id": "Qwen/Qwen3-8B-GGUF", "author": "Qwen", "downloads": 1234567,
     "downloadsAllTime": 9876543, "likes": 4321, "trendingScore": 12.5,
     "lastModified": "2026-12-20T10:00:00.000Z",
     "createdAt": "2026-04-01T00:00:00.000Z",
     "pipeline_tag": "text-generation", "library_name": "gguf",
     "tags": ["gguf", "license:apache-2.0"], "gated": False,
     "cardData": {"license": "apache-2.0"},
     "gguf": {"total": 8190735360, "architecture": "qwen3",
              "context_length": 40960},
     "sha": "a" * 40},
    {"id": "someone/Tiny-1B-GGUF", "author": "someone", "downloads": 50,
     "likes": 1, "tags": ["gguf"], "gated": "manual",
     "gguf": {"total": 1000000000, "architecture": "llama"}},
]

TREE_FIXTURE = [
    {"type": "file", "path": "README.md", "size": 100},
    {"type": "file", "path": "model-Q4_K_M.gguf", "size": 10,
     "lfs": {"oid": "b" * 64, "size": 5000000000}},
    {"type": "file", "path": "model-Q8_0-00001-of-00002.gguf",
     "lfs": {"oid": "c" * 64, "size": 6000000000}},
    {"type": "file", "path": "model-Q8_0-00002-of-00002.gguf",
     "lfs": {"oid": "d" * 64, "size": 3000000000}},
    {"type": "file", "path": "mmproj-model-f16.gguf",
     "lfs": {"oid": "e" * 64, "size": 900000000}},
    {"type": "file", "path": "model-Q4_K_M-imatrix.gguf",
     "lfs": {"oid": "f" * 64, "size": 1000}},
    {"type": "directory", "path": "subdir"},
]


def transport_returning(payload, status=200, headers=None, calls=None):
    def transport(url, hdrs, timeout):
        if calls is not None:
            calls.append((url, hdrs))
        body = payload if isinstance(payload, bytes) \
            else json.dumps(payload).encode()
        return status, headers or {}, body
    return transport


def test_search_parsing_and_query_params():
    calls = []
    client = hf.HFClient(transport=transport_returning(SEARCH_FIXTURE,
                                                       calls=calls),
                         token=None)
    result = client.search_models("qwen3", author="Qwen",
                                  task="text-generation", sort="likes",
                                  limit=10)
    url, headers = calls[0]
    params = parse_qs(urlparse(url).query)
    assert url.startswith("https://huggingface.co/api/models?")
    assert params["search"] == ["qwen3"]
    assert params["filter"] == ["gguf"]
    assert params["author"] == ["Qwen"]
    assert params["pipeline_tag"] == ["text-generation"]
    assert params["sort"] == ["likes"] and params["direction"] == ["-1"]
    assert "Authorization" not in headers
    first = result["results"][0]
    assert first["repo_id"] == "Qwen/Qwen3-8B-GGUF"
    assert first["downloads"] == 1234567 and first["likes"] == 4321
    assert first["licence"] == "apache-2.0"
    assert first["params_total"] == 8190735360
    assert first["architecture"] == "qwen3"
    assert first["context_max"] == 40960
    assert first["gated"] is False
    assert result["results"][1]["gated"] is True  # "manual" counts gated


def test_search_params_filter_client_side():
    client = hf.HFClient(transport=transport_returning(SEARCH_FIXTURE),
                         token=None)
    result = client.search_models("", min_params_b=4, max_params_b=16)
    assert [r["repo_id"] for r in result["results"]] == ["Qwen/Qwen3-8B-GGUF"]


def test_search_rejects_unknown_sort():
    client = hf.HFClient(transport=transport_returning([]), token=None)
    with pytest.raises(ValueError):
        client.search_models("x", sort="bogus")


def test_trending_uses_trending_score_sort():
    calls = []
    client = hf.HFClient(transport=transport_returning([], calls=calls),
                         token=None)
    client.trending_gguf(limit=5)
    params = parse_qs(urlparse(calls[0][0]).query)
    assert params["sort"] == ["trendingScore"]
    assert params["filter"] == ["gguf"]


def test_repo_files_and_quant_groups_split_shards():
    calls = []
    client = hf.HFClient(transport=transport_returning(TREE_FIXTURE,
                                                       calls=calls),
                         token=None)
    grouped = client.quant_groups("Qwen/Qwen3-8B-GGUF", "a" * 40)
    assert "/api/models/Qwen/Qwen3-8B-GGUF/tree/" in calls[0][0]
    assert "recursive=true" in calls[0][0]
    by_quant = {g["quant"]: g for g in grouped["groups"]}
    assert set(by_quant) == {"Q4_K_M", "Q8_0", "F16"}  # imatrix dropped
    q8 = by_quant["Q8_0"]
    assert q8["split"] and q8["complete"] and q8["shard_count"] == 2
    assert q8["size_bytes"] == 9000000000
    assert [f["filename"] for f in q8["files"]] == [
        "model-Q8_0-00001-of-00002.gguf", "model-Q8_0-00002-of-00002.gguf"]
    assert q8["files"][0]["sha256"] == "c" * 64
    assert by_quant["Q4_K_M"]["size_bytes"] == 5000000000
    assert by_quant["F16"]["mmproj"] is True
    assert grouped["groups"][-1]["mmproj"] is True  # mmproj sorts last


def test_incomplete_split_group_flagged():
    groups = hf.group_gguf_files([
        {"filename": "big-Q4_K_M-00001-of-00003.gguf", "size_bytes": 10},
        {"filename": "big-Q4_K_M-00003-of-00003.gguf", "size_bytes": 10},
    ])
    assert len(groups) == 1
    assert groups[0]["complete"] is False
    assert groups[0]["shard_count"] == 3


def test_same_quant_different_models_stay_separate():
    groups = hf.group_gguf_files([
        {"filename": "alpha-Q4_K_M.gguf", "size_bytes": 10},
        {"filename": "beta-Q4_K_M.gguf", "size_bytes": 20},
    ])
    assert len(groups) == 2


@pytest.mark.parametrize("filename,expected", [
    ("Qwen3-8B-Q5_K_M.gguf", "Q5_K_M"),
    ("model-q4_k_m.gguf", "Q4_K_M"),
    ("model-IQ4_XS.gguf", "IQ4_XS"),
    ("model-UD-Q4_K_XL.gguf", "UD-Q4_K_XL"),
    ("model-Q8_0-00001-of-00002.gguf", "Q8_0"),
    ("model-BF16.gguf", "BF16"),
    ("model-TQ2_0.gguf", "TQ2_0"),
    ("gemma-4-E2B_q4_0-it.gguf", "Q4_0"),
    ("model.gguf", None),
    ("mmproj-model-f16.gguf", "F16"),
])
def test_extract_quant(filename, expected):
    assert hf.extract_quant(filename) == expected


def test_parse_hf_url_variants():
    assert hf.parse_hf_url("https://huggingface.co/Qwen/Qwen3-8B-GGUF") == {
        "repo_id": "Qwen/Qwen3-8B-GGUF", "revision": None, "filename": None}
    assert hf.parse_hf_url(
        "https://huggingface.co/Qwen/Qwen3-8B-GGUF/blob/main/"
        "Qwen3-8B-Q5_K_M.gguf") == {
        "repo_id": "Qwen/Qwen3-8B-GGUF", "revision": "main",
        "filename": "Qwen3-8B-Q5_K_M.gguf"}
    assert hf.parse_hf_url(
        "https://hf.co/org/model/resolve/abc123/sub/model-Q4_K_M.gguf"
    )["filename"] == "sub/model-Q4_K_M.gguf"
    assert hf.parse_hf_url("org/model")["repo_id"] == "org/model"
    assert hf.parse_hf_url("https://example.com/org/model") is None
    assert hf.parse_hf_url("https://huggingface.co/models") is None
    assert hf.parse_hf_url("not a url") is None


def test_rate_limit_without_cache_raises_readable():
    client = hf.HFClient(
        transport=transport_returning({}, status=429,
                                      headers={"Retry-After": "60"}),
        token=None)
    with pytest.raises(hf.HFError) as exc:
        client.search_models("qwen")
    assert exc.value.kind == "rate_limited"
    assert exc.value.retry_after == 60


def test_offline_without_cache_raises():
    def dead(url, headers, timeout):
        raise hf.HFError("offline", "Could not reach Hugging Face")
    client = hf.HFClient(transport=dead, token=None)
    with pytest.raises(hf.HFError) as exc:
        client.search_models("qwen")
    assert exc.value.kind == "offline"


def test_cache_hit_and_stale_on_rate_limit(tmp_path):
    now = [1000.0]
    calls = []
    client = hf.HFClient(
        transport=transport_returning(SEARCH_FIXTURE, calls=calls),
        cache_dir=tmp_path, cache_ttl=60, token=None,
        clock=lambda: now[0])
    first = client.search_models("qwen3")
    assert first["from_cache"] is False and len(calls) == 1
    second = client.search_models("qwen3")
    assert second["from_cache"] is True and len(calls) == 1  # no refetch

    # Expire the cache, then rate-limit: stale results + warning.
    now[0] += 3600
    client.transport = transport_returning({}, status=429)
    third = client.search_models("qwen3")
    assert third["from_cache"] is True and third["stale"] is True
    assert "rate limit" in third["warning"]
    assert third["results"][0]["repo_id"] == "Qwen/Qwen3-8B-GGUF"


def test_not_found_and_gated_errors():
    client = hf.HFClient(transport=transport_returning({}, status=404),
                         token=None)
    with pytest.raises(hf.HFError) as exc:
        client.model_info("nope/nope")
    assert exc.value.kind == "not_found"
    client = hf.HFClient(transport=transport_returning({}, status=403),
                         token=None)
    with pytest.raises(hf.HFError) as exc:
        client.model_info("gated/model")
    assert "gated" in str(exc.value)


def test_token_sent_when_configured():
    calls = []
    client = hf.HFClient(transport=transport_returning([], calls=calls),
                         token="hf_testtoken")
    client.search_models("x")
    assert calls[0][1]["Authorization"] == "Bearer hf_testtoken"


def test_parse_hf_url_rejects_traversal():
    assert hf.parse_hf_url("../..") is None
    assert hf.parse_hf_url("https://huggingface.co/../../api/models") is None
    assert hf.parse_hf_url(
        "https://huggingface.co/org/repo/blob/main/%2e%2e%2fsecret.gguf"
    ) is None
    assert hf.parse_hf_url("https://huggingface.co:443/org/repo") == {
        "repo_id": "org/repo", "revision": None, "filename": None}


def test_hf_redirect_strips_authorization_cross_host():
    import urllib.request
    req = urllib.request.Request(
        "https://huggingface.co/org/repo/resolve/main/x.gguf",
        headers={"Authorization": "Bearer SECRET"})
    handler = hf._SafeRedirect()
    same = handler.redirect_request(
        req, None, 302, "Found", {}, "https://huggingface.co/other")
    assert same.get_header("Authorization") == "Bearer SECRET"
    cross = handler.redirect_request(
        req, None, 302, "Found", {}, "https://cdn.example/x.gguf")
    assert cross.get_header("Authorization") is None
    with pytest.raises(hf.HFError):
        handler.redirect_request(req, None, 302, "Found", {},
                                 "http://127.0.0.1/x")
