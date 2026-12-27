"""Hardware detection for Atlas local-model discovery (plan §4.1 / §5.1).

Layered, best-effort probes run on the *inference host* (the machine running
the dashboard API / CLI), never on the viewing client.  Every probe is
guarded: a missing tool, a timeout or an unparsable output degrades that
field to ``None`` / low confidence instead of raising.  ``value + source +
confidence`` is carried where the plan specifies it; every field is nullable
and "unknown" is a first-class result.

Dependency decision: stdlib only.  ``psutil`` is not in requirements.txt and
is not needed -- procfs/sysfs/subprocess/ctypes cover Linux, macOS and
Windows.  If psutil (or NVIDIA's ``pynvml`` from the ``nvidia-ml-py``
package) happens to be installed it is used opportunistically via optional
import, with the stdlib path as fallback.  No new pinned dependency is
required for Phase 1; the coordinator may still choose to pin psutil later
for affinity/available-RAM fidelity on Windows.

Bandwidth is *always* a lookup (chip_tables.json) or a labelled class
estimate -- no OS reports memory bandwidth, so it is never presented as
measured.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

CACHE_TTL_SECONDS = 3600
_TABLES_PATH = Path(__file__).with_name("chip_tables.json")
_tables_cache: dict | None = None

GIB = 1024 ** 3


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _run(cmd: list[str], timeout: float = 4.0) -> str | None:
    """Run a probe command; return stdout text or None on any failure."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _read(path: str | Path) -> str | None:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return None


def _int(value) -> int | None:
    try:
        if value is None or value == "" or str(value).strip() in ("[N/A]", "N/A"):
            return None
        return int(float(str(value).strip().replace(",", "")))
    except (TypeError, ValueError):
        return None


def _field(value, source: str, confidence: str = "high") -> dict:
    return {"value": value, "source": source, "confidence": confidence}


def chip_tables() -> dict:
    global _tables_cache
    if _tables_cache is None:
        try:
            _tables_cache = json.loads(_TABLES_PATH.read_text())
        except (OSError, ValueError):
            _tables_cache = {}
    return _tables_cache


def _norm_name(name: str | None) -> str:
    s = (name or "").upper()
    for junk in ("NVIDIA", "GEFORCE", "AMD", "RADEON", "INTEL(R)", "INTEL",
                 "APPLE", "GPU", "(TM)", "(R)"):
        s = s.replace(junk, " ")
    return re.sub(r"\s+", " ", s).strip()


def lookup_bandwidth(name: str | None, vendor: str | None = None,
                     gpu_cores: int | None = None,
                     memory_kind: str | None = None) -> dict | None:
    """Bandwidth/FLOPS lookup. Returns {value, source, confidence,
    flops_tflops} or a low-confidence class estimate; None only when there
    is nothing at all to go on (no name and no vendor)."""
    tables = chip_tables()
    vendor = (vendor or "").lower()
    if vendor == "apple" or (name and re.search(r"\bM[1-9]\b", name or "")):
        hit = lookup_apple_chip(name, gpu_cores)
        if hit:
            return hit
    section = {"nvidia": "nvidia", "amd": "amd", "intel": "intel"}.get(vendor)
    sections = [section] if section else ["nvidia", "amd", "intel"]
    norm = _norm_name(name)
    best = None
    for sec in sections:
        for row in tables.get(sec) or []:
            match = _norm_name(row.get("match"))
            if match and match in norm:
                # Longest match wins: "RTX 3060 TI" must beat "RTX 3060",
                # "RTX 4070 TI SUPER" must beat "RTX 4070 TI".
                if best is None or len(match) > len(_norm_name(best.get("match"))):
                    best = row
    if best is not None:
        return {"value": best.get("bandwidth_gbs"), "source": "lookup_table",
                "confidence": "medium",
                "flops_tflops": best.get("flops_tflops")}
    # Class estimate, labelled low confidence -- never an exact-looking fake.
    classes = tables.get("class_estimates") or {}
    if memory_kind in ("shared", "unified") and vendor != "apple":
        row = classes.get("integrated_shared")
    elif vendor == "apple":
        row = classes.get("apple_unknown")
    elif vendor in ("nvidia", "amd", "intel"):
        row = classes.get(f"{vendor}_unknown_discrete")
    elif name:
        row = classes.get("unknown_discrete")
    else:
        return None
    if not row:
        return None
    return {"value": row.get("bandwidth_gbs"), "source": "class_estimate",
            "confidence": "low", "flops_tflops": row.get("flops_tflops")}


def lookup_apple_chip(name: str | None,
                      gpu_cores: int | None = None) -> dict | None:
    """Apple bandwidth keyed on (chip, GPU cores).

    Binned M3/M4 Max variants share a chip name with different bandwidth,
    so a core-count match beats the chip-only row, and the chip-only row is
    the conservative (lower-bandwidth) tier when cores are unknown.
    Longest chip name first so "M4 Max" never matches plain "M4".
    """
    if not name:
        return None
    rows = chip_tables().get("apple") or []
    norm = re.sub(r"\s+", " ", name).strip()
    candidates = [r for r in rows
                  if re.search(r"\b" + re.escape(r["chip"]) + r"\b", norm,
                               re.IGNORECASE)]
    if not candidates:
        return None
    longest = max(len(r["chip"]) for r in candidates)
    candidates = [r for r in candidates if len(r["chip"]) == longest]
    chosen = None
    if gpu_cores:
        for r in candidates:
            if r.get("gpu_cores") == gpu_cores:
                chosen = r
                break
    if chosen is None:
        for r in candidates:
            if r.get("gpu_cores") is None:
                chosen = r
                break
    if chosen is None:
        chosen = min(candidates, key=lambda r: r["bandwidth_gbs"])
    return {"value": chosen.get("bandwidth_gbs"), "source": "lookup_table",
            "confidence": "medium" if gpu_cores or chosen.get("gpu_cores") is None
            else "low",
            "flops_tflops": chosen.get("flops_tflops")}


def _gpu_dict(vendor, name, kind, total, free=None, usable=None, cores=None,
              cores_unit=None, cores_source=None, compute_capability=None,
              driver_version=None, usable_for_compute=True, notes=None,
              cuda_version=None) -> dict:
    bw = lookup_bandwidth(name, vendor,
                          gpu_cores=(cores if cores_unit == "gpu_cores" else None),
                          memory_kind=kind)
    flops = None
    if bw and bw.get("flops_tflops") is not None:
        flops = {"value": bw["flops_tflops"], "source": bw["source"],
                 "confidence": bw["confidence"]}
    bandwidth = None
    if bw:
        bandwidth = {"value": bw["value"], "source": bw["source"],
                     "confidence": bw["confidence"]}
    if usable is None and total is not None:
        # Metal/unified ceiling ~74-78% of the pool; dedicated VRAM is
        # usable in full (estimator applies its own headroom thresholds).
        usable = int(total * 0.75) if kind in ("unified", "shared") else total
    return {
        "vendor": vendor or "unknown",
        "name": name,
        "memory": {"kind": kind, "total_bytes": total, "free_bytes": free,
                   "usable_bytes": usable},
        "cores": ({"value": cores, "unit": cores_unit, "source": cores_source}
                  if cores is not None else
                  {"value": None, "unit": cores_unit, "source": cores_source}),
        "compute_capability": compute_capability,
        "driver_version": driver_version,
        "cuda_version": cuda_version,
        "bandwidth_gbs": bandwidth,
        "flops_tflops": flops,
        "usable_for_compute": bool(usable_for_compute),
        "notes": list(notes or []),
    }


# --------------------------------------------------------------------------
# CPU / RAM parsers (fixture-testable)
# --------------------------------------------------------------------------

def parse_proc_cpuinfo(text: str) -> dict:
    model = None
    flags: list[str] = []
    physical_ids: set[tuple[str, str]] = set()
    logical = 0
    cur_phys, cur_core = "0", None
    for line in (text or "").splitlines():
        if ":" not in line:
            if cur_core is not None:
                physical_ids.add((cur_phys, cur_core))
            cur_phys, cur_core = "0", None
            continue
        key, _, val = line.partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "model name" and model is None:
            model = val
        elif key == "processor":
            logical += 1
        elif key == "physical id":
            cur_phys = val
        elif key == "core id":
            cur_core = val
        elif key in ("flags", "features") and not flags:
            flags = val.split()
    if cur_core is not None:
        physical_ids.add((cur_phys, cur_core))
    features = [f for f in ("avx2", "avx512f", "avx512", "neon", "asimd", "f16c")
                if f in flags]
    return {"model": model,
            "physical_cores": len(physical_ids) or None,
            "logical_cores": logical or None,
            "features": features}


def parse_proc_meminfo(text: str) -> dict:
    vals = {}
    for line in (text or "").splitlines():
        m = re.match(r"(\w+):\s+(\d+)\s*kB", line)
        if m:
            vals[m.group(1)] = int(m.group(2)) * 1024
    return {"total_bytes": vals.get("MemTotal"),
            # MemAvailable is the honest figure (not MemFree).
            "available_bytes": vals.get("MemAvailable", vals.get("MemFree"))}


def parse_vm_stat(text: str, page_size: int = 16384) -> int | None:
    """Approximate available RAM from macOS vm_stat (free+inactive+speculative)."""
    pages = {}
    for line in (text or "").splitlines():
        m = re.match(r"Pages (\w+):\s+(\d+)", line)
        if m:
            pages[m.group(1)] = int(m.group(2))
        m = re.search(r"page size of (\d+) bytes", line)
        if m:
            page_size = int(m.group(1))
    if not pages:
        return None
    avail = sum(pages.get(k, 0) for k in ("free", "inactive", "speculative"))
    return avail * page_size or None


def detect_container(cgroup_text: str | None = None,
                     env: dict | None = None,
                     marker_files: tuple = ("/.dockerenv", "/run/.containerenv")
                     ) -> bool:
    env = os.environ if env is None else env
    if env.get("container"):
        return True
    if any(os.path.exists(p) for p in marker_files):
        return True
    if cgroup_text is None:
        cgroup_text = _read("/proc/1/cgroup") or ""
    return bool(re.search(r"docker|kubepods|containerd|lxc|podman",
                          cgroup_text or ""))


# --------------------------------------------------------------------------
# GPU parsers (fixture-testable)
# --------------------------------------------------------------------------

def parse_nvidia_smi_csv(text: str) -> list[dict]:
    """Parse `nvidia-smi --query-gpu=name,memory.total,memory.free,
    memory.used,compute_cap,driver_version --format=csv,noheader,nounits`.
    Shorter field lists are tolerated (fields vary by driver)."""
    gpus = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.lower().startswith("name"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if not parts or not parts[0]:
            continue
        name = parts[0]
        total_mib = _int(parts[1]) if len(parts) > 1 else None
        free_mib = _int(parts[2]) if len(parts) > 2 else None
        # parts[3] = memory.used when present
        cc = parts[4] if len(parts) > 4 and parts[4] not in ("[N/A]", "N/A") else None
        driver = parts[5] if len(parts) > 5 and parts[5] not in ("[N/A]", "N/A") else None
        total = total_mib * 1024 ** 2 if total_mib else None
        free = free_mib * 1024 ** 2 if free_mib is not None else None
        gpus.append(_gpu_dict("nvidia", name, "dedicated", total, free=free,
                              cores_unit="cuda_cores", cores_source="nvidia_smi",
                              compute_capability=cc, driver_version=driver))
    return gpus


def _amd_gpu_from_sysfs(values: dict, ram_total: int | None = None) -> dict | None:
    """Build a GPU dict from amdgpu sysfs values.

    APU trap: Ryzen APUs / Strix Halo expose a tiny BIOS VRAM carve-out in
    mem_info_vram_total while the real capacity is GTT / system RAM.
    Reporting vram_total alone would call a 128GB unified box a 512MB GPU,
    so a small carve-out with a large GTT pool is reported as unified.
    """
    vram_total = _int(values.get("mem_info_vram_total"))
    vram_used = _int(values.get("mem_info_vram_used"))
    gtt_total = _int(values.get("mem_info_gtt_total"))
    gtt_used = _int(values.get("mem_info_gtt_used"))
    name = (values.get("product_name") or "").strip() or None
    if vram_total is None and gtt_total is None:
        return None
    notes = []
    is_apu = bool(vram_total is not None and gtt_total
                  and vram_total <= 2 * GIB and gtt_total > max(4 * vram_total, 8 * GIB))
    if is_apu:
        total = gtt_total
        usable = int(min(gtt_total, (ram_total or gtt_total) * 0.75)) \
            if ram_total else int(gtt_total * 0.75)
        free = (gtt_total - gtt_used) if gtt_used is not None else None
        notes.append(
            "APU/unified: BIOS VRAM carve-out is "
            f"{(vram_total or 0) / GIB:.1f} GiB; real capacity is the "
            "GTT/system-RAM pool, reported as unified.")
        return _gpu_dict("amd", name or "AMD APU (integrated)", "unified",
                         total, free=free, usable=usable,
                         cores_unit="cu", cores_source="sysfs", notes=notes)
    free = (vram_total - vram_used) if (vram_total and vram_used is not None) else None
    if gtt_total:
        notes.append("GTT (system RAM reachable by GPU) also present; "
                     "dedicated VRAM is the primary pool.")
    return _gpu_dict("amd", name or "AMD GPU", "dedicated", vram_total,
                     free=free, cores_unit="cu", cores_source="sysfs",
                     notes=notes)


def parse_amd_sysfs(cards: list[dict], ram_total: int | None = None) -> list[dict]:
    out = []
    for values in cards or []:
        gpu = _amd_gpu_from_sysfs(values, ram_total=ram_total)
        if gpu:
            out.append(gpu)
    return out


def parse_amd_smi_json(text_or_obj) -> list[dict]:
    """Parse `amd-smi list/static --json` defensively (schema churns)."""
    try:
        data = json.loads(text_or_obj) if isinstance(text_or_obj, str) else text_or_obj
    except (ValueError, TypeError):
        return []
    entries = data if isinstance(data, list) else \
        data.get("gpu_data") or data.get("gpus") or [data]
    gpus = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        flat = json.dumps(entry)
        name_m = re.search(r'"(?:product_name|name|market_name)"\s*:\s*"([^"]+)"', flat)
        vram_m = re.search(r'"vram"\s*:\s*\{[^}]*"(?:size|total)"\s*:\s*\{?\s*"?([\d.]+)',
                           flat)
        name = name_m.group(1) if name_m else "AMD GPU"
        total = None
        if vram_m:
            val = float(vram_m.group(1))
            # amd-smi reports VRAM size in MB in current schemas.
            total = int(val * 1024 ** 2) if val < 1024 ** 2 else int(val)
        gpus.append(_gpu_dict("amd", name, "dedicated", total,
                              cores_unit="cu", cores_source="amd_smi"))
    return gpus


def parse_xpu_smi_json(text_or_obj) -> list[dict]:
    """Parse `xpu-smi discovery -j` defensively."""
    try:
        data = json.loads(text_or_obj) if isinstance(text_or_obj, str) else text_or_obj
    except (ValueError, TypeError):
        return []
    entries = data if isinstance(data, list) else \
        data.get("device_list") or data.get("devices") or [data]
    gpus = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("device_name") or entry.get("name") or "Intel GPU"
        mem = entry.get("memory_physical_size_byte") or \
            entry.get("memory_physical_size") or entry.get("memory_total")
        total = _int(mem)
        if total is not None and total < 1024 ** 3:  # reported in MiB
            total *= 1024 ** 2
        eu = _int(entry.get("eu_count") or entry.get("number_of_eus"))
        kind = "dedicated" if (total and total >= 2 * GIB) else "shared"
        gpus.append(_gpu_dict("intel", name, kind, total, cores=eu,
                              cores_unit="eu", cores_source="xpu_smi"))
    return gpus


def parse_system_profiler_json(text_or_obj) -> dict:
    """Parse `system_profiler -json SPDisplaysDataType SPHardwareDataType`.

    Returns {chip, gpu_cores, memory_bytes} (any may be None)."""
    try:
        data = json.loads(text_or_obj) if isinstance(text_or_obj, str) else text_or_obj
    except (ValueError, TypeError):
        return {"chip": None, "gpu_cores": None, "memory_bytes": None}
    chip = cores = mem = None
    for disp in (data or {}).get("SPDisplaysDataType") or []:
        if not isinstance(disp, dict):
            continue
        chip = chip or disp.get("sppci_model") or disp.get("_name")
        raw_cores = disp.get("sppci_cores") or disp.get("spdisplays_cores")
        cores = cores or _int(re.sub(r"[^\d]", "", str(raw_cores or "")) or None)
    for hw in (data or {}).get("SPHardwareDataType") or []:
        if not isinstance(hw, dict):
            continue
        chip = chip or hw.get("chip_type")
        mem_raw = str(hw.get("physical_memory") or "")
        m = re.match(r"([\d.]+)\s*(GB|TB)", mem_raw, re.IGNORECASE)
        if m:
            mem = int(float(m.group(1)) * (1000 ** 3 if m.group(2).upper() == "GB"
                                           else 1000 ** 4))
    if chip:
        chip = re.sub(r"^Apple\s+", "", str(chip)).strip()
    return {"chip": chip, "gpu_cores": cores, "memory_bytes": mem}


def parse_ioreg_working_set(text: str) -> int | None:
    m = re.search(r'"recommendedMaxWorkingSetSize"\s*=\s*(\d+)', text or "")
    return int(m.group(1)) if m else None


# --------------------------------------------------------------------------
# live probes
# --------------------------------------------------------------------------

def _psutil():
    try:
        import psutil  # optional; not a pinned dependency
        return psutil
    except Exception:
        return None


def _probe_cpu_ram(os_name: str) -> tuple[dict, dict]:
    cpu = {"model": _field(None, "unknown", "low"), "physical_cores": None,
           "logical_cores": os.cpu_count(), "affinity_cores": None,
           "features": [], "perf_cores": None, "eff_cores": None}
    ram = {"total_bytes": None, "available_bytes": None}
    try:
        cpu["affinity_cores"] = len(os.sched_getaffinity(0))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass
    ps = _psutil()
    if ps is not None:
        try:
            cpu["physical_cores"] = ps.cpu_count(logical=False)
            cpu["logical_cores"] = ps.cpu_count(logical=True) or cpu["logical_cores"]
            vm = ps.virtual_memory()
            ram = {"total_bytes": vm.total, "available_bytes": vm.available}
        except Exception:
            pass
    if os_name == "linux":
        info = parse_proc_cpuinfo(_read("/proc/cpuinfo") or "")
        if info["model"]:
            cpu["model"] = _field(info["model"], "proc_cpuinfo")
        cpu["physical_cores"] = cpu["physical_cores"] or info["physical_cores"]
        cpu["logical_cores"] = info["logical_cores"] or cpu["logical_cores"]
        cpu["features"] = info["features"]
        mem = parse_proc_meminfo(_read("/proc/meminfo") or "")
        ram["total_bytes"] = ram["total_bytes"] or mem["total_bytes"]
        ram["available_bytes"] = ram["available_bytes"] or mem["available_bytes"]
    elif os_name == "macos":
        brand = (_run(["sysctl", "-n", "machdep.cpu.brand_string"]) or "").strip()
        if brand:
            cpu["model"] = _field(brand, "sysctl")
        for key, dest in (("hw.physicalcpu", "physical_cores"),
                          ("hw.logicalcpu", "logical_cores"),
                          ("hw.perflevel0.physicalcpu", "perf_cores"),
                          ("hw.perflevel1.physicalcpu", "eff_cores")):
            val = _int((_run(["sysctl", "-n", key]) or "").strip())
            if val:
                cpu[dest] = val
        memsize = _int((_run(["sysctl", "-n", "hw.memsize"]) or "").strip())
        ram["total_bytes"] = ram["total_bytes"] or memsize
        if ram["available_bytes"] is None:
            ram["available_bytes"] = parse_vm_stat(_run(["vm_stat"]) or "")
        if platform.machine() == "arm64":
            cpu["features"] = ["neon"]
    elif os_name == "windows":
        # CIM via PowerShell; never WMI AdapterRAM-style legacy fields.
        out = _run(["powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_Processor | "
                    "Select-Object Name,NumberOfCores,NumberOfLogicalProcessors "
                    "| ConvertTo-Json"], timeout=8.0)
        try:
            data = json.loads(out) if out else None
            row = data[0] if isinstance(data, list) and data else data
            if isinstance(row, dict):
                if row.get("Name"):
                    cpu["model"] = _field(str(row["Name"]).strip(), "cim")
                cpu["physical_cores"] = cpu["physical_cores"] or _int(row.get("NumberOfCores"))
                cpu["logical_cores"] = _int(row.get("NumberOfLogicalProcessors")) \
                    or cpu["logical_cores"]
        except (ValueError, TypeError):
            pass
        if cpu["model"]["value"] is None:
            ident = os.environ.get("PROCESSOR_IDENTIFIER") or platform.processor()
            if ident:
                cpu["model"] = _field(ident, "environment", "low")
        if ram["total_bytes"] is None:
            ram = _windows_ram() or ram
    if cpu["affinity_cores"] is None:
        cpu["affinity_cores"] = cpu["logical_cores"]
    return cpu, ram


def _windows_ram() -> dict | None:
    try:
        import ctypes

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return {"total_bytes": int(status.ullTotalPhys),
                    "available_bytes": int(status.ullAvailPhys)}
    except Exception:
        pass
    return None


def _probe_nvidia() -> list[dict]:
    # Optional in-process NVML (nvidia-ml-py provides the pynvml module;
    # the deprecated PyPI package of the same name must not be used).
    try:
        import pynvml  # type: ignore
        pynvml.nvmlInit()
        try:
            driver = pynvml.nvmlSystemGetDriverVersion()
            if isinstance(driver, bytes):
                driver = driver.decode(errors="replace")
            gpus = []
            for i in range(pynvml.nvmlDeviceGetCount()):
                handle = pynvml.nvmlDeviceGetHandleByIndex(i)
                name = pynvml.nvmlDeviceGetName(handle)
                if isinstance(name, bytes):
                    name = name.decode(errors="replace")
                mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
                cc = cores = None
                try:
                    major, minor = pynvml.nvmlDeviceGetCudaComputeCapability(handle)
                    cc = f"{major}.{minor}"
                except Exception:
                    pass
                try:
                    cores = pynvml.nvmlDeviceGetNumGpuCores(handle) or None
                except Exception:
                    cores = None  # NOT_SUPPORTED on many consumer cards
                gpus.append(_gpu_dict(
                    "nvidia", name, "dedicated", int(mem.total),
                    free=int(mem.free), cores=cores, cores_unit="cuda_cores",
                    cores_source="nvml", compute_capability=cc,
                    driver_version=str(driver)))
            if gpus:
                return gpus
        finally:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass
    except Exception:
        pass
    out = _run(["nvidia-smi",
                "--query-gpu=name,memory.total,memory.free,memory.used,"
                "compute_cap,driver_version",
                "--format=csv,noheader,nounits"], timeout=6.0)
    if out:
        gpus = parse_nvidia_smi_csv(out)
        # Backend selection (installer) needs the driver's CUDA version;
        # only the plain nvidia-smi header reports it ("CUDA Version: X").
        header = _run(["nvidia-smi"], timeout=6.0) or ""
        m = re.search(r"CUDA Version:\s*([0-9]+\.[0-9]+)", header)
        if m:
            for g in gpus:
                g["cuda_version"] = m.group(1)
        return gpus
    # Older drivers may not support compute_cap in the query; retry minimal.
    out = _run(["nvidia-smi", "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits"], timeout=6.0)
    return parse_nvidia_smi_csv(out) if out else []


def _probe_amd_linux(ram_total: int | None) -> list[dict]:
    out = _run(["amd-smi", "static", "--json"], timeout=6.0) or \
        _run(["amd-smi", "list", "--json"], timeout=6.0)
    if out:
        gpus = parse_amd_smi_json(out)
        if gpus and any(g["memory"]["total_bytes"] for g in gpus):
            return gpus
    cards = []
    drm = Path("/sys/class/drm")
    try:
        entries = sorted(drm.glob("card[0-9]*"))
    except OSError:
        entries = []
    for card in entries:
        device = card / "device"
        vendor = (_read(device / "vendor") or "").strip().lower()
        if vendor != "0x1002":
            continue
        values = {}
        for fname in ("mem_info_vram_total", "mem_info_vram_used",
                      "mem_info_gtt_total", "mem_info_gtt_used", "product_name"):
            values[fname] = (_read(device / fname) or "").strip() or None
        cards.append(values)
    return parse_amd_sysfs(cards, ram_total=ram_total)


def _probe_intel() -> list[dict]:
    out = _run(["xpu-smi", "discovery", "-j"], timeout=6.0)
    return parse_xpu_smi_json(out) if out else []


def _probe_apple(ram_total: int | None) -> list[dict]:
    brand = (_run(["sysctl", "-n", "machdep.cpu.brand_string"]) or "").strip()
    chip = re.sub(r"^Apple\s+", "", brand) or None
    cores = None
    mem = ram_total
    # system_profiler is slow (seconds); one call, result is cached by caller.
    out = _run(["system_profiler", "-json", "SPDisplaysDataType",
                "SPHardwareDataType"], timeout=15.0)
    if out:
        parsed = parse_system_profiler_json(out)
        chip = parsed["chip"] or chip
        cores = parsed["gpu_cores"]
        mem = mem or parsed["memory_bytes"]
    if not chip:
        return []
    usable = None
    ioreg = _run(["ioreg", "-r", "-d", "1", "-c", "IOAccelerator"],
                 timeout=6.0) or ""
    usable = parse_ioreg_working_set(ioreg)
    notes = []
    if usable is None and mem:
        usable = int(mem * 0.75)
        notes.append("Metal working-set ceiling not queried; usable assumed "
                     "~75% of unified memory.")
    return [_gpu_dict("apple", chip, "unified", mem, usable=usable,
                      cores=cores, cores_unit="gpu_cores",
                      cores_source="system_profiler", notes=notes)]


def _probe_windows_dxgi(ram_total: int | None) -> list[dict]:
    """DXGI adapter enumeration via ctypes (Windows only, guarded).

    Uses IDXGIFactory1::EnumAdapters1 + IDXGIAdapter1::GetDesc1, which
    report dedicated/shared memory honestly.  WMI ``AdapterRAM`` is never
    used (uint32, silently caps ~4GB).  Untested on real Windows hardware
    in this build environment -- every step is guarded and failure simply
    yields no GPUs.  CIM (Win32_VideoController) is deliberately not a
    fallback for memory sizes for the same AdapterRAM reason; it could
    name adapters only, which DXGI already does better.
    """
    if platform.system() != "Windows":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD),
                        ("Data4", ctypes.c_ubyte * 8)]

        def guid(text: str) -> GUID:
            parts = text.strip("{}").split("-")
            g = GUID()
            g.Data1 = int(parts[0], 16)
            g.Data2 = int(parts[1], 16)
            g.Data3 = int(parts[2], 16)
            raw = bytes.fromhex(parts[3] + parts[4])
            for i, b in enumerate(raw):
                g.Data4[i] = b
            return g

        class AdapterDesc1(ctypes.Structure):
            _fields_ = [("Description", wintypes.WCHAR * 128),
                        ("VendorId", wintypes.UINT),
                        ("DeviceId", wintypes.UINT),
                        ("SubSysId", wintypes.UINT),
                        ("Revision", wintypes.UINT),
                        ("DedicatedVideoMemory", ctypes.c_size_t),
                        ("DedicatedSystemMemory", ctypes.c_size_t),
                        ("SharedSystemMemory", ctypes.c_size_t),
                        ("AdapterLuidLow", wintypes.DWORD),
                        ("AdapterLuidHigh", wintypes.LONG),
                        ("Flags", wintypes.UINT)]

        dxgi = ctypes.windll.dxgi  # type: ignore[attr-defined]
        factory = ctypes.c_void_p()
        iid_factory1 = guid("{770aae78-f26f-4dba-a829-253c83d1b387}")
        hr = dxgi.CreateDXGIFactory1(ctypes.byref(iid_factory1),
                                     ctypes.byref(factory))
        if hr != 0 or not factory:
            return []

        def vtable(obj, index, restype, argtypes):
            vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p)).contents
            fn_ptr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
            proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)  # type: ignore[attr-defined]
            return proto(fn_ptr)

        vendor_map = {0x10DE: "nvidia", 0x1002: "amd", 0x8086: "intel"}
        gpus = []
        try:
            # IDXGIFactory1::EnumAdapters1 is vtable index 12.
            enum_adapters = vtable(factory, 12, ctypes.c_long,
                                   [wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)])
            index = 0
            while index < 16:
                adapter = ctypes.c_void_p()
                if enum_adapters(factory, index, ctypes.byref(adapter)) != 0:
                    break
                index += 1
                try:
                    # IDXGIAdapter1::GetDesc1 is vtable index 10.
                    get_desc = vtable(adapter, 10, ctypes.c_long,
                                      [ctypes.POINTER(AdapterDesc1)])
                    desc = AdapterDesc1()
                    if get_desc(adapter, ctypes.byref(desc)) != 0:
                        continue
                    if desc.Flags & 0x2:  # DXGI_ADAPTER_FLAG_SOFTWARE
                        continue
                    dedicated = int(desc.DedicatedVideoMemory)
                    shared = int(desc.SharedSystemMemory)
                    vendor = vendor_map.get(desc.VendorId, "unknown")
                    if dedicated < GIB and shared > dedicated * 2:
                        kind, total = "shared", shared
                        usable = int(min(shared, (ram_total or shared) * 0.75)) \
                            if ram_total else int(shared * 0.75)
                    else:
                        kind, total, usable = "dedicated", dedicated or None, dedicated or None
                    gpus.append(_gpu_dict(
                        vendor, desc.Description.strip() or None, kind, total,
                        usable=usable, cores_source="dxgi",
                        notes=["Detected via DXGI; free VRAM not queried."]))
                finally:
                    release = vtable(adapter, 2, wintypes.ULONG, [])
                    release(adapter)
        finally:
            release = vtable(factory, 2, wintypes.ULONG, [])
            release(factory)
        return gpus
    except Exception:
        return []


def _probe_pci_linux() -> list[dict]:
    """Last-resort naming of GPUs from sysfs PCI vendor/class IDs."""
    vendor_map = {"0x10de": "nvidia", "0x1002": "amd", "0x8086": "intel"}
    gpus = []
    base = Path("/sys/bus/pci/devices")
    try:
        devices = sorted(base.iterdir())
    except OSError:
        return []
    for dev in devices:
        klass = (_read(dev / "class") or "").strip().lower()
        if not klass.startswith("0x0300") and not klass.startswith("0x0302"):
            continue  # VGA / 3D controller only
        vendor = vendor_map.get((_read(dev / "vendor") or "").strip().lower(),
                                "unknown")
        gpus.append(_gpu_dict(
            vendor, f"{vendor} GPU (PCI {dev.name})", "dedicated", None,
            usable_for_compute=False,
            notes=["Named from PCI IDs only; memory/bandwidth unknown, "
                   "driver stack may be missing."]))
    return gpus


def _probe_existing_runtimes(timeout: float = 0.35) -> list[dict]:
    """Detect-and-connect probes.  Proxy env is explicitly disabled
    (trust_env=False equivalent): loopback must never go via HTTP_PROXY."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    targets = [("ollama", "http://127.0.0.1:11434", "/api/tags"),
               ("lm_studio", "http://127.0.0.1:1234", "/v1/models")]
    out = []
    for kind, url, path in targets:
        reachable = False
        try:
            req = urllib.request.Request(url + path,
                                         headers={"Accept": "application/json"})
            with opener.open(req, timeout=timeout) as resp:
                reachable = 200 <= resp.status < 500
        except Exception:
            reachable = False
        out.append({"kind": kind, "url": url, "reachable": reachable})
    return out


_RUNTIME_BINARIES = (("llama_server", ("llama-server",)),
                     ("ollama", ("ollama",)),
                     ("lm_studio", ("lms", "lm-studio")))


def _probe_runtime_binaries() -> list[dict]:
    """Installed runtime binaries on PATH (running or not)."""
    found = []
    for kind, names in _RUNTIME_BINARIES:
        for name in names:
            path = shutil.which(name)
            if path:
                found.append({"kind": kind, "binary": name, "path": path})
                break
    return found


def _os_name() -> str:
    system = platform.system()
    return {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}.get(
        system, system.lower() or "unknown")


def _arch() -> str:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return machine or "unknown"


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------

def detect_hardware(data_dir=None, refresh: bool = False) -> dict:
    """Detect the inference host's hardware (plan §5.1 profile).

    ``data_dir`` (str/Path, optional): when given, the profile is cached at
    ``<data_dir>/local_data/hardware_cache.json`` with a 1h TTL and disk
    free space is measured on that volume.  ``refresh=True`` bypasses and
    rewrites the cache.
    """
    cache_path = None
    if data_dir:
        cache_path = Path(data_dir) / "local_data" / "hardware_cache.json"
        if not refresh:
            cached = _read_cache(cache_path)
            if cached is not None:
                return cached
    os_name = _os_name()
    cpu, ram = _probe_cpu_ram(os_name)
    gpus: list[dict] = []
    if os_name == "macos" and _arch() == "arm64":
        gpus = _probe_apple(ram.get("total_bytes"))
    else:
        gpus.extend(_probe_nvidia())
        if os_name == "linux":
            if not any(g["vendor"] == "amd" for g in gpus):
                gpus.extend(_probe_amd_linux(ram.get("total_bytes")))
            if not any(g["vendor"] == "intel" for g in gpus):
                gpus.extend(_probe_intel())
            if not gpus:
                gpus = _probe_pci_linux()
        elif os_name == "windows":
            seen = {_norm_name(g["name"]) for g in gpus}
            for gpu in _probe_windows_dxgi(ram.get("total_bytes")):
                if _norm_name(gpu["name"]) not in seen:
                    gpus.append(gpu)
        elif os_name == "macos":  # Intel Mac: CPU-only for our purposes
            gpus = []
    disk_free = None
    try:
        target = Path(data_dir) if data_dir else Path.home()
        while not target.exists() and target.parent != target:
            target = target.parent
        disk_free = shutil.disk_usage(str(target)).free
    except OSError:
        disk_free = None
    cuda_version = next((g.get("cuda_version") for g in gpus
                         if isinstance(g, dict) and g.get("cuda_version")),
                        None)
    rocm_present = bool(
        any(isinstance(g, dict) and g.get("vendor") == "amd" for g in gpus)
        and (Path("/opt/rocm").is_dir() or shutil.which("rocminfo")
             or shutil.which("amd-smi")))
    profile = {
        "cuda_version": cuda_version,
        "rocm_present": rocm_present,
        "detected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host": {"os": os_name, "arch": _arch(),
                 "hostname": socket.gethostname() or None,
                 "container": detect_container()},
        "cpu": cpu,
        "ram": ram,
        "gpus": gpus,
        "disk": {"data_dir_free_bytes": disk_free},
        "existing_runtimes": _probe_existing_runtimes(),
        "runtime_binaries": _probe_runtime_binaries(),
    }
    if cache_path is not None:
        _write_cache(cache_path, profile)
    return profile


def _read_cache(path: Path) -> dict | None:
    try:
        if time.time() - path.stat().st_mtime > CACHE_TTL_SECONDS:
            return None
        data = json.loads(path.read_text())
        if isinstance(data, dict) and "host" in data and "gpus" in data:
            return data
    except (OSError, ValueError):
        return None
    return None


def _write_cache(path: Path, profile: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(profile))
        os.replace(tmp, path)
    except OSError:
        pass


def _gib(n) -> str:
    return f"{n / GIB:.1f} GiB" if isinstance(n, (int, float)) and n else "unknown"


# NVIDIA compute capability -> architecture name (presentation only).
_CUDA_ARCH = {(6, 1): "Pascal", (7, 0): "Volta", (7, 5): "Turing",
              (8, 0): "Ampere", (8, 6): "Ampere", (8, 7): "Ampere",
              (8, 9): "Ada Lovelace", (9, 0): "Hopper",
              (10, 0): "Blackwell", (12, 0): "Blackwell"}


def gpu_arch(gpu: dict) -> str | None:
    """Human architecture label, e.g. "sm_86 Ampere"; None if unknown
    (never guessed from the marketing name alone for AMD/Intel)."""
    gpu = gpu or {}
    vendor = str(gpu.get("vendor") or "").lower()
    if vendor == "nvidia":
        cc = str(gpu.get("compute_capability") or "")
        m = re.fullmatch(r"(\d+)\.(\d+)", cc)
        if m:
            major, minor = int(m.group(1)), int(m.group(2))
            name = _CUDA_ARCH.get((major, minor))
            return f"sm_{major}{minor}" + (f" {name}" if name else "")
        return None
    if vendor == "apple":
        return gpu.get("name")  # the chip name is the architecture
    return None


def accel_backends(profile: dict) -> list[str]:
    """Acceleration backends this host can use, best first, for
    presentation + rating context (installer owns actual selection).
    CPU-only hosts get ["cpu"]; AMD/Intel get vulkan (rocm first when
    the ROCm stack is present); Apple Silicon gets metal."""
    profile = profile or {}
    os_name = str((profile.get("host") or {}).get("os") or "").lower()
    gpus = [g for g in profile.get("gpus") or [] if isinstance(g, dict)
            and g.get("usable_for_compute", True)]
    vendors = {str(g.get("vendor") or "").lower() for g in gpus}
    backends: list[str] = []
    if os_name == "macos" and ("apple" in vendors or not gpus):
        backends.append("metal")
    if "nvidia" in vendors:
        cuda = profile.get("cuda_version") or next(
            (g.get("cuda_version") for g in gpus if g.get("cuda_version")),
            None)
        backends.append(f"cuda {cuda}" if cuda else "cuda")
    if "amd" in vendors and profile.get("rocm_present"):
        backends.append("rocm")
    if vendors & {"nvidia", "amd", "intel"}:
        backends.append("vulkan")
    backends.append("cpu")
    return list(dict.fromkeys(backends))


def summarize(profile: dict) -> list[str]:
    """Human lines for the picker: host OS/arch, GPU + arch + VRAM +
    bandwidth~, accel backends, CPU model/cores/threads, RAM total/
    available, disk free, existing runtimes (running + installed)."""
    profile = profile or {}
    lines: list[str] = []
    host = profile.get("host") or {}
    if host.get("hostname") or host.get("os"):
        lines.append("Host: " + (f"{host['hostname']} " if host.get("hostname")
                                 else "")
                     + f"({host.get('os', 'unknown')}/"
                       f"{host.get('arch', 'unknown')}"
                     + (", container" if host.get("container") else "") + ")")
    backends = accel_backends(profile)
    gpus = profile.get("gpus") or []
    cpu = profile.get("cpu") or {}
    if not gpus:
        feats = [f.upper() for f in cpu.get("features") or []]
        lines.append("GPU: none detected (CPU-only"
                     + (f", {', '.join(feats)}" if feats else "") + ")")
    for gpu in gpus:
        mem = gpu.get("memory") or {}
        kind = mem.get("kind") or "dedicated"
        pool = {"unified": "unified memory", "shared": "shared memory"}.get(
            kind, "VRAM")
        bw = gpu.get("bandwidth_gbs") or {}
        bw_text = ""
        if isinstance(bw, dict) and bw.get("value"):
            label = "lookup" if bw.get("source") == "lookup_table" else "est."
            bw_text = f", ~{bw['value']:g} GB/s ({label})"
        elif isinstance(bw, (int, float)) and bw:
            bw_text = f", ~{bw:g} GB/s"
        cores = (gpu.get("cores") or {}).get("value")
        unit = (gpu.get("cores") or {}).get("unit")
        cores_text = f", {cores} {unit or 'cores'}" if cores else ""
        arch = gpu_arch(gpu)
        arch_text = f", {arch}" if arch and arch != gpu.get("name") else ""
        free_text = (f", {_gib(mem['free_bytes'])} free"
                     if mem.get("free_bytes") else "")
        vendor = str(gpu.get("vendor") or "").lower()
        vendor_text = f"{vendor} " if vendor and vendor != "unknown" and \
            vendor not in str(gpu.get("name") or "").lower() else ""
        lines.append(f"GPU: {vendor_text}{gpu.get('name') or 'unknown'} "
                     f"({_gib(mem.get('total_bytes'))} {pool}{free_text}"
                     f"{arch_text}{bw_text}{cores_text})")
        for note in gpu.get("notes") or []:
            lines.append(f"  note: {note}")
    lines.append(f"Acceleration: {', '.join(backends)}")
    ram = profile.get("ram") or {}
    if ram.get("total_bytes"):
        lines.append(f"RAM: {_gib(ram['total_bytes'])}"
                     + (f" ({_gib(ram['available_bytes'])} available)"
                        if ram.get("available_bytes") else ""))
    model = cpu.get("model")
    model_text = model.get("value") if isinstance(model, dict) else model
    cores_bits = []
    if cpu.get("physical_cores"):
        cores_bits.append(f"{cpu['physical_cores']} physical cores")
    if cpu.get("logical_cores"):
        cores_bits.append(f"{cpu['logical_cores']} threads")
    if cpu.get("perf_cores") is not None or cpu.get("eff_cores") is not None:
        cores_bits.append(f"{cpu.get('perf_cores') or 0}P+"
                          f"{cpu.get('eff_cores') or 0}E")
    feats = [f.upper() for f in cpu.get("features") or []]
    lines.append(f"CPU: {model_text or 'unknown'}"
                 + (f" ({', '.join(cores_bits)})" if cores_bits else "")
                 + (f" [{', '.join(feats)}]" if feats else ""))
    disk = (profile.get("disk") or {}).get("data_dir_free_bytes")
    if disk:
        lines.append(f"Disk free: {_gib(disk)}")
    seen_kinds = set()
    for rt in profile.get("existing_runtimes") or []:
        if rt.get("reachable"):
            seen_kinds.add(rt.get("kind"))
            lines.append(f"Existing runtime: {rt.get('kind')} at "
                         f"{rt.get('url')} (running)")
    for binary in profile.get("runtime_binaries") or []:
        if binary.get("kind") not in seen_kinds:
            lines.append(f"Existing runtime: {binary.get('kind')} "
                         f"installed ({binary.get('path')})")
    return lines
