"""Browser flows with a scripted prompt + hardware presentation."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from localmodels import browser, descriptor, hardware as hw, hf

GIB = 1024 ** 3

# Dominic's tested box: RTX 3060 12GB / Ryzen 5 5600 / 30GB / 201GB free.
PROFILE_3060 = {
    "host": {"os": "linux", "arch": "x86_64", "hostname": "gibliz"},
    "cpu": {"model": {"value": "AMD Ryzen 5 5600"}, "physical_cores": 6,
            "logical_cores": 12, "features": ["avx2"]},
    "ram": {"total_bytes": 30 * GIB, "available_bytes": 24 * GIB},
    "gpus": hw.parse_nvidia_smi_csv(
        "NVIDIA GeForce RTX 3060, 12288, 11000, 1288, 8.6, 550.54\n"),
    "disk": {"data_dir_free_bytes": 201 * GIB},
    "existing_runtimes": [], "cuda_version": "12.4",
}

CPU_ONLY = {
    "host": {"os": "linux", "arch": "x86_64", "hostname": "box"},
    "cpu": {"model": {"value": "Intel Core i5"}, "physical_cores": 4,
            "logical_cores": 8, "features": ["avx2"]},
    "ram": {"total_bytes": 16 * GIB, "available_bytes": 12 * GIB},
    "gpus": [], "disk": {"data_dir_free_bytes": 100 * GIB},
    "existing_runtimes": [],
}


class ScriptedPrompt(browser.NumberedPrompt):
    def __init__(self, answers):
        self.answers = iter(answers)
        self.out = []
        super().__init__(input_fn=lambda prompt="": next(self.answers),
                         output_fn=self.out.append)

    @property
    def text_out(self):
        return "\n".join(self.out)


def fake_hf_client():
    search = [{"id": "org/Cool-8B-GGUF", "author": "org",
               "downloads": 2000000, "likes": 900,
               "lastModified": "2026-12-01T00:00:00Z",
               "cardData": {"license": "apache-2.0"}, "gated": False,
               "gguf": {"total": 8000000000, "architecture": "qwen3",
                        "context_length": 40960}, "sha": "a" * 40}]
    tree = [
        {"type": "file", "path": "cool-8b-Q4_K_M.gguf",
         "lfs": {"oid": "b" * 64, "size": 4900000000}},
        {"type": "file", "path": "cool-8b-Q8_0.gguf",
         "lfs": {"oid": "c" * 64, "size": 8500000000}},
    ]

    def transport(url, headers, timeout):
        if "/tree/" in url:
            return 200, {}, json.dumps(tree).encode()
        if url.endswith("/api/models/org/Cool-8B-GGUF"):
            return 200, {}, json.dumps(search[0]).encode()
        return 200, {}, json.dumps(search).encode()

    return hf.HFClient(transport=transport, token=None)


# --------------------------------------------------------------------------
# hardware presentation
# --------------------------------------------------------------------------

def test_summarize_3060_full_presentation():
    text = "\n".join(hw.summarize(PROFILE_3060))
    assert "gibliz (linux/x86_64)" in text
    assert "RTX 3060" in text and "12.0 GiB VRAM" in text
    assert "sm_86 Ampere" in text
    assert "Acceleration: cuda 12.4, vulkan, cpu" in text
    assert "AMD Ryzen 5 5600 (6 physical cores, 12 threads)" in text
    assert "RAM: 30.0 GiB (24.0 GiB available)" in text
    assert "Disk free: 201.0 GiB" in text


def test_summarize_cpu_only_and_backends():
    text = "\n".join(hw.summarize(CPU_ONLY))
    assert "GPU: none detected (CPU-only, AVX2)" in text
    assert "Acceleration: cpu" in text
    assert hw.accel_backends(CPU_ONLY) == ["cpu"]


def test_accel_backends_amd_intel_apple():
    amd = {"host": {"os": "linux"}, "rocm_present": True,
           "gpus": [{"vendor": "amd", "usable_for_compute": True}]}
    assert hw.accel_backends(amd) == ["rocm", "vulkan", "cpu"]
    amd_no_rocm = {"host": {"os": "linux"}, "rocm_present": False,
                   "gpus": [{"vendor": "amd", "usable_for_compute": True}]}
    assert hw.accel_backends(amd_no_rocm) == ["vulkan", "cpu"]
    intel = {"host": {"os": "linux"},
             "gpus": [{"vendor": "intel", "usable_for_compute": True}]}
    assert hw.accel_backends(intel) == ["vulkan", "cpu"]
    apple = {"host": {"os": "macos"},
             "gpus": [{"vendor": "apple", "usable_for_compute": True}]}
    assert hw.accel_backends(apple) == ["metal", "cpu"]


def test_summarize_existing_runtimes_running_and_installed():
    profile = {**PROFILE_3060,
               "existing_runtimes": [{"kind": "ollama",
                                      "url": "http://127.0.0.1:11434",
                                      "reachable": True}],
               "runtime_binaries": [
                   {"kind": "llama_server", "path": "/usr/bin/llama-server"},
                   {"kind": "ollama", "path": "/usr/bin/ollama"}]}
    text = "\n".join(hw.summarize(profile))
    assert "ollama at http://127.0.0.1:11434 (running)" in text
    assert "llama_server installed (/usr/bin/llama-server)" in text
    assert text.count("ollama") == 1  # running wins over installed


# --------------------------------------------------------------------------
# recommendations
# --------------------------------------------------------------------------

def test_recommendations_3060_five_agent_ready():
    from localmodels import catalogue
    picks = browser.recommendations(catalogue.load_catalogue()["entries"],
                                    PROFILE_3060)
    assert len(picks) == 5
    assert all(p["estimate"]["agent_ready"] for p in picks)
    ids = [p["entry"]["id"] for p in picks]
    # The model Dominic proved on this box leads the list.
    assert ids[0] == "qwen3-8b"
    assert picks[0]["quant"]["name"] == "Q5_K_M"


def test_recommendations_cpu_only_still_returns_picks():
    from localmodels import catalogue
    picks = browser.recommendations(catalogue.load_catalogue()["entries"],
                                    CPU_ONLY)
    assert picks
    assert all(p["estimate"]["fit"]["pool"] == "cpu" for p in picks)


def test_rough_fit_tag():
    assert browser.rough_fit_tag(5 * GIB, PROFILE_3060) == \
        "fits GPU fully (rough)"
    assert browser.rough_fit_tag(17 * GIB, PROFILE_3060) == \
        "GPU+CPU offload (rough)"
    assert browser.rough_fit_tag(8 * GIB, CPU_ONLY) == \
        "CPU/RAM only (rough)"
    assert browser.rough_fit_tag(200 * GIB, PROFILE_3060).startswith(
        "too big")
    assert browser.rough_fit_tag(None, PROFILE_3060).startswith("fit unknown")


# --------------------------------------------------------------------------
# menu plumbing
# --------------------------------------------------------------------------

def test_numbered_prompt_back_and_invalid():
    prompt = ScriptedPrompt(["99", "2"])
    options = [{"label": "a", "detail": None, "value": "a"},
               {"label": "b", "detail": None, "value": "b"}]
    assert prompt.choose("Pick:", options) == "b"
    assert ScriptedPrompt(["b"]).choose("Pick:", options) is browser.BACK


def test_parse_key_and_render_menu():
    assert browser.parse_key(b"\x1b[A") == "up"
    assert browser.parse_key(b"\x1b[B") == "down"
    assert browser.parse_key(b"\r") == "enter"
    assert browser.parse_key(b"\x1b") == "back"
    lines = browser.render_menu(
        "Title", [{"label": "one", "detail": "d", "value": 1}], 0)
    assert lines[1].startswith("> one")
    assert lines[2].strip() == "Back"


def test_arrow_prompt_falls_back_when_not_tty():
    prompt = browser.ArrowPrompt(stdin=object(), stdout=object())
    # Non-TTY objects: isatty missing -> numbered path needs input_fn;
    # swap in scripted IO to prove the fallback branch is taken.
    answers = iter(["1"])
    prompt.input_fn = lambda p="": next(answers)
    prompt.output_fn = lambda line: None
    assert prompt.choose("Pick:", [{"label": "x", "detail": None,
                                    "value": "x"}]) == "x"


# --------------------------------------------------------------------------
# end-to-end flows (scripted)
# --------------------------------------------------------------------------

def test_flow_recommended_to_descriptor():
    # main menu 1 -> first recommendation (qwen3-8b) -> quant 1 -> y
    prompt = ScriptedPrompt(["1", "1", "1", "y"])
    d = browser.browse_local_models(PROFILE_3060, prompt=prompt,
                                    hf_client=fake_hf_client())
    assert d["source"] == "catalogue"
    assert descriptor.validate_descriptor(d) == []
    assert "Recommended for this machine" in prompt.text_out
    assert "agent-ready" in prompt.text_out
    assert "(est.)" in prompt.text_out


def test_flow_back_from_main_menu_returns_none():
    prompt = ScriptedPrompt(["b"])
    assert browser.browse_local_models(PROFILE_3060, prompt=prompt) is None


def test_flow_search_hf_to_descriptor():
    # 3 search -> query -> 1st result -> 1st quant (Q4_K_M) -> y
    prompt = ScriptedPrompt(["3", "cool", "1", "1", "y"])
    d = browser.browse_local_models(PROFILE_3060, prompt=prompt,
                                    hf_client=fake_hf_client())
    assert d["source"] == "hf" and d["repo_id"] == "org/Cool-8B-GGUF"
    assert d["quant"] == "Q4_K_M"
    assert d["size_bytes"] == 4900000000
    assert d["files"][0]["sha256"] == "b" * 64
    assert descriptor.validate_descriptor(d) == []
    assert "↓2.0M" in prompt.text_out and "apache-2.0" in prompt.text_out
    assert "fits GPU fully (rough)" in prompt.text_out


def test_flow_hf_url_file_picks_that_quant():
    prompt = ScriptedPrompt(
        ["4", "https://huggingface.co/org/Cool-8B-GGUF/blob/main/"
              "cool-8b-Q8_0.gguf", "1", "y"])
    d = browser.browse_local_models(PROFILE_3060, prompt=prompt,
                                    hf_client=fake_hf_client())
    assert d["source"] == "hf" and d["quant"] == "Q8_0"


def test_flow_search_offline_returns_to_menu():
    def dead(url, headers, timeout):
        raise hf.HFError("offline", "Could not reach Hugging Face")
    prompt = ScriptedPrompt(["3", "cool", "b"])
    result = browser.browse_local_models(
        PROFILE_3060, prompt=prompt,
        hf_client=hf.HFClient(transport=dead, token=None))
    assert result is None
    assert "Could not reach Hugging Face" in prompt.text_out


def test_flow_popular_catalogue_and_trending():
    prompt = ScriptedPrompt(["2", "13", "1", "y"])  # 12 catalogue + trending
    d = browser.browse_local_models(PROFILE_3060, prompt=prompt,
                                    hf_client=fake_hf_client())
    assert d["source"] == "hf"
    assert "[HF trending]" in prompt.text_out
    assert "[catalogue]" in prompt.text_out


def test_flow_gguf_url_and_path_and_existing(tmp_path):
    from test_local_descriptor_sources import make_gguf
    path = make_gguf(tmp_path / "local-Q4_K_M.gguf")

    prompt = ScriptedPrompt(
        ["5", "https://example.com/m-Q4_K_M.gguf", "y"])
    d = browser.browse_local_models(
        PROFILE_3060, prompt=prompt,
        url_validator=lambda url: {"ok": True, "errors": [], "warnings": [],
                                   "filename": "m-Q4_K_M.gguf",
                                   "size_bytes": 1000, "quant": "Q4_K_M",
                                   "magic_checked": True})
    assert d["source"] == "url"
    assert descriptor.validate_descriptor(d) == []

    prompt = ScriptedPrompt(["6", str(path), "y"])
    d = browser.browse_local_models(PROFILE_3060, prompt=prompt)
    assert d["source"] == "path" and d["context_max"] == 40960

    prompt = ScriptedPrompt(["7", "1", "2", "y"])
    d = browser.browse_local_models(
        PROFILE_3060, prompt=prompt,
        existing_detector=lambda: [{
            "kind": "llama_server", "base_url": "http://127.0.0.1:8080/v1",
            "models": ["model-a", "model-b"], "warnings": []}])
    assert d["source"] == "existing" and d["model_id"] == "model-b"
    assert d["runtime_kind"] == "llama_server"


def test_flow_existing_manual_url():
    prompt = ScriptedPrompt(["7", "1", "http://127.0.0.1:9999", "y"])
    d = browser.browse_local_models(
        PROFILE_3060, prompt=prompt,
        existing_detector=lambda: [],
        server_probe=lambda url: {"ok": True, "errors": [], "warnings": [],
                                  "base_url": "http://127.0.0.1:9999/v1",
                                  "models": ["only-model"],
                                  "kind": "openai_compatible"})
    assert d["source"] == "existing" and d["model_id"] == "only-model"


def test_confirm_no_returns_to_menu():
    prompt = ScriptedPrompt(["1", "1", "1", "n", "b"])
    assert browser.browse_local_models(PROFILE_3060, prompt=prompt,
                                       hf_client=fake_hf_client()) is None


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_run_local_discovery_handoff_with_fake_deployment(tmp_path):
    """A's contract: browse -> C configure -> C deploy -> model id."""
    seen = {}

    class FakeDeployment:
        @staticmethod
        def normalize_descriptor(d):
            seen["descriptor"] = d
            return {"source": d["source"], "display_name": d["display_name"]}

        @staticmethod
        def configure_interactively(model, hardware=None, defaults=None):
            seen["defaults"] = defaults
            return {"quant": defaults["quant"], "context": 32768}

        @staticmethod
        def deploy(model, config, data_dir, hardware=None, progress_cb=None,
                   start_runtime=False, activate=False):
            seen["deploy"] = (config, data_dir, start_runtime, activate)
            return {"preset_name": "qwen3-8b-q5-k-m"}

    # Recommended -> first pick (qwen3-8b, quant menu) -> quant 1.
    # No browser confirm: deployment summary is the confirm step.
    prompt = ScriptedPrompt(["1", "1", "1"])
    model_id = browser.run_local_discovery(
        repo_root=str(REPO), prompt=prompt, data_dir=str(tmp_path),
        profile=PROFILE_3060, hf_client=fake_hf_client(),
        deployment=FakeDeployment)
    assert model_id == "qwen3-8b-q5-k-m"
    assert seen["descriptor"]["source"] == "catalogue"
    assert seen["descriptor"]["catalogue_id"] == "qwen3-8b"
    assert seen["deploy"][2:] == (True, True)  # start + activate


def test_run_local_discovery_back_returns_none(tmp_path):
    prompt = ScriptedPrompt(["b"])
    assert browser.run_local_discovery(
        prompt=prompt, data_dir=str(tmp_path), profile=PROFILE_3060,
        hf_client=fake_hf_client(), deployment=object()) is None
