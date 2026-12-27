"""Downloader/installer for managed llama.cpp runtime + GGUF models (plan §4.4).

Pinned manifest only (runtime_manifest.json, exact bNNNNN, never
releases/latest). Downloads are resumable (Range), checksum/size verified
when the catalogue/manifest carries them (mismatch = delete + error, never
run), extraction is path-traversal-proof, and long work is tracked as jobs
in installed.json (queued->downloading->verifying->installing->loading->
ready|error|cancelled).
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import uuid
import zipfile
from pathlib import Path

MANIFEST_PATH = Path(__file__).with_name("runtime_manifest.json")
JOB_STATES = ("queued", "downloading", "verifying", "installing",
              "loading", "ready", "error", "cancelled")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class InstallError(RuntimeError):
    pass


class Cancelled(InstallError):
    pass


def safe_id(value: str, what: str = "id") -> str:
    """Reject path traversal / separators in catalogue & preset ids."""
    v = str(value or "")
    if not _SAFE_ID.match(v) or ".." in v:
        raise InstallError(f"unsafe {what}: {value!r}")
    return v


def load_manifest(path: Path | None = None) -> dict:
    return json.loads((path or MANIFEST_PATH).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Backend selection
# --------------------------------------------------------------------------

def _norm_os(hw: dict) -> str:
    raw = str((hw.get("host") or {}).get("os") or hw.get("os")
              or platform.system()).lower()
    return {"darwin": "macos", "win32": "windows"}.get(raw, raw)


def _norm_arch(hw: dict) -> str:
    raw = str((hw.get("host") or {}).get("arch") or hw.get("arch")
              or platform.machine()).lower()
    return {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(raw, raw)


def backend_candidates(hardware: dict | None) -> list[str]:
    """Ordered backend preference for this hardware (fallback chain)."""
    hw = hardware or {}
    os_name, arch = _norm_os(hw), _norm_arch(hw)
    gpus = hw.get("gpus") or []
    vendors = {str(g.get("vendor", "")).lower() for g in gpus if isinstance(g, dict)}
    if os_name == "macos":
        return ["metal"]
    chain: list[str] = []
    if "nvidia" in vendors:
        # CUDA 13.x if driver supports it, else 12.x (plan §4.4).
        cuda = hw.get("cuda_version") or next(
            (g.get("cuda_version") for g in gpus if isinstance(g, dict)
             and g.get("cuda_version")), None)
        major = None
        if cuda:
            try:
                major = int(str(cuda).split(".")[0])
            except ValueError:
                major = None
        # major None = unknown (hardware probe could not read it):
        # try newest first, smoke-test fallback catches a too-old driver.
        # major <12: no CUDA asset will run; Vulkan/CPU only.
        if major is not None and major < 12:
            pass
        elif os_name == "windows":
            chain += ["cuda12.4"] if major == 12 else ["cuda13.5", "cuda12.4"]
        elif arch == "arm64":
            chain += ["cuda13.5"] if major != 12 else []
        else:
            chain += ["cuda12.8"] if major == 12 else ["cuda13.5", "cuda12.8"]
    if "amd" in vendors and arch == "x64":
        if hw.get("rocm_present") or os_name == "windows":
            chain.append("rocm10.0")
    if vendors & {"nvidia", "amd", "intel"}:
        chain.append("vulkan")
    chain.append("cpu")
    # de-dupe, keep order
    return list(dict.fromkeys(chain))


def select_backend(hardware: dict | None = None,
                   manifest: dict | None = None,
                   backend: str | None = None) -> dict:
    """Pick the manifest asset for this hardware. Returns asset dict +
    version + fallback chain (asset dicts) for smoke-test fallback.

    ``backend`` (user's advanced choice: cpu/vulkan/cuda/metal/rocm or an
    exact asset backend like cuda12.8) is tried first when an asset
    exists for this os/arch; the hardware chain remains the fallback.
    An explicitly requested backend with no asset is an error, not a
    silent substitution."""
    manifest = manifest or load_manifest()
    hw = hardware or {}
    os_name, arch = _norm_os(hw), _norm_arch(hw)
    by_key = {(a["os"], a["arch"], a["backend"]): a for a in manifest["assets"]}
    candidates = backend_candidates(hw)
    if backend and backend != "auto":
        wanted = [b for (o, a, b) in by_key
                  if o == os_name and a == arch
                  and (b == backend or b.startswith(backend))]
        if not wanted:
            raise InstallError(
                f"no llama.cpp {backend} asset for {os_name}/{arch} "
                f"in pinned manifest {manifest.get('version')}")
        # Exact match first, then variants in hardware-chain order
        # (driver-appropriate CUDA first), then the rest of the chain.
        wanted.sort(key=lambda b: (b != backend,
                                   candidates.index(b)
                                   if b in candidates else len(candidates),
                                   b))
        candidates = wanted + [c for c in candidates if c not in wanted]
    chain = []
    for backend in candidates:
        asset = by_key.get((os_name, arch, backend))
        if asset:
            chain.append({**asset, "version": manifest["version"]})
    if not chain:
        raise InstallError(f"no llama.cpp asset for {os_name}/{arch}")
    return {**chain[0], "fallbacks": chain[1:]}


# --------------------------------------------------------------------------
# Jobs (persisted in installed.json)
# --------------------------------------------------------------------------

def registry_path(data_dir: Path) -> Path:
    return Path(data_dir) / "local_data" / "installed.json"


def load_registry(data_dir: Path) -> dict:
    p = registry_path(data_dir)
    if p.exists():
        try:
            reg = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(reg, dict):
                reg.setdefault("schema_version", 1)
                reg.setdefault("runtime", None)
                reg.setdefault("models", [])
                reg.setdefault("jobs", [])
                return reg
        except (json.JSONDecodeError, OSError):
            pass
    return {"schema_version": 1, "runtime": None, "models": [], "jobs": []}


def save_registry(data_dir: Path, reg: dict) -> None:
    p = registry_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(reg, indent=2), encoding="utf-8")
    tmp.replace(p)


class Job:
    """One persisted job; state machine enforced on transition."""

    def __init__(self, data_dir: Path, kind: str, job_id: str | None = None):
        self.data_dir = Path(data_dir)
        self.id = job_id or uuid.uuid4().hex[:12]
        reg = load_registry(self.data_dir)
        reg["jobs"] = [j for j in reg["jobs"] if j.get("id") != self.id]
        self.record = {"id": self.id, "kind": kind, "state": "queued",
                       "progress": 0.0, "created_at": int(time.time()),
                       "error": None}
        reg["jobs"].append(self.record)
        save_registry(self.data_dir, reg)

    def update(self, state: str | None = None, progress: float | None = None,
               error: str | None = None, **extra) -> dict:
        if state is not None:
            if state not in JOB_STATES:
                raise InstallError(f"bad job state {state!r}")
            cur = self.record["state"]
            if cur in ("ready", "error", "cancelled") and state != cur:
                raise InstallError(f"job {self.id} already {cur}")
            self.record["state"] = state
        if progress is not None:
            self.record["progress"] = max(0.0, min(1.0, float(progress)))
        if error is not None:
            self.record["error"] = error
        self.record.update(extra)
        reg = load_registry(self.data_dir)
        reg["jobs"] = [self.record if j.get("id") == self.id else j
                       for j in reg["jobs"]]
        if not any(j.get("id") == self.id for j in reg["jobs"]):
            reg["jobs"].append(self.record)
        save_registry(self.data_dir, reg)
        return dict(self.record)


# --------------------------------------------------------------------------
# Download primitives (urllib; no new deps)
# --------------------------------------------------------------------------

class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirect downgrade: initial URL is HTTPS-checked, but a
    30x to plain HTTP (or file://) must not silently follow."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise InstallError(f"refusing non-HTTPS redirect: {newurl}")
        new_req = super().redirect_request(req, fp, code, msg, headers,
                                           newurl)
        # urllib forwards Authorization across hosts: an HF resolve
        # redirect to a CDN (or a hostile 30x) must not carry the token.
        if new_req is not None and urllib.parse.urlparse(
                newurl).hostname != urllib.parse.urlparse(
                req.full_url).hostname:
            new_req.remove_header("Authorization")
        return new_req


def _opener():
    # Downloads are public HTTPS only (enforced in download_file), so
    # honour the environment proxy — some hosts (CI/VM egress) can only
    # reach GitHub/HF through it. Loopback inference traffic never uses
    # this opener (probes/benchmark/runtime use ProxyHandler({})).
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(), _HttpsOnlyRedirect())


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# Hard cap when no expected size is known (runtime archives): a hostile
# or broken endpoint must not fill the disk. Largest legit asset
# (CUDA + cudart sidecar) is well under this. Model downloads pass an
# explicit max_bytes (known size, or free-disk bound) instead.
MAX_DOWNLOAD_BYTES = 4 * 1024 ** 3


def format_bytes(n) -> str:
    if n is None:
        return "unknown size"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


class ProgressTracker:
    """Download progress with smoothed speed + ETA.

    ``update(done, total)`` -> event dict {state, fraction, done_bytes,
    total_bytes, speed_bps, eta_seconds, elapsed_seconds}.  Speed is an
    EMA over recent chunks so the ETA does not whipsaw; resumed bytes
    count toward done/total but not toward speed.
    """

    def __init__(self, total_bytes: int | None = None, clock=time.monotonic):
        self.total = total_bytes
        self._clock = clock
        self._start = clock()
        self._last_t = self._start
        self._last_done = None
        self._speed = None

    def update(self, done: int, total: int | None = None) -> dict:
        if total:
            self.total = total
        now = self._clock()
        if self._last_done is not None and done < self._last_done:
            self._speed = None  # restarted (Range ignored): stale speed
        elif self._last_done is not None and done > self._last_done \
                and now > self._last_t:
            inst = (done - self._last_done) / (now - self._last_t)
            self._speed = inst if self._speed is None \
                else 0.7 * self._speed + 0.3 * inst
        self._last_done, self._last_t = done, now
        eta = None
        if self.total and self._speed:
            eta = max(0.0, (self.total - done) / self._speed)
        # Unknown total: fraction stays 0.0 for float-expecting
        # consumers (dashboard job progress), but total_bytes=None +
        # fraction_known=False tell renderers not to show a %/ETA —
        # those would be fabricated.
        return {"state": "downloading",
                "fraction": min(1.0, done / self.total) if self.total
                else 0.0,
                "fraction_known": bool(self.total),
                "done_bytes": done, "total_bytes": self.total,
                "speed_bps": self._speed, "eta_seconds": eta,
                "elapsed_seconds": now - self._start}


def format_progress(event: dict, label: str = "") -> str:
    """One-line progress: ``file.gguf 42%  1.2 GB/2.9 GB  18.0 MB/s ETA 1:35``."""
    done, total = event.get("done_bytes"), event.get("total_bytes")
    parts = []
    if label:
        parts.append(label)
    if total:
        parts.append(f"{100 * (done or 0) / total:.0f}%")
        parts.append(f"{format_bytes(done)}/{format_bytes(total)}")
    elif done is not None:
        parts.append(format_bytes(done))
    if event.get("speed_bps"):
        parts.append(f"{format_bytes(event['speed_bps'])}/s")
    if event.get("eta_seconds") is not None:
        eta = int(round(event["eta_seconds"]))
        parts.append(f"ETA {eta // 60}:{eta % 60:02d}")
    return "  ".join(parts)


_LOOPBACK_HTTP = re.compile(r"^http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/|$)")


def download_file(url: str, dest: Path, *, expected_sha256: str | None = None,
                  expected_size: int | None = None, progress_cb=None,
                  cancel_event: threading.Event | None = None,
                  headers: dict | None = None, opener=None,
                  max_bytes: int | None = None) -> Path:
    """Resumable HTTPS download to dest (via dest.part), verified.

    Checksum/size mismatch deletes the partial and raises — never leaves a
    bad file where a loader could pick it up.  Cancellation keeps the
    ``.part`` file so a later call resumes with a Range request.
    Plain HTTP is refused except on loopback (local mirror / tests).
    """
    if not url.startswith("https://") and not _LOOPBACK_HTTP.match(url):
        raise InstallError(f"refusing non-HTTPS download: {url}")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if dest.exists() and expected_sha256 \
            and sha256_file(dest) == expected_sha256.lower():
        if progress_cb:
            size = dest.stat().st_size
            progress_cb(1.0, size, size)
        return dest
    if dest.exists() and not expected_sha256 and expected_size \
            and dest.stat().st_size == expected_size:
        if progress_cb:
            progress_cb(1.0, expected_size, expected_size)
        return dest  # already complete at the known size (reinstall)
    existing = part.stat().st_size if part.exists() else 0
    if expected_size and existing > expected_size:
        part.unlink()
        existing = 0
    req_headers = dict(headers or {})
    if existing:
        req_headers["Range"] = f"bytes={existing}-"
    req = urllib.request.Request(url, headers=req_headers)
    open_fn = (opener or _opener()).open
    try:
        resp = open_fn(req, timeout=60)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and existing:  # range past EOF: restart clean
            part.unlink(missing_ok=True)
            return download_file(url, dest, expected_sha256=expected_sha256,
                                 expected_size=expected_size,
                                 progress_cb=progress_cb,
                                 cancel_event=cancel_event, headers=headers,
                                 opener=opener, max_bytes=max_bytes)
        hint = (" (gated model? accept the licence / set a Hugging Face "
                "token)" if exc.code in (401, 403) else "")
        raise InstallError(f"download failed HTTP {exc.code} for "
                           f"{dest.name}: {url}{hint}") from exc
    except urllib.error.URLError as exc:
        raise InstallError(f"download failed for {dest.name}: "
                           f"{exc.reason} ({url})") from exc
    status = getattr(resp, "status", 200)
    append = bool(existing and status == 206)
    if existing and not append:
        existing = 0  # server ignored Range; start over
    total = expected_size
    length = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
    if total is None and length:
        total = int(length) + (existing if append else 0)
    done = existing if append else 0
    if progress_cb:
        # First frame immediately: resumed bytes + the real total from
        # Content-Length/expected size (None = unknown, honestly).
        progress_cb(done / total if total else 0.0, done, total)
    with open(part, "ab" if append else "wb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise Cancelled(f"download cancelled: {dest.name}")
            chunk = resp.read(1 << 18)  # 256 KiB: responsive cancel/progress
            if not chunk:
                break
            done += len(chunk)
            cap = expected_size if expected_size is not None \
                else (max_bytes if max_bytes is not None
                      else MAX_DOWNLOAD_BYTES)
            if done > cap:
                fh.close()
                part.unlink(missing_ok=True)
                raise InstallError(
                    f"download exceeds size cap for {dest.name}: "
                    f">{cap} bytes (disk-fill guard)")
            fh.write(chunk)
            if progress_cb:
                progress_cb(done / total if total else 0.0, done, total)
    if progress_cb:
        # Stream ended: unknown total is now known (= done), so the
        # final frame is an honest 100%, not a fabricated one.
        progress_cb(done / total if total else (1.0 if done else 0.0),
                    done, total or done)
    if expected_size is not None and done != expected_size:
        part.unlink(missing_ok=True)
        raise InstallError(
            f"size mismatch for {dest.name}: got {done}, want {expected_size}")
    if expected_sha256:
        actual = sha256_file(part)
        if actual != expected_sha256.lower():
            part.unlink(missing_ok=True)
            raise InstallError(f"sha256 mismatch for {dest.name}")
    part.replace(dest)
    return dest


def disk_precheck(dest_dir: Path, needed_bytes: int, headroom: float = 1.1) -> None:
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(dest_dir).free
    if needed_bytes and free < needed_bytes * headroom:
        raise InstallError(
            f"not enough disk space: need {format_bytes(needed_bytes)} "
            f"(+10% headroom), only {format_bytes(free)} free in "
            f"{dest_dir} — free space or pick a smaller quant")


MAX_EXTRACT_BYTES = 8 * 1024 ** 3
MAX_EXTRACT_ENTRIES = 20000


def extract_safely(archive: Path, dest_dir: Path) -> list[Path]:
    """Extract tar/zip refusing absolute paths, .., links escaping dest,
    and decompression bombs (entry-count + total-bytes caps).

    Links are materialised as copies of their final target, resolved in
    a second pass: llama.cpp archives ship versioned .so symlink chains
    (libmtmd.so -> libmtmd.so.1 -> libmtmd.so.1.1.1) in arbitrary order,
    and dropping one breaks the loader (audit E2E finding). A link whose
    target never materialises is an error, not a silent skip."""
    archive, dest_dir = Path(archive), Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    out: list[Path] = []

    def target(name: str) -> Path:
        p = (root / name).resolve()
        if p != root and root not in p.parents:
            raise InstallError(f"archive entry escapes destination: {name!r}")
        return p

    total_written = 0

    def _account(n: int) -> None:
        nonlocal total_written
        total_written += n
        if total_written > MAX_EXTRACT_BYTES:
            raise InstallError("archive expands beyond size cap "
                               "(decompression-bomb guard)")

    def _write_stream(src, p: Path) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_symlink():
            p.unlink()  # never write through a pre-existing link
        with open(p, "wb") as fh:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                _account(len(chunk))
                fh.write(chunk)
        out.append(p)

    def _materialise_links(links: list[tuple[Path, Path, str]]) -> None:
        """links: (dest_path, resolved_target, display_name). Iterate
        until chains resolve; copy the final regular file."""
        pending = list(links)
        while pending:
            progressed = False
            for dest, tgt, name in list(pending):
                if root not in tgt.parents and tgt != root:
                    raise InstallError(
                        f"archive link escapes destination: {name!r}")
                if tgt.is_file() and not tgt.is_symlink():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.is_symlink() or dest.exists():
                        dest.unlink()
                    _account(tgt.stat().st_size)
                    shutil.copyfile(tgt, dest)
                    out.append(dest)
                    pending.remove((dest, tgt, name))
                    progressed = True
            if not progressed:
                raise InstallError(
                    "archive link target missing: "
                    + ", ".join(n for _, _, n in pending[:5]))

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_EXTRACT_ENTRIES:
                raise InstallError("archive has too many entries")
            links = []
            for info in infos:
                if info.is_dir():
                    continue
                # Unix symlink entries carry the link bit in external_attr;
                # the entry body is the link target path.
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    linkname = zf.read(info).decode("utf-8", "replace")
                    links.append((target(info.filename),
                                  (root / Path(info.filename).parent
                                   / linkname).resolve(),
                                  info.filename))
                    continue
                with zf.open(info) as src:
                    _write_stream(src, target(info.filename))
            _materialise_links(links)
    else:
        with tarfile.open(archive, "r:*") as tf:
            members = tf.getmembers()
            if len(members) > MAX_EXTRACT_ENTRIES:
                raise InstallError("archive has too many entries")
            links = []
            for member in members:
                if member.issym():
                    links.append((target(member.name),
                                  (root / Path(member.name).parent
                                   / member.linkname).resolve(),
                                  member.name))
                    continue
                if member.islnk():
                    # Hardlink linkname is an archive-root-relative path.
                    links.append((target(member.name),
                                  (root / member.linkname).resolve(),
                                  member.name))
                    continue
                if not member.isfile():
                    continue
                src = tf.extractfile(member)
                if src is None:
                    continue
                p = target(member.name)
                with src:
                    _write_stream(src, p)
                if member.mode & 0o111:
                    p.chmod(p.stat().st_mode | 0o111)
            _materialise_links(links)
    return out


def find_binary(root: Path, name: str) -> Path | None:
    for cand in (root / name, root / f"{name}.exe"):
        if cand.is_file():
            return cand
    for cand in sorted(root.rglob(name)) + sorted(root.rglob(f"{name}.exe")):
        if cand.is_file():
            return cand
    return None


def smoke_test(binary: Path, expect_gpu: bool = False, runner=None) -> dict:
    """--version + --list-devices. GPU backend with no GPU listed = fail
    (caller falls back to Vulkan/CPU per plan §4.4)."""
    run = runner or (lambda argv: subprocess.run(
        argv, capture_output=True, text=True, timeout=60, check=False))
    ver = run([str(binary), "--version"])
    if ver.returncode != 0:
        raise InstallError(f"{binary.name} --version failed: "
                           f"{(ver.stderr or ver.stdout or '').strip()[:300]}")
    devices = ""
    try:
        dev = run([str(binary), "--list-devices"])
        devices = (dev.stdout or "") + (dev.stderr or "")
    except Exception:
        devices = ""
    gpu_seen = bool(re.search(r"(CUDA|Vulkan|Metal|ROCm|HIP)\d*\s*:", devices))
    if expect_gpu and not gpu_seen:
        raise InstallError(f"{binary.name} lists no GPU device: {devices.strip()[:300]}")
    return {"version_output": (ver.stdout or ver.stderr or "").strip(),
            "devices": devices.strip(), "gpu_seen": gpu_seen}


# --------------------------------------------------------------------------
# Runtime install
# --------------------------------------------------------------------------

def install_runtime(data_dir: Path, hardware: dict | None = None,
                    progress_cb=None, cancel_event=None,
                    manifest: dict | None = None, opener=None,
                    runner=None, backend: str | None = None) -> dict:
    """Download+extract+smoke the pinned llama.cpp, backend fallback chain.

    Layout: <data_dir>/local_data/runtime/llama.cpp-<version>-<backend>/
    Returns the runtime record persisted into installed.json.
    """
    data_dir = Path(data_dir)
    manifest = manifest or load_manifest()
    selected = select_backend(hardware, manifest, backend=backend)
    chain = [selected, *selected.get("fallbacks", [])]
    job = Job(data_dir, "install_runtime")
    errors: list[str] = []
    try:
        for asset in chain:
            backend = asset["backend"]
            dest = (data_dir / "local_data" / "runtime"
                    / f"llama.cpp-{manifest['version']}-{backend}")
            try:
                # Backend-sized disk gate, per attempt: not enough room
                # for CUDA falls back to Vulkan/CPU instead of hard-fail.
                _need = (2 * 1024 ** 3 if backend.startswith(("cuda", "rocm"))
                         else 256 * 1024 ** 2)
                disk_precheck(dest.parent, _need)
                job.update("downloading", 0.0, backend=backend)
                archives = [asset, *(asset.get("sidecars") or [])]
                observed: dict[str, str] = {}
                # Real bytes/speed/ETA from the stream (manifest has
                # no sizes): per-archive totals are learned from
                # Content-Length; the overall total is claimed only
                # once every archive's total is known.
                tracker = ProgressTracker()
                archive_totals: list[int | None] = \
                    [item.get("size") or item.get("size_bytes")
                     for item in archives]
                done_base = 0
                for i, item in enumerate(archives):
                    dl = dest.parent / "downloads" / item["asset"]

                    def _cb(frac, done, tot, i=i, item=item,
                            base=done_base, backend=backend,
                            archives=archives, tracker=tracker,
                            archive_totals=archive_totals):
                        if tot:
                            archive_totals[i] = tot
                        job.update(progress=(i + frac) / len(archives))
                        if progress_cb:
                            overall = sum(archive_totals) \
                                if all(archive_totals) else None
                            event = tracker.update(base + done, overall)
                            event.update(
                                stage="runtime", backend=backend,
                                file=item["asset"], file_index=i + 1,
                                file_count=len(archives),
                                file_done_bytes=done,
                                file_total_bytes=archive_totals[i],
                                file_fraction=(done / archive_totals[i]
                                               if archive_totals[i]
                                               else None))
                            if not event["fraction_known"]:
                                # Dashboard/job fraction only; renderers
                                # key % off total_bytes, still None.
                                event["fraction"] = \
                                    (i + frac) / len(archives)
                            progress_cb(event)

                    download_file(
                        item["url"], dl,
                        expected_sha256=item.get("sha256"),
                        progress_cb=_cb,
                        cancel_event=cancel_event, opener=opener)
                    # Actual size is the truth once on disk (a
                    # catalogue/manifest size may have been wrong).
                    archive_totals[i] = dl.stat().st_size
                    done_base += dl.stat().st_size
                    observed[item["asset"]] = sha256_file(dl)
                job.update("installing", 0.9)
                if progress_cb:
                    progress_cb({"state": "installing", "stage": "runtime",
                                 "backend": backend,
                                 "detail": "extracting"})
                if dest.exists():
                    shutil.rmtree(dest)
                dest.mkdir(parents=True)
                for item in archives:
                    extract_safely(dest.parent / "downloads" / item["asset"], dest)
                binary = find_binary(dest, "llama-server")
                if binary is None:
                    raise InstallError("llama-server not found in archive")
                if os.name != "nt":
                    binary.chmod(binary.stat().st_mode | 0o111)
                job.update("verifying", 0.95)
                if progress_cb:
                    progress_cb({"state": "verifying", "stage": "runtime",
                                 "backend": backend,
                                 "detail": "smoke-testing llama-server"})
                smoke = smoke_test(binary, expect_gpu=backend != "cpu",
                                   runner=runner)
                record = {"kind": "llama.cpp", "version": manifest["version"],
                          "backend": backend, "path": str(dest),
                          "binary": str(binary), "port": None,
                          "api_key_ref": "api_keys.txt",
                          "observed_sha256": observed, "smoke": smoke,
                          "installed_at": int(time.time())}
                reg = load_registry(data_dir)
                reg["runtime"] = record
                save_registry(data_dir, reg)
                job.update("ready", 1.0)
                if progress_cb:
                    progress_cb({"state": "stage_done", "stage": "runtime",
                                 "backend": backend,
                                 "detail": f"llama.cpp "
                                           f"{manifest['version']} "
                                           f"({backend})"})
                return record
            except Cancelled:
                job.update("cancelled")
                raise
            except Exception as exc:  # try next backend in chain
                if cancel_event is not None and cancel_event.is_set():
                    job.update("cancelled")
                    raise Cancelled("runtime install cancelled") from exc
                errors.append(f"{backend}: {exc}")
                continue
        raise InstallError("all backends failed: " + "; ".join(errors))
    except Cancelled:
        raise
    except Exception as exc:
        job.update("error", error=str(exc))
        raise


# --------------------------------------------------------------------------
# Model download
# --------------------------------------------------------------------------

def _quant_files(entry: dict, quant: str) -> list[dict]:
    """Normalise catalogue entry shapes (Builder A/B) to file list.

    Accepted: entry["quants"][quant] = {files:[{path|filename,sha256,size}],
    repo, revision} | {filename, sha256, size_bytes}; or entry-level
    repo/revision + files. Split GGUF shards = multiple files, all-or-nothing.
    """
    quants = entry.get("quants") or {}
    q = quants.get(quant) if isinstance(quants, dict) else None
    if q is None and isinstance(quants, list):
        q = next((x for x in quants if x.get("quant") == quant
                  or x.get("name") == quant), None)
    if q is None:
        raise InstallError(f"quant {quant!r} not in catalogue entry "
                           f"{entry.get('id') or entry.get('catalogue_id')!r}")
    files = q.get("files") or ([q] if q.get("filename") or q.get("path") else [])
    if not files:
        raise InstallError(f"quant {quant!r} has no files")
    if isinstance(q.get("mmproj"), dict):
        files = [*files, {**q["mmproj"], "_mmproj": True}]
    out = []
    for f in files:
        name = f.get("filename") or f.get("path") or f.get("name")
        if not name:
            raise InstallError("catalogue file without filename")
        # Catalogue shape (Builder B): repo/revision per file; older
        # shapes carry them on quant/entry. Shard filenames may contain
        # subdirs on HF; keep basename locally.
        repo = (f.get("repo") or q.get("repo") or entry.get("repo")
                or entry.get("hf_repo"))
        revision = (f.get("revision") or q.get("revision")
                    or entry.get("revision") or entry.get("hf_revision"))
        if not repo or not revision:
            raise InstallError("catalogue entry missing pinned repo/revision")
        # Fail closed on provenance: repo/revision/filename are
        # interpolated into the download URL, and sha256+size are the
        # integrity gate. A tampered/remote catalogue must not be able
        # to point the installer at arbitrary paths or unverified bytes.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*",
                            str(repo)):
            raise InstallError(f"unsafe catalogue repo: {repo!r}")
        if not re.fullmatch(r"[0-9a-f]{40}", str(revision)):
            raise InstallError(f"catalogue revision not a pinned commit: {revision!r}")
        if ".." in str(name) or str(name).startswith("/") or "\\" in str(name):
            raise InstallError(f"unsafe catalogue filename: {name!r}")
        sha = f.get("sha256")
        size = f.get("size") or f.get("size_bytes")
        if not sha or not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
            raise InstallError(
                f"catalogue file {name!r} has no verified sha256 — "
                "refusing unverified download")
        if not size or int(size) <= 0:
            raise InstallError(f"catalogue file {name!r} has no verified size")
        out.append({"repo": repo, "revision": revision, "filename": name,
                    "local_name": Path(name).name,
                    "sha256": sha, "size": int(size),
                    "mmproj": bool(f.get("_mmproj"))})
    return out


def hf_resolve_url(repo_id: str, revision: str | None,
                   filename: str) -> str:
    rev = urllib.parse.quote(revision or "main", safe="")
    path = "/".join(urllib.parse.quote(part, safe="").replace("..", "%2E%2E")
                    for part in str(filename).split("/"))
    return f"https://huggingface.co/{repo_id}/resolve/{rev}/{path}"


_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _validate_download_file(f: dict, require_verified: bool) -> dict:
    """Normalise+validate one descriptor/catalogue file before download.

    Catalogue files (require_verified) must carry pinned revision +
    sha256 + size — fail closed.  HF/URL descriptor files verify
    checksum/size when known; unknown size is bounded by free disk.
    """
    filename = f.get("filename") or f.get("path") or f.get("name")
    if not filename or ".." in str(filename) \
            or str(filename).startswith("/") or "\\" in str(filename):
        raise InstallError(f"unsafe download filename: {filename!r}")
    repo = f.get("repo_id") or f.get("repo")
    revision = f.get("revision")
    url = f.get("download_url") or f.get("url")
    if repo is not None and not _REPO_RE.fullmatch(str(repo)):
        raise InstallError(f"unsafe repo id: {repo!r}")
    if revision is not None and (not _REVISION_RE.fullmatch(str(revision))
                                 or ".." in str(revision)):
        raise InstallError(f"unsafe revision: {revision!r}")
    if not url:
        if not repo:
            raise InstallError(f"file {filename!r} has no download URL "
                               "or repo to resolve from")
        url = hf_resolve_url(repo, revision, filename)
    sha = f.get("sha256")
    if sha is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", str(sha)):
        raise InstallError(f"bad sha256 for {filename!r}")
    size = f.get("size_bytes") or f.get("size")
    size = int(size) if size else None
    if size is not None and size <= 0:
        raise InstallError(f"bad size for {filename!r}")
    if require_verified:
        if not sha:
            raise InstallError(f"catalogue file {filename!r} has no "
                               "verified sha256 — refusing unverified "
                               "download")
        if not size:
            raise InstallError(f"catalogue file {filename!r} has no "
                               "verified size")
        if not revision or not re.fullmatch(r"[0-9a-f]{40}",
                                            str(revision)):
            raise InstallError("catalogue revision not a pinned commit: "
                               f"{revision!r}")
    return {"filename": str(filename),
            "local_name": Path(str(filename)).name,
            "repo_id": repo, "revision": revision, "url": url,
            "sha256": sha.lower() if sha else None, "size_bytes": size,
            "mmproj": bool(f.get("mmproj") or f.get("_mmproj")
                           or "mmproj" in Path(str(filename)).name.lower())}


def download_descriptor_files(files: list[dict], dest_dir: Path, *,
                              require_verified: bool = False,
                              progress_cb=None, cancel_event=None,
                              hf_token: str | None = None,
                              opener=None) -> list[Path]:
    """Download GGUF files (split shards included) into ``dest_dir``.

    Progress events carry fraction/done/total/speed/ETA across all
    files.  Cancellation keeps completed shards + ``.part`` files so
    re-running resumes; other failures roll back files fetched in this
    call (all-or-nothing across shards).  Checksum/size verified when
    known; ``require_verified`` (catalogue) makes them mandatory.
    Returns paths, model shards first, mmproj last.
    """
    dest_dir = Path(dest_dir)
    norm = [_validate_download_file(f, require_verified) for f in files]
    if not norm:
        raise InstallError("no files to download")
    local_names = [f["local_name"] for f in norm]
    if len(set(local_names)) != len(local_names):
        raise InstallError(
            f"duplicate local filename(s) would overwrite each other: "
            f"{sorted({n for n in local_names if local_names.count(n) > 1})}")
    norm.sort(key=lambda f: f["mmproj"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    known_total = sum(f["size_bytes"] for f in norm if f["size_bytes"]) \
        if all(f["size_bytes"] for f in norm) else None
    # Disk gate counts only bytes not already on disk (resume/reinstall).
    remaining = 0
    for f in norm:
        dest = dest_dir / f["local_name"]
        have = dest.stat().st_size if dest.exists() else 0
        part = dest.with_name(dest.name + ".part")
        have = max(have, part.stat().st_size if part.exists() else 0)
        if f["size_bytes"]:
            remaining += max(0, f["size_bytes"] - have)
    if remaining:
        disk_precheck(dest_dir, remaining)
    free_cap = shutil.disk_usage(dest_dir).free
    tracker = ProgressTracker(known_total)
    fetched: list[Path] = []
    pre_existing = {(dest_dir / f["local_name"]) for f in norm
                    if (dest_dir / f["local_name"]).exists()}
    done_base = 0
    # Per-file totals as learned (catalogue size, else Content-Length
    # from the stream): the overall total is only claimed once every
    # file's total is known — before that it stays None (no fake %),
    # while the current file's own bar is already real.
    file_totals: list[int | None] = [f["size_bytes"] for f in norm]

    def overall_total() -> int | None:
        return sum(file_totals) if all(file_totals) else None  # type: ignore[arg-type]

    try:
        for index, f in enumerate(norm):
            dest = dest_dir / f["local_name"]

            def cb(frac, done, tot, base=done_base, f=f, index=index):
                if tot:
                    file_totals[index] = tot
                if progress_cb:
                    event = tracker.update(base + done, overall_total())
                    event.update(
                        stage="download", file=f["local_name"],
                        file_index=index + 1, file_count=len(norm),
                        file_done_bytes=done,
                        file_total_bytes=file_totals[index],
                        file_fraction=(done / file_totals[index]
                                       if file_totals[index] else None))
                    progress_cb(event)

            # HF token only ever goes to huggingface.co, never to a
            # descriptor-supplied third-party URL.
            headers = {"Authorization": f"Bearer {hf_token}"} \
                if hf_token and urllib.parse.urlparse(f["url"]).hostname \
                == "huggingface.co" else None
            download_file(
                f["url"], dest, expected_sha256=f["sha256"],
                expected_size=f["size_bytes"], progress_cb=cb,
                cancel_event=cancel_event, headers=headers, opener=opener,
                max_bytes=(f["size_bytes"] if f["size_bytes"]
                           else free_cap))
            fetched.append(dest)
            done_base += dest.stat().st_size
            file_totals[index] = dest.stat().st_size
            if progress_cb:
                event = tracker.update(done_base, overall_total())
                event.update(
                    stage="download", file=f["local_name"],
                    file_index=index + 1, file_count=len(norm),
                    file_done_bytes=dest.stat().st_size,
                    file_total_bytes=file_totals[index],
                    file_fraction=1.0)
                progress_cb(event)
    except Cancelled:
        raise  # partials + finished shards stay for resume
    except Exception:
        for p in fetched:
            if p not in pre_existing:
                p.unlink(missing_ok=True)
        raise
    return fetched


def download_model(entry: dict, quant: str, data_dir: Path, progress_cb=None,
                   cancel_event=None, hf_token: str | None = None,
                   opener=None, include_mmproj: bool = False) -> list[Path]:
    """Download a catalogue model quant from HF at the pinned revision.

    Verified all-or-nothing across shards (cancel keeps partials for
    resume). Returns local paths under local_data/models/<id>/,
    mmproj last when included.
    """
    data_dir = Path(data_dir)
    catalogue_id = safe_id(entry.get("id") or entry.get("catalogue_id"),
                           "catalogue_id")
    safe_id(quant, "quant")
    files = _quant_files(entry, quant)
    if not include_mmproj:
        files = [f for f in files if not f.get("mmproj")]
    dest_dir = data_dir / "local_data" / "models" / catalogue_id
    return download_descriptor_files(
        files, dest_dir, require_verified=True, progress_cb=progress_cb,
        cancel_event=cancel_event, hf_token=hf_token, opener=opener)
