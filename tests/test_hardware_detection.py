"""Hardware detection: fixture parsing + profile shape (plan §4.1/§5.1)."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from localmodels import hardware as hw

GIB = 1024 ** 3

CPUINFO = """processor\t: 0
model name\t: AMD Ryzen 7 7800X3D 8-Core Processor
physical id\t: 0
core id\t: 0
flags\t\t: fpu avx2 avx512f f16c

processor\t: 1
model name\t: AMD Ryzen 7 7800X3D 8-Core Processor
physical id\t: 0
core id\t: 0
flags\t\t: fpu avx2 avx512f f16c

processor\t: 2
model name\t: AMD Ryzen 7 7800X3D 8-Core Processor
physical id\t: 0
core id\t: 1
flags\t\t: fpu avx2 avx512f f16c
"""

MEMINFO = """MemTotal:       32768000 kB
MemFree:         1024000 kB
MemAvailable:   24576000 kB
"""


def test_parse_proc_cpuinfo_and_meminfo():
    cpu = hw.parse_proc_cpuinfo(CPUINFO)
    assert cpu["model"] == "AMD Ryzen 7 7800X3D 8-Core Processor"
    assert cpu["logical_cores"] == 3
    assert cpu["physical_cores"] == 2
    assert "avx2" in cpu["features"] and "avx512f" in cpu["features"]
    mem = hw.parse_proc_meminfo(MEMINFO)
    assert mem["total_bytes"] == 32768000 * 1024
    # MemAvailable, not MemFree.
    assert mem["available_bytes"] == 24576000 * 1024


def test_parse_nvidia_smi_csv():
    text = ("NVIDIA GeForce RTX 3060, 12288, 11000, 1288, 8.6, 550.54\n"
            "NVIDIA GeForce RTX 4070 Ti SUPER, 16384, 16000, 384, 8.9, 550.54\n")
    gpus = hw.parse_nvidia_smi_csv(text)
    assert [g["name"] for g in gpus] == [
        "NVIDIA GeForce RTX 3060", "NVIDIA GeForce RTX 4070 Ti SUPER"]
    assert gpus[0]["vendor"] == "nvidia"
    assert gpus[0]["memory"]["kind"] == "dedicated"
    assert gpus[0]["memory"]["total_bytes"] == 12288 * 1024 ** 2
    assert gpus[0]["memory"]["free_bytes"] == 11000 * 1024 ** 2
    assert gpus[0]["compute_capability"] == "8.6"
    assert gpus[0]["driver_version"] == "550.54"
    # Bandwidth from lookup table, labelled as such (never "measured").
    assert gpus[0]["bandwidth_gbs"] == {"value": 360, "source": "lookup_table",
                                        "confidence": "medium"}
    # Longest match: 4070 Ti SUPER (672) must not resolve as 4070 Ti (504).
    assert gpus[1]["bandwidth_gbs"]["value"] == 672


def test_parse_nvidia_smi_na_fields():
    gpus = hw.parse_nvidia_smi_csv("Tesla P40, 24576, 24000, 576, [N/A], 535.1\n")
    assert gpus[0]["compute_capability"] is None
    assert gpus[0]["bandwidth_gbs"]["value"] == 346


def test_amd_sysfs_discrete():
    cards = [{"mem_info_vram_total": str(16 * GIB),
              "mem_info_vram_used": str(1 * GIB),
              "mem_info_gtt_total": str(16 * GIB),
              "mem_info_gtt_used": "0",
              "product_name": "AMD Radeon RX 7800 XT"}]
    gpus = hw.parse_amd_sysfs(cards, ram_total=32 * GIB)
    assert gpus[0]["memory"]["kind"] == "dedicated"
    assert gpus[0]["memory"]["total_bytes"] == 16 * GIB
    assert gpus[0]["memory"]["free_bytes"] == 15 * GIB
    assert gpus[0]["bandwidth_gbs"]["value"] == 624


def test_amd_sysfs_apu_trap_reports_unified_not_carveout():
    # Ryzen APU: 512MiB BIOS carve-out, real pool is GTT/system RAM.
    cards = [{"mem_info_vram_total": str(512 * 1024 ** 2),
              "mem_info_vram_used": str(400 * 1024 ** 2),
              "mem_info_gtt_total": str(64 * GIB),
              "mem_info_gtt_used": str(2 * GIB),
              "product_name": "AMD Radeon 890M"}]
    gpus = hw.parse_amd_sysfs(cards, ram_total=64 * GIB)
    gpu = gpus[0]
    assert gpu["memory"]["kind"] == "unified"
    assert gpu["memory"]["total_bytes"] == 64 * GIB
    assert gpu["memory"]["usable_bytes"] == int(64 * GIB * 0.75)
    assert any("carve-out" in n for n in gpu["notes"])


def test_parse_amd_and_intel_smi_json():
    amd = hw.parse_amd_smi_json(json.dumps(
        [{"product_name": "AMD Radeon RX 7900 XTX",
          "vram": {"size": {"value": 24576}}}]))
    assert amd[0]["name"] == "AMD Radeon RX 7900 XTX"
    assert amd[0]["bandwidth_gbs"]["value"] == 960
    intel = hw.parse_xpu_smi_json(json.dumps(
        {"device_list": [{"device_name": "Intel Arc A770",
                          "memory_physical_size_byte": 16 * GIB,
                          "eu_count": 512}]}))
    assert intel[0]["vendor"] == "intel"
    assert intel[0]["memory"]["total_bytes"] == 16 * GIB
    assert intel[0]["cores"] == {"value": 512, "unit": "eu",
                                 "source": "xpu_smi"}
    assert intel[0]["bandwidth_gbs"]["value"] == 560
    assert hw.parse_amd_smi_json("not json") == []
    assert hw.parse_xpu_smi_json("") == []


def test_parse_system_profiler_and_apple_binned_bandwidth():
    fixture = {
        "SPDisplaysDataType": [{"sppci_model": "Apple M4 Max",
                                "sppci_cores": "40"}],
        "SPHardwareDataType": [{"chip_type": "Apple M4 Max",
                                "physical_memory": "64 GB"}],
    }
    parsed = hw.parse_system_profiler_json(json.dumps(fixture))
    assert parsed == {"chip": "M4 Max", "gpu_cores": 40,
                      "memory_bytes": 64 * 1000 ** 3}
    # Binned variants: same chip name, different bandwidth by core count.
    assert hw.lookup_apple_chip("M4 Max", 40)["value"] == 546
    assert hw.lookup_apple_chip("M4 Max", 32)["value"] == 410
    # Unknown cores -> conservative tier, never the fast bin.
    assert hw.lookup_apple_chip("M4 Max", None)["value"] == 410
    assert hw.lookup_apple_chip("M3 Max", 40)["value"] == 400
    assert hw.lookup_apple_chip("M3 Max", None)["value"] == 300
    assert hw.lookup_apple_chip("M1", 8)["value"] == 68.25
    # Longest name first: M4 Pro is not plain M4.
    assert hw.lookup_apple_chip("M4 Pro", 20)["value"] == 273
    assert hw.lookup_apple_chip("M4", 10)["value"] == 120
    assert hw.lookup_apple_chip("Intel Iris", None) is None


def test_bandwidth_unknown_chip_is_low_confidence_class_estimate():
    hit = hw.lookup_bandwidth("NVIDIA GeForce RTX 9999", "nvidia")
    assert hit["source"] == "class_estimate"
    assert hit["confidence"] == "low"
    assert hw.lookup_bandwidth(None, None) is None


def test_parse_ioreg_working_set_and_vm_stat():
    assert hw.parse_ioreg_working_set(
        '"recommendedMaxWorkingSetSize" = 51539607552') == 51539607552
    assert hw.parse_ioreg_working_set("") is None
    vm = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
          "Pages free: 1000.\nPages inactive: 2000.\n"
          "Pages speculative: 500.\nPages active: 9000.\n")
    assert hw.parse_vm_stat(vm) == 3500 * 16384


def test_detect_container():
    assert hw.detect_container("0::/docker/abc123", env={}, marker_files=())
    assert hw.detect_container("0::/", env={"container": "podman"},
                               marker_files=())
    assert not hw.detect_container("0::/init.scope", env={}, marker_files=())


def test_summarize_lines():
    profile = {
        "host": {"os": "linux", "arch": "x86_64", "hostname": "box",
                 "container": False},
        "cpu": {"model": {"value": "Ryzen 7", "source": "proc_cpuinfo",
                          "confidence": "high"},
                "physical_cores": 8, "logical_cores": 16,
                "perf_cores": None, "eff_cores": None},
        "ram": {"total_bytes": 32 * GIB, "available_bytes": 20 * GIB},
        "gpus": hw.parse_nvidia_smi_csv(
            "NVIDIA GeForce RTX 3060, 12288, 11000, 1288, 8.6, 550.54\n"),
        "disk": {"data_dir_free_bytes": 100 * GIB},
        "existing_runtimes": [{"kind": "ollama",
                               "url": "http://127.0.0.1:11434",
                               "reachable": True}],
    }
    lines = hw.summarize(profile)
    text = "\n".join(lines)
    assert "RTX 3060" in text and "12.0 GiB VRAM" in text
    assert "~360 GB/s (lookup)" in text
    assert "RAM: 32.0 GiB" in text
    assert "8 physical" in text and "Ryzen 7" in text
    assert "ollama" in text
    assert hw.summarize({"gpus": []})[0].startswith("GPU: none detected")


def test_detect_hardware_cache_ttl_and_refresh(tmp_path, monkeypatch):
    cache_dir = tmp_path / "local_data"
    cache_dir.mkdir(parents=True)
    cached = {"detected_at": "2026-12-26T00:00:00Z",
              "host": {"os": "linux", "arch": "x86_64", "hostname": "cached",
                       "container": False},
              "cpu": {}, "ram": {}, "gpus": [], "disk": {},
              "existing_runtimes": []}
    (cache_dir / "hardware_cache.json").write_text(json.dumps(cached))
    # Fresh cache is returned without probing.
    assert hw.detect_hardware(tmp_path)["host"]["hostname"] == "cached"
    # Stale cache + refresh re-probes (probes stubbed: no real GPU/network).
    old = time.time() - hw.CACHE_TTL_SECONDS - 10
    import os
    os.utime(cache_dir / "hardware_cache.json", (old, old))
    monkeypatch.setattr(hw, "_probe_existing_runtimes", lambda: [])
    profile = hw.detect_hardware(tmp_path)
    assert profile["host"]["hostname"] != "cached"
    assert set(profile) >= {"detected_at", "host", "cpu", "ram", "gpus",
                            "disk", "existing_runtimes"}
    assert profile["cpu"]["model"]["source"] in (
        "proc_cpuinfo", "sysctl", "cim", "environment", "unknown")
    # Cache rewritten by the refresh-path detection.
    rewritten = json.loads((cache_dir / "hardware_cache.json").read_text())
    assert rewritten["host"]["hostname"] == profile["host"]["hostname"]
