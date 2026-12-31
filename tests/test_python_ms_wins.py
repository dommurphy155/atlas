"""Lane F Python ms wins: parity tests for the five measured optimisations.

1. observe_sse_frame b'"usage"' guard
2. live_summary/key_health short-TTL dedup
3. catalogue memoisation (models.load_cached + model_service.catalogue)
4. lazy Rich CLI (plain-text fast path, Rich delegate otherwise)
5. version_info cache

Each test pins the pre-change observable behaviour, not the cache internals,
except where counting fetches/parses is the point of the change.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas"))
sys.path.insert(0, str(REPO))

from bin import models as models_mod  # noqa: E402
from proxy import prettylog as pl  # noqa: E402


# ---------------------------------------------------------------------------
# 1. observe_sse_frame guard
# ---------------------------------------------------------------------------
def test_sse_guard_delta_frames_counted_usage_still_extracted():
    tr = pl.RequestTrace("laneF1")
    delta = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
    for _ in range(50):
        pl.observe_sse_frame(delta, tr)
    assert tr.chunks == 50 and tr.prompt_tokens is None
    # OpenAI include_usage shape: usage:null mid-stream, real usage at end.
    pl.observe_sse_frame(b'data: {"choices":[],"usage":null}\n\n', tr)
    assert tr.prompt_tokens is None
    pl.observe_sse_frame(
        b'data: {"choices":[],"usage":{"prompt_tokens":10,'
        b'"completion_tokens":4,"total_tokens":14}}\n\n', tr)
    assert (tr.prompt_tokens, tr.completion_tokens, tr.total_tokens) == (10, 4, 14)
    assert tr.chunks == 52


def test_sse_guard_anthropic_and_content_mentioning_usage():
    tr = pl.RequestTrace("laneF2")
    pl.observe_sse_frame(
        b'event: message_start\ndata: {"type":"message_start",'
        b'"message":{"usage":{"input_tokens":77,"output_tokens":1}}}\n\n', tr)
    assert tr.prompt_tokens == 77
    # The word "usage" inside delta content: guard lets it through to the
    # parser, which finds no usage object — tokens unchanged, no raise.
    pl.observe_sse_frame(
        b'data: {"choices":[{"delta":{"content":"\\"usage\\" talk"}}]}\n\n', tr)
    assert tr.prompt_tokens == 77 and tr.chunks == 2
    # bytearray frames and garbage behave as before.
    pl.observe_sse_frame(bytearray(b'data: {"usage":{"output_tokens":9}}\n\n'), tr)
    assert tr.completion_tokens == 9
    pl.observe_sse_frame(b"not sse at all", tr)
    pl.observe_sse_frame(b"data: [DONE]\n\n", tr)
    pl.observe_sse_frame("data: not bytes", tr)  # type: ignore[arg-type]
    assert tr.prompt_tokens == 77


# ---------------------------------------------------------------------------
# 2. live_summary / key_health dedup
# ---------------------------------------------------------------------------
@pytest.fixture()
def proxy_client(monkeypatch):
    from dashboard.api.services import proxy_client as pc
    pc._reset_caches()
    calls: list[str] = []
    bodies = {
        "/health": {"status": "ok", "listen": "127.0.0.1:8788"},
        "/health/keys": {"summary": {"total": 3, "healthy": 2, "cooling": 1,
                                     "suspended": 0, "in_flight": 1},
                         "keys": [{"index": 0}, {"index": 1}]},
        "/": {"service": "Atlas Proxy", "version": "1",
              "provider": "kilo", "default_model": "m"},
    }

    class Resp:
        def __init__(self, body):
            self._body = json.loads(json.dumps(body))  # fresh parse per fetch

        def raise_for_status(self):
            pass

        def json(self):
            return self._body

    class Client:
        def get(self, url, timeout=None):
            for path in ("/health/keys", "/health", "/"):
                if url.endswith(path):
                    calls.append(path)
                    return Resp(bodies[path])
            raise AssertionError(url)

    monkeypatch.setattr(pc, "_shared_client", lambda: Client())
    yield pc, calls
    pc._reset_caches()


def test_live_summary_and_key_health_share_one_keys_fetch(proxy_client):
    pc, calls = proxy_client
    live = pc.live_summary()
    detail = pc.key_health()          # overview does exactly this pair
    live2 = pc.live_summary()
    assert calls.count("/health/keys") == 1
    assert calls.count("/health") == 1
    assert live == live2
    assert live["reachable"] is True and live["keys"]["healthy"] == 2
    assert detail["keys"] == [{"index": 0}, {"index": 1}]
    # Mutation isolation: callers cannot poison the cache.
    live["keys"]["healthy"] = 999
    detail["keys"].append({"index": 99})
    assert pc.live_summary()["keys"]["healthy"] == 2
    assert len(pc.key_health()["keys"]) == 2


def test_live_summary_cache_expires_and_failure_is_cached_briefly(proxy_client, monkeypatch):
    pc, calls = proxy_client
    monkeypatch.setattr(pc, "_CACHE_TTL_SECONDS", 0.0)
    pc.live_summary()
    pc.live_summary()
    assert calls.count("/health/keys") == 2  # TTL 0: every call refetches

    pc._reset_caches()
    monkeypatch.setattr(pc, "_CACHE_TTL_SECONDS", 60.0)

    class Down:
        def get(self, url, timeout=None):
            calls.append("down")
            import httpx
            raise httpx.ConnectError("down", request=None)

    monkeypatch.setattr(pc, "_shared_client", lambda: Down())
    assert pc.live_summary()["reachable"] is False
    assert pc.live_summary()["proxy_error"] == "unreachable"
    assert calls.count("down") == 3  # one summary fetch (3 endpoints), then cached
    pc._reset_caches()
    pc.live_summary()
    assert calls.count("down") == 6


def test_live_summary_concurrent_callers_dedup(proxy_client, monkeypatch):
    pc, calls = proxy_client
    real_get = pc._get
    gate = threading.Event()

    def slow_get(path, timeout=3.0):
        gate.wait(2)
        return real_get(path, timeout)

    monkeypatch.setattr(pc, "_get", slow_get)
    # key_health path uses _get_data -> _get, so both routes are slowed.
    results = []
    threads = [threading.Thread(target=lambda: results.append(pc.live_summary()))
               for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.1)
    gate.set()
    for t in threads:
        t.join(5)
    assert len(results) == 4
    assert calls.count("/health/keys") == 1


# ---------------------------------------------------------------------------
# 3. catalogue memoisation
# ---------------------------------------------------------------------------
def _model(mid="x/y", **kw):
    base = dict(id=mid, name=mid, provider="openrouter",
                pricing={"prompt": "0", "completion": "0"},
                context_length=128000, modalities=["text"],
                tasks=["coding", "conversational"])
    base.update(kw)
    return models_mod.Model(**base)


def test_load_cached_memo_invalidation_ttl_and_isolation(tmp_path):
    models_mod.save_cache(tmp_path, "openrouter", [_model("a/1")])
    loaded = models_mod.load_cached(tmp_path, "openrouter", ttl=3600)
    assert [m.id for m in loaded] == ["a/1"]
    loaded.append(_model("junk"))  # mutating the returned list is safe
    assert [m.id for m in models_mod.load_cached(tmp_path, "openrouter", ttl=3600)] == ["a/1"]
    # TTL and require_full still evaluated per call on a memo hit.
    assert models_mod.load_cached(tmp_path, "openrouter", ttl=-1) is None
    # Rewriting the cache file (new stamp) is picked up immediately.
    models_mod.save_cache(tmp_path, "openrouter", [_model("b/2")])
    assert [m.id for m in models_mod.load_cached(tmp_path, "openrouter", ttl=3600)] == ["b/2"]
    # External rewrite without save_cache: bump mtime explicitly.
    path = models_mod._cache_path(tmp_path, "openrouter")
    path.write_text(json.dumps([_model("c/3").__dict__]))
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert [m.id for m in models_mod.load_cached(tmp_path, "openrouter", ttl=3600)] == ["c/3"]
    # Corrupt cache still returns None, missing still returns None.
    path.write_text("{nope")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert models_mod.load_cached(tmp_path, "openrouter", ttl=3600) is None
    assert models_mod.load_cached(tmp_path, "nvidia") is None


def _fake_models_mod(tmp_path, counter):
    menu = [type("P", (), {"key": "openrouter", "tier": "free",
                           "category": "free"})()]

    async def openrouter_models(root, ttl=0, free_only=True):
        counter.append(ttl)
        if counter.count("boom"):
            raise RuntimeError("boom")
        return [_model("a/1"), _model("b/2")]

    return type("M", (), {
        "PROVIDER_MENU": menu,
        "CACHE_TTL_SECONDS": 3600,
        "PAID_PROVIDER_KEYS": set(),
        "_cache_path": staticmethod(models_mod._cache_path),
        "_cache_meta_path": staticmethod(models_mod._cache_meta_path),
        "rank": staticmethod(lambda ms: ms),
        "openrouter_models": staticmethod(openrouter_models),
    })()


def test_catalogue_memo_hit_invalidation_and_no_error_caching(tmp_path, monkeypatch):
    from dashboard.api.services import model_service as ms
    ms._reset_catalogue_memo()
    monkeypatch.setattr(ms, "ATLAS_ROOT", tmp_path)
    counter: list = []
    monkeypatch.setattr(ms, "_models_mod", lambda: _fake_models_mod(tmp_path, counter))
    # Seed cache files so the memo has a stamp to key on (as a prior
    # fetch via save_cache would have left them).
    models_mod.save_cache(tmp_path, "openrouter", [_model("a/1")])

    first = ms.catalogue("openrouter")
    second = ms.catalogue("openrouter")
    assert first["ok"] and [m["id"] for m in first["models"]] == ["a/1", "b/2"]
    assert second == {**first, "source": "cache"}
    assert len(counter) == 1  # second call served from memo, no refetch/serialise
    second["models"].append({"id": "junk"})
    assert ms.catalogue("openrouter")["count"] == 2  # list isolation
    # free_only is part of the key.
    ms.catalogue("openrouter", free_only=False)
    assert len(counter) == 2
    # refresh always recomputes.
    ms.catalogue("openrouter", refresh=True)
    assert len(counter) == 3
    # Cache-file rewrite invalidates.
    models_mod.save_cache(tmp_path, "openrouter", [_model("z/9")])
    ms.catalogue("openrouter")
    assert len(counter) == 4
    ms._reset_catalogue_memo()


def test_catalogue_errors_and_unknown_not_memoised(tmp_path, monkeypatch):
    from dashboard.api.services import model_service as ms
    ms._reset_catalogue_memo()
    monkeypatch.setattr(ms, "ATLAS_ROOT", tmp_path)
    counter: list = ["boom"]
    monkeypatch.setattr(ms, "_models_mod", lambda: _fake_models_mod(tmp_path, counter))
    models_mod.save_cache(tmp_path, "openrouter", [_model("a/1")])
    assert ms.catalogue("openrouter")["ok"] is False
    counter.clear()
    assert ms.catalogue("openrouter")["ok"] is True  # error was not pinned
    assert ms.catalogue("nope")["ok"] is False
    ms._reset_catalogue_memo()


# ---------------------------------------------------------------------------
# 4. lazy Rich CLI
# ---------------------------------------------------------------------------
def _load_cli():
    spec = importlib.util.spec_from_file_location(
        "atlas_cli_laneF", REPO / "atlas" / "bin" / "atlas",
        loader=importlib.machinery.SourceFileLoader(
            "atlas_cli_laneF", str(REPO / "atlas" / "bin" / "atlas")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_plain_text_fast_path_parity():
    cli = _load_cli()
    assert cli._plain_text("[green]OK[/green]: done", 80) == "OK: done"
    assert cli._plain_text("[bold underline]Title[/bold underline]", 80) == "Title"
    assert cli._plain_text(r"escaped \[not markup]", 80) == "escaped [not markup]"
    assert cli._plain_text("", 80) == ""
    assert cli._plain_text("  indented  ", 80) == "  indented  "
    # Anything Rich would render differently delegates (None):
    assert cli._plain_text("[foo]bar[/foo]", 80) is None      # unknown markup
    assert cli._plain_text("word " * 30, 80) is None          # would wrap
    assert cli._plain_text("a\tb", 80) is None                # tab expansion
    assert cli._plain_text("[123] x", 80) is None             # bracket literal
    assert cli._plain_text("x" * 81, 80) is None
    assert cli._plain_text("x" * 80, 80) == "x" * 80


def test_cli_version_piped_output_and_no_rich_needed():
    env = {k: v for k, v in os.environ.items()
           if k not in ("FORCE_COLOR", "CLICOLOR_FORCE", "ATLAS_FORCE_COLOR")}
    r = subprocess.run([sys.executable, str(REPO / "atlas" / "bin" / "atlas"),
                        "--version"], capture_output=True, text=True, env=env)
    assert r.returncode == 0
    lines = r.stdout.splitlines()
    assert lines[0].startswith("atlas (proxy CLI) v")
    assert lines[1].startswith("  repo: ")
    assert lines[2].startswith("  python: ")
    assert "\x1b[" not in r.stdout  # piped: no ANSI, as Rich rendered before


def test_cli_forced_colour_and_help_still_use_rich():
    env = {**os.environ, "FORCE_COLOR": "1"}
    r = subprocess.run([sys.executable, str(REPO / "atlas" / "bin" / "atlas"),
                        "--version"], capture_output=True, text=True, env=env)
    assert r.returncode == 0 and "\x1b[" in r.stdout
    r = subprocess.run([sys.executable, str(REPO / "atlas" / "bin" / "atlas"),
                        "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "ATLAS" in r.stdout and "╭" in r.stdout


# ---------------------------------------------------------------------------
# 5. version_info cache
# ---------------------------------------------------------------------------
def test_version_info_cached_and_invalidated(monkeypatch):
    from dashboard.api.services import system_service as ss
    ss._reset_version_cache()
    calls = []

    def fake_run(cmd, timeout=20.0):
        calls.append(cmd)
        if "log" in cmd:
            return 0, "abc1234 subject"
        if "rev-parse" in cmd:
            return 0, "main"
        return 0, " M file.py"

    monkeypatch.setattr(ss, "_run", fake_run)
    first = ss.version_info()
    assert first == {"dashboard": ss.VERSION, "commit": "abc1234 subject",
                     "branch": "main", "dirty": True}
    assert len(calls) == 3
    first["dirty"] = False  # copy isolation
    assert ss.version_info()["dirty"] is True
    assert len(calls) == 3  # served from cache, no new git subprocesses
    ss._reset_version_cache()
    ss.version_info()
    assert len(calls) == 6
    # apply_update invalidates so a new commit is never masked.
    monkeypatch.setattr(ss, "run_cli", lambda *a, **k: {"ok": True})
    ss.apply_update()
    ss.version_info()
    assert len(calls) == 9
    ss._reset_version_cache()
