"""Hot provider/model switch — no proxy restart.

runtime_provider.json is re-read by the proxy reload loop;
reload_runtime_provider() flips config globals, KeyPool.swap_provider
replaces keys/keyless state synchronously, and the dashboard switch
polls the proxy root endpoint instead of restarting (restart is the
fallback for a down/old proxy).
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def _fresh_config(tmp_path, monkeypatch):
    for var in ("ATLAS_PROVIDER", "ATLAS_OPENROUTER_MODEL", "OPENROUTER_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path))
    import proxy.config as cfg
    importlib.reload(cfg)
    return cfg


def _write_runtime(tmp_path, provider, model):
    p = tmp_path / "proxy_data" / "runtime_provider.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"provider": provider, "model": model}),
                 encoding="utf-8")


@pytest.fixture(autouse=True)
def _restore_config():
    yield
    try:
        importlib.reload(importlib.import_module("proxy.config"))
    except Exception:
        pass


def test_reload_applies_provider_and_model_live(tmp_path, monkeypatch):
    _write_runtime(tmp_path, "kilo", "kilo-auto/free")
    cfg = _fresh_config(tmp_path, monkeypatch)
    assert cfg.get_provider() == "kilo"

    _write_runtime(tmp_path, "nvidia", "nvidia/some-model")
    out = cfg.reload_runtime_provider()
    assert out == {"changed": True, "provider": "nvidia",
                   "model": "nvidia/some-model"}
    assert cfg.get_provider() == "nvidia"
    assert cfg.get_default_model() == "nvidia/some-model"
    assert cfg.get_provider_config().name == "nvidia"
    assert cfg.provider_requires_key() is True

    # No-op tick: unchanged file reports no change.
    assert cfg.reload_runtime_provider()["changed"] is False

    # Model-only switch within the same provider.
    _write_runtime(tmp_path, "nvidia", "nvidia/other-model")
    out = cfg.reload_runtime_provider()
    assert out["changed"] is True and out["model"] == "nvidia/other-model"

    # Back to keyless.
    _write_runtime(tmp_path, "kilo", "kilo-auto/free")
    out = cfg.reload_runtime_provider()
    assert out["changed"] is True and cfg.provider_requires_key() is False


def test_reload_unknown_provider_falls_back_not_crashes(tmp_path, monkeypatch):
    _write_runtime(tmp_path, "kilo", "kilo-auto/free")
    cfg = _fresh_config(tmp_path, monkeypatch)
    _write_runtime(tmp_path, "nope", "x")
    out = cfg.reload_runtime_provider()
    assert out["provider"] == "openrouter"  # env/default fallback


def test_keypool_swap_provider_keyed_keyless_and_index_safety():
    from proxy.keypool import KeyPool
    pool = KeyPool(["sk-old-1", "sk-old-2"])
    _key, old_index, _healthy = pool.next_key()

    pool.swap_provider([], keyless=True)
    assert pool.keyless_mode is True and pool.total == 0
    key, index, healthy = pool.next_key()
    assert key is None and healthy is True

    pool.swap_provider(["nvapi-new-1"], keyless=False)
    assert pool.keyless_mode is False and pool.total == 1
    key, index, healthy = pool.next_key()
    assert key == "nvapi-new-1" and healthy is True
    # New keys never reuse a pre-swap index, so a late release/mark for
    # an old in-flight request cannot land on the new key.
    assert index != old_index
    assert old_index not in pool._by_id


def test_dashboard_switch_hot_path_skips_restart(tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs
    from dashboard.api.services import model_service as ms
    from dashboard.api.services import proxy_client as pc
    import dashboard.api.services.runtime_service as rs
    monkeypatch.setattr(cs, "_RUNTIME_PROVIDER",
                        tmp_path / "runtime_provider.json")
    monkeypatch.setattr(pc, "root_info", lambda: {
        "provider": "nvidia", "default_model": "some/model"})
    calls = []
    monkeypatch.setattr(rs, "action",
                        lambda a: calls.append(a) or {"ok": True})
    out = ms.switch("nvidia", "some/model")
    assert out["ok"] is True and out["hot_switched"] is True
    assert calls == []  # no restart


def test_dashboard_switch_falls_back_to_restart_when_proxy_down(
        tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs
    from dashboard.api.services import model_service as ms
    from dashboard.api.services import proxy_client as pc
    import dashboard.api.services.runtime_service as rs
    monkeypatch.setattr(cs, "_RUNTIME_PROVIDER",
                        tmp_path / "runtime_provider.json")
    monkeypatch.setattr(pc, "root_info", lambda: None)
    calls = []
    monkeypatch.setattr(rs, "action", lambda a: calls.append(a)
                        or {"ok": True, "message": "ok"})
    out = ms.switch("nvidia", "some/model")
    assert out["ok"] is True and out["hot_switched"] is False
    assert calls == ["restart"]
