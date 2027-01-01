"""CLI + model catalogue coverage: atlas/bin/models.py and the atlas CLI.

models.py is the shared catalogue layer for `atlas switch` and the
dashboard model picker; the CLI entry is loaded by path (extensionless).
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas"))
sys.path.insert(0, str(REPO))

from bin import models as m  # noqa: E402


def _model(**kw):
    base = dict(id="x/y", name="Y", provider="openrouter", pricing={"prompt": "0", "completion": "0"},
                context_length=128000, modalities=["text"], tasks=["coding", "conversational"])
    base.update(kw)
    return m.Model(**base)


def test_model_properties():
    free = _model()
    assert free.is_free is True and free.prompt_price == 0.0
    paid = _model(pricing={"prompt": "0.001", "completion": "bad"})
    assert paid.is_free is False and paid.prompt_price == 0.001 and paid.completion_price == 0.0
    assert free.is_text_only is True and free.is_llm is True
    assert _model(modalities=["text", "image"]).is_text_only is False
    assert _model(modalities=["embeddings"]).is_llm is False
    assert m._to_float(None) == 0.0 and m._to_float("z") == 0.0 and m._to_float("2.5") == 2.5


def test_rank_and_filters():
    a = _model(id="big", context_length=1_000_000, score_hint=0.9)
    b = _model(id="small", context_length=1000, score_hint=0.1, pricing={"prompt": "1", "completion": "1"})
    emb = _model(id="emb", modalities=["embeddings"])
    nomod = _model(id="none", modalities=[])
    ranked = m.rank([b, a])
    assert ranked[0].id == "big"
    rel = m.filter_relevant([a, emb, nomod])
    assert [x.id for x in rel] == ["big"]
    assert [x.id for x in m.filter_free_only([a, b])] == ["big"]


def test_chat_usability_filter_excludes_tool_only_and_non_chat():
    """Shared catalogue gate: tool-only decoders, audio-out music models,
    and classifier/guard heads never reach a picker; genuine chat models
    (incl. audio/vision-input ones) do."""
    tool_only = _model(
        id="scaledown/toolcall:free", name="ScaleDown: Toolcall (free)",
        tasks=["coding"],
        raw={"description": "Constrained Decoding Model. It never generates text "
                            "or content: it only returns tool choices.",
             "supported_parameters": ["tool_choice", "tools"]},
    )
    music = _model(
        id="google/lyria-3-pro-preview", name="Lyria 3 Pro",
        modalities=["text", "image"], output_modalities=["text", "audio"],
        tasks=["conversational"],
        raw={"description": "Music generation model for songs."},
    )
    guard = _model(id="nvidia/llama-3.1-nemoguard-8b-topic-control",
                   tasks=[], raw={})
    reasoning_only = _model(
        id="acme/deep-thinker", name="Deep Thinker", tasks=["reasoning"],
        raw={"description": "A reasoning-only model. It does not answer chat questions."},
    )
    chat = _model(id="meta/muse-ember-1.1:free", name="Muse Ember",
                  modalities=["text", "image", "audio"],
                  output_modalities=["text"], tasks=["conversational"])
    kept = [x.id for x in m.filter_relevant(
        [tool_only, music, guard, reasoning_only, chat])]
    assert kept == ["meta/muse-ember-1.1:free"]
    assert m._is_tool_only(tool_only) is True
    assert m._is_chat_usable(chat) is True


def test_rank_prefers_general_chat_over_reasoning_branding():
    chat = _model(id="acme/plain-chat", tasks=["conversational"], context_length=32000)
    reasoning = _model(id="acme/big-reasoning-r1", tasks=["reasoning", "conversational"],
                       context_length=1_000_000)
    ranked = m.rank([reasoning, chat])
    assert ranked[0].id == "acme/plain-chat"


def test_cache_roundtrip_and_ttl(tmp_path):
    models = [_model()]
    m.save_cache(tmp_path, "openrouter", models)
    loaded = m.load_cached(tmp_path, "openrouter", ttl=3600)
    assert loaded and loaded[0].id == "x/y"
    assert m.load_cached(tmp_path, "openrouter", ttl=-1) is None  # expired
    assert m.load_cached(tmp_path, "nvidia") is None  # missing


def test_parse_openrouter_modalities_and_tasks():
    item = {
        "id": "acme/coder-1", "name": "Coder 1 reasoning",
        "description": "Great for coding and agentic tool use",
        "context_length": 64000,
        "pricing": {"prompt": "0", "completion": "0"},
        "architecture": {"modality": "text+image->text", "input_modalities": ["text", "image"]},
    }
    mod = m._parse_openrouter(item, score_hint=0.5)
    assert mod.modalities == ["text", "image"] and mod.context_length == 64000
    assert "coding" in mod.tasks and "agentic" in mod.tasks and "reasoning" in mod.tasks
    # Fallback modality-string parsing when input_modalities absent.
    item2 = {"id": "z/z", "architecture": {"modality": "text->text"}}
    assert m._parse_openrouter(item2).modalities == ["text"]


def test_parse_nvidia_inference():
    llm = m._parse_nvidia({"id": "meta/llama-3.1-70b-instruct"})
    assert llm.is_llm and llm.modalities == ["text"]
    emb = m._parse_nvidia({"id": "nv/nv-embed-v1"})
    assert emb.modalities == ["embeddings"]
    coder = m._parse_nvidia({"id": "deepseek/deepseek-coder-33b"})
    assert "coding" in coder.tasks
    assert m._parse_nvidia({"id": "openai/whisper-large"}).modalities == ["audio"]


def test_openrouter_models_cached_path_and_fetch_merge(tmp_path, monkeypatch):
    cached = [_model(id="cached/free")]
    m.save_cache(tmp_path, "openrouter", cached)
    out = asyncio.run(m.openrouter_models(tmp_path, ttl=3600, free_only=True))
    assert [x.id for x in out] == ["cached/free"]

    # Cold path: merge two sorts, best hint wins, HTTP errors skipped.
    rows_by_sort = {
        "a": [{"id": "m1", "name": "M1", "context_length": 1000,
               "pricing": {"prompt": "0", "completion": "0"},
               "architecture": {"input_modalities": ["text"]}}],
        "b": [{"id": "m1", "name": "M1", "context_length": 2000,
               "pricing": {"prompt": "0", "completion": "0"},
               "architecture": {"input_modalities": ["text"]}},
              {"id": "paid", "name": "P", "pricing": {"prompt": "1", "completion": "1"},
               "architecture": {"input_modalities": ["text"]}}],
    }

    async def fake_fetch(sort, limit=200):
        if sort == "c":
            raise m.httpx.ConnectError("down", request=None)
        return rows_by_sort.get(sort, [])

    monkeypatch.setattr(m, "OPENROUTER_SORTS", ["a", "b", "c"])
    monkeypatch.setattr(m, "_fetch_openrouter_raw", fake_fetch)
    cold = tmp_path / "cold"
    cold.mkdir()
    out2 = asyncio.run(m.openrouter_models(cold, ttl=3600, free_only=True))
    assert [x.id for x in out2] == ["m1"]  # paid filtered out
    assert (cold / ".cache" / "openrouter_models.json").exists()


def test_nvidia_models_failure_returns_empty(tmp_path, monkeypatch):
    async def boom():
        raise m.httpx.ConnectError("down", request=None)
    monkeypatch.setattr(m, "_fetch_nvidia_raw", boom)
    assert asyncio.run(m.nvidia_models(tmp_path, ttl=3600)) == []


def test_provider_menu_shape():
    # Clean separation: FREE TIER, NO API KEY REQUIRED, PAID TIER, LOCAL.
    assert [p.key for p in m.PROVIDER_MENU] == [
        "openrouter", "nvidia", "groq", "kilo", "dahl", "inferaft",
        "openai", "anthropic", "google", "xai", "deepseek", "zai",
        "moonshot", "minimax", "alibaba", "mistral", "cohere", "local"]
    assert [p.tier for p in m.PROVIDER_MENU] == (
        ["free"] * 3 + ["no_api_key"] + ["paid"] * 13 + ["local"])
    assert [p.requires_key for p in m.PROVIDER_MENU] == (
        [True] * 3 + [False] + [True] * 13 + [False])


# ---------------------------------------------------------------------------
# atlas CLI entry (extensionless, loaded by path)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def atlas_cli():
    from importlib.machinery import SourceFileLoader
    loader = SourceFileLoader("_atlas_cli_test", str(REPO / "atlas" / "bin" / "atlas"))
    spec = importlib.util.spec_from_loader("_atlas_cli_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_atlas_cli_test"] = mod
    loader.exec_module(mod)
    return mod


def test_cli_subcommand_registry(atlas_cli):
    names = set(atlas_cli.SUBCOMMANDS)
    assert {"install", "status", "start", "stop", "restart", "doctor", "version"} <= names


def test_cli_version_exit(atlas_cli, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["atlas", "--version"])
    assert atlas_cli.main() == 0
    assert atlas_cli.VERSION in capsys.readouterr().out


def test_cli_unknown_subcommand_hint(atlas_cli, monkeypatch, capsys):
    # Unknown token with no fuzzy match must not dispatch to a real command.
    monkeypatch.setattr(sys, "argv", ["atlas", "zzzqqq"])
    with pytest.raises(SystemExit) as ei:
        atlas_cli.main()
    assert ei.value.code == 2
