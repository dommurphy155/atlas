"""Descriptor contract + URL/path/existing-server validation."""
from __future__ import annotations

import struct
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from localmodels import catalogue, descriptor, sources


def make_gguf(path: Path, arch="qwen3", context=40960, name="Test 8B"):
    def kv_string(key, value):
        kb, vb = key.encode(), value.encode()
        return (struct.pack("<Q", len(kb)) + kb + struct.pack("<I", 8)
                + struct.pack("<Q", len(vb)) + vb)

    def kv_u32(key, value):
        kb = key.encode()
        return (struct.pack("<Q", len(kb)) + kb + struct.pack("<I", 4)
                + struct.pack("<I", value))

    kvs = [kv_string("general.architecture", arch),
           kv_string("general.name", name),
           kv_u32(f"{arch}.context_length", context),
           kv_u32("general.file_type", 15)]
    blob = (b"GGUF" + struct.pack("<IQQ", 3, 100, len(kvs))
            + b"".join(kvs) + b"\x00" * 64)
    path.write_bytes(blob)
    return path


# --------------------------------------------------------------------------
# descriptor
# --------------------------------------------------------------------------

def test_from_catalogue_descriptor_validates():
    entry = catalogue.get_entry("qwen3-8b")
    d = descriptor.from_catalogue(entry, "Q5_K_M")
    assert descriptor.validate_descriptor(d) == []
    assert d["source"] == "catalogue" and d["catalogue_id"] == "qwen3-8b"
    assert d["quant"] == "Q5_K_M"
    assert d["repo_id"] and d["revision"]
    assert d["filename"].lower().endswith(".gguf")
    assert d["size_bytes"] == sum(f["size_bytes"] for f in d["files"])
    assert d["files"][0]["sha256"]
    assert d["files"][0]["download_url"].startswith(
        "https://huggingface.co/")
    assert "/resolve/" in d["files"][0]["download_url"]
    assert d["context_max"] == entry["context"]["native"]


def test_from_hf_descriptor_split_shards():
    repo = {"repo_id": "org/Big-GGUF", "author": "org", "downloads": 10,
            "likes": 2, "licence": "mit", "gated": False,
            "params_total": 30000000000, "architecture": "qwen3",
            "context_max": 131072, "sha": "a" * 40}
    group = {"quant": "Q4_K_M", "split": True, "shard_count": 2,
             "complete": True, "revision": "a" * 40,
             "files": [{"filename": "big-Q4_K_M-00001-of-00002.gguf",
                        "size_bytes": 100, "sha256": "b" * 64},
                       {"filename": "big-Q4_K_M-00002-of-00002.gguf",
                        "size_bytes": 50, "sha256": "c" * 64}]}
    d = descriptor.from_hf(repo, group)
    assert descriptor.validate_descriptor(d) == []
    assert d["size_bytes"] == 150
    assert d["filename"].endswith("00001-of-00002.gguf")
    assert len(d["filenames"]) == 2
    assert d["licence"]["name"] == "mit"
    assert d["suggested_preset"] == "big-gguf-q4-k-m"


def test_validate_descriptor_catches_incomplete():
    assert descriptor.validate_descriptor({"source": "nope"})
    bad = descriptor.make_descriptor("hf", display_name="x")
    errors = descriptor.validate_descriptor(bad)
    assert any("no files" in e for e in errors)
    assert any("repo_id" in e for e in errors)
    bad_url = descriptor.make_descriptor(
        "url", display_name="x", download_url="http://evil.example/m.gguf",
        files=[{"filename": "m.gguf", "download_url": "http://x/m.gguf"}])
    assert any("https" in e
               for e in descriptor.validate_descriptor(bad_url))


# --------------------------------------------------------------------------
# local path
# --------------------------------------------------------------------------

def test_validate_local_path_ok_with_header_metadata(tmp_path):
    path = make_gguf(tmp_path / "test-8b-Q5_K_M.gguf")
    result = sources.validate_local_path(str(path))
    assert result["ok"], result["errors"]
    assert result["quant"] == "Q5_K_M"
    assert result["gguf"]["architecture"] == "qwen3"
    assert result["gguf"]["context_length"] == 40960
    d = descriptor.from_path(result["path"], result)
    assert descriptor.validate_descriptor(d) == []
    assert d["context_max"] == 40960 and d["local_path"] == str(path)


def test_validate_local_path_rejects_bad_inputs(tmp_path):
    assert not sources.validate_local_path(str(tmp_path / "missing.gguf"))["ok"]
    not_gguf = tmp_path / "model.bin"
    not_gguf.write_bytes(b"GGUF" + b"\x00" * 32)
    assert not sources.validate_local_path(str(not_gguf))["ok"]
    fake = tmp_path / "fake.gguf"
    fake.write_bytes(b"NOPE" + b"\x00" * 64)
    result = sources.validate_local_path(str(fake))
    assert not result["ok"] and "magic" in result["errors"][0]
    empty = tmp_path / "empty.gguf"
    empty.write_bytes(b"")
    assert not sources.validate_local_path(str(empty))["ok"]


def test_validate_local_path_split_shards(tmp_path):
    make_gguf(tmp_path / "big-Q4_K_M-00001-of-00002.gguf")
    result = sources.validate_local_path(
        str(tmp_path / "big-Q4_K_M-00001-of-00002.gguf"))
    assert not result["ok"] and "missing shard" in result["errors"][0]
    make_gguf(tmp_path / "big-Q4_K_M-00002-of-00002.gguf")
    result = sources.validate_local_path(
        str(tmp_path / "big-Q4_K_M-00002-of-00002.gguf"))
    assert result["ok"], result["errors"]
    assert len(result["files"]) == 2
    assert result["filename"].endswith("00001-of-00002.gguf")
    assert any("shard 1" in w for w in result["warnings"])


def test_parse_gguf_header_garbage():
    assert sources.parse_gguf_header(b"")["magic_ok"] is False
    assert sources.parse_gguf_header(b"GGUF")["magic_ok"] is False
    assert sources.parse_gguf_header(b"XXXX" + b"\x00" * 40)["magic_ok"] \
        is False


# --------------------------------------------------------------------------
# GGUF URL
# --------------------------------------------------------------------------

def url_transport(head_status=200, size=5000000000, magic=b"GGUF"):
    def transport(method, url, headers, timeout):
        if method == "HEAD":
            return head_status, {"Content-Length": str(size),
                                 "Content-Type": "application/octet-stream"}, b""
        return 206, {}, magic
    return transport


def test_validate_gguf_url_ok():
    result = sources.validate_gguf_url(
        "https://example.com/models/test-Q4_K_M.gguf",
        transport=url_transport())
    assert result["ok"], result["errors"]
    assert result["size_bytes"] == 5000000000
    assert result["quant"] == "Q4_K_M"
    assert result["magic_checked"] is True
    d = descriptor.from_url("https://example.com/models/test-Q4_K_M.gguf",
                            result)
    assert descriptor.validate_descriptor(d) == []


def test_validate_gguf_url_rejects():
    http = sources.validate_gguf_url(
        "http://example.com/m.gguf", transport=url_transport())
    assert not http["ok"] and "https" in http["errors"][0]
    not_gguf = sources.validate_gguf_url(
        "https://example.com/model.bin", transport=url_transport())
    assert not not_gguf["ok"]
    missing = sources.validate_gguf_url(
        "https://example.com/m.gguf",
        transport=url_transport(head_status=404))
    assert not missing["ok"] and "404" in missing["errors"][0]
    wrong_magic = sources.validate_gguf_url(
        "https://example.com/m.gguf",
        transport=url_transport(magic=b"<htm"))
    assert not wrong_magic["ok"] and "magic" in wrong_magic["errors"][0]
    # loopback http is fine
    local = sources.validate_gguf_url(
        "http://127.0.0.1:8000/m.gguf", transport=url_transport())
    assert local["ok"]


# --------------------------------------------------------------------------
# existing server
# --------------------------------------------------------------------------

def server_transport(models, kind_hint=None):
    def transport(method, url, headers, body, timeout):
        if url.endswith("/v1/models"):
            return 200, {"data": [{"id": m} for m in models]}, b""
        if url.endswith("/props"):
            return 200, {"default_generation_settings": {},
                         "build_info": "b1234"}, b""
        return 404, {}, b""
    return transport


def test_probe_existing_filters_phantom_default():
    result = sources.probe_existing_server(
        "http://127.0.0.1:8080",
        transport=server_transport(["default", "qwen3-8b"]))
    assert result["ok"], result["errors"]
    assert result["base_url"] == "http://127.0.0.1:8080/v1"
    assert result["models"] == ["qwen3-8b"]  # phantom filtered
    assert result["kind"] == "llama_server"
    d = descriptor.from_existing(result["base_url"], "qwen3-8b",
                                 result["kind"])
    assert descriptor.validate_descriptor(d) == []


def test_probe_existing_unreachable_and_bad_url():
    def dead(method, url, headers, body, timeout):
        raise ConnectionError("refused")
    result = sources.probe_existing_server("http://127.0.0.1:9999",
                                           transport=dead)
    assert not result["ok"] and "reach" in result["errors"][0]
    assert not sources.probe_existing_server("")["ok"]


def test_normalize_server_url():
    assert sources.normalize_server_url("127.0.0.1:11434") == \
        "http://127.0.0.1:11434/v1"
    assert sources.normalize_server_url("http://host:1234/v1") == \
        "http://host:1234/v1"
    assert sources.normalize_server_url("http://host:1234/v1/models") == \
        "http://host:1234/v1"
    assert sources.normalize_server_url("ftp://host") is None
    assert sources.normalize_server_url("") is None


def test_url_descriptor_loopback_spoof_rejected():
    for url in ("http://127.0.0.1.evil.com/x.gguf",
                "http://localhost.evil.com/x.gguf",
                "http://127.0.0.1@evil.com/x.gguf",
                "https://user:pass@example.com/x.gguf"):
        d = descriptor.make_descriptor(
            "url", display_name="x", download_url=url,
            files=[{"filename": "x.gguf", "download_url": url}])
        assert descriptor.validate_descriptor(d), url
    d = descriptor.make_descriptor(
        "url", display_name="x", download_url="http://[::1]:8080/x.gguf",
        files=[{"filename": "x.gguf",
                "download_url": "http://[::1]:8080/x.gguf"}])
    assert descriptor.validate_descriptor(d) == []


def test_validate_gguf_url_rejects_credentials_and_traversal_name():
    def transport(method, url, headers, timeout):
        return 200, {"content-length": "8"}, b"GGUFxxxx"
    for url in ("https://user:pass@example.com/x.gguf",
                "https://example.com/%2e%2e%2fetc%2fpasswd.gguf",
                "https://example.com/a%2fb.gguf"):
        result = sources.validate_gguf_url(url, transport=transport)
        assert not result["ok"], url
