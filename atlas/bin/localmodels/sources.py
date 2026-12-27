"""Validation for non-catalogue model sources: GGUF URL, local GGUF
path, and an already-running OpenAI-compatible server.

Every validator returns a plain dict ``{ok, errors, warnings, ...}`` and
never raises on bad user input — the browser shows ``errors`` and lets
the user retry.  Transports are injectable for tests.
"""
from __future__ import annotations

import struct
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .hf import extract_quant, parse_shard

GGUF_MAGIC = b"GGUF"
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


# --------------------------------------------------------------------------
# GGUF header (bounded metadata read)
# --------------------------------------------------------------------------

# GGUF metadata value types (gguf spec): 0 u8,1 i8,2 u16,3 i16,4 u32,
# 5 i32,6 f32,7 bool,8 string,9 array,10 u64,11 i64,12 f64.
_FIXED = {0: ("<B", 1), 1: ("<b", 1), 2: ("<H", 2), 3: ("<h", 2),
          4: ("<I", 4), 5: ("<i", 4), 6: ("<f", 4), 7: ("<?", 1),
          10: ("<Q", 8), 11: ("<q", 8), 12: ("<d", 8)}
_WANTED_KEYS = ("general.architecture", "general.name",
                "general.file_type", "general.quantization_version")


def parse_gguf_header(data: bytes) -> dict:
    """Parse magic/version + a bounded slice of metadata from the first
    bytes of a GGUF file.  Returns {}-ish dict on anything unexpected;
    ``magic_ok`` is the only hard signal.  Context length key is
    ``<arch>.context_length`` so it is captured generically."""
    out = {"magic_ok": False, "version": None, "tensor_count": None,
           "architecture": None, "name": None, "context_length": None,
           "file_type": None}
    if not data or data[:4] != GGUF_MAGIC or len(data) < 24:
        return out
    out["magic_ok"] = True
    try:
        version, tensor_count, kv_count = struct.unpack_from("<IQQ", data, 4)
    except struct.error:
        return out
    out["version"] = version
    out["tensor_count"] = tensor_count
    pos = 24
    try:
        for _ in range(min(kv_count, 512)):
            key, pos = _read_string(data, pos)
            if key is None or pos + 4 > len(data):
                break
            (vtype,) = struct.unpack_from("<I", data, pos)
            pos += 4
            value, pos = _read_value(data, pos, vtype)
            if pos is None:
                break
            if key == "general.architecture":
                out["architecture"] = value
            elif key == "general.name":
                out["name"] = value
            elif key == "general.file_type":
                out["file_type"] = value
            elif key.endswith(".context_length") and isinstance(value, int):
                out["context_length"] = value
    except (struct.error, IndexError):
        pass
    return out


def _read_string(data: bytes, pos: int):
    if pos + 8 > len(data):
        return None, pos
    (length,) = struct.unpack_from("<Q", data, pos)
    pos += 8
    if length > 65536 or pos + length > len(data):
        return None, pos
    return data[pos:pos + length].decode("utf-8", "replace"), pos + length


def _read_value(data: bytes, pos: int, vtype: int):
    if vtype == 8:
        text, pos = _read_string(data, pos)
        return text, (pos if text is not None else None)
    if vtype == 9:  # array: elem type u32 + count u64 + elements
        if pos + 12 > len(data):
            return None, None
        elem_type, count = struct.unpack_from("<IQ", data, pos)
        pos += 12
        if count > 1_000_000:
            return None, None
        for _ in range(count):
            _, pos = _read_value(data, pos, elem_type)
            if pos is None:
                return None, None
        return None, pos
    fixed = _FIXED.get(vtype)
    if not fixed or pos + fixed[1] > len(data):
        return None, None
    (value,) = struct.unpack_from(fixed[0], data, pos)
    return value, pos + fixed[1]


# --------------------------------------------------------------------------
# local path
# --------------------------------------------------------------------------

def validate_local_path(path: str) -> dict:
    """Existence, .gguf, size, GGUF magic, split-shard siblings, header
    metadata.  ``files``/``file_sizes`` cover every shard when split."""
    result = {"ok": False, "errors": [], "warnings": [], "path": str(path),
              "filename": None, "size_bytes": None, "quant": None,
              "files": [], "file_sizes": [], "gguf": {}}
    p = Path(str(path or "")).expanduser()
    if not str(path or "").strip():
        result["errors"].append("No path given.")
        return result
    if not p.exists():
        result["errors"].append(f"Path does not exist: {p}")
        return result
    if p.is_dir():
        ggufs = sorted(p.glob("*.gguf"))
        if len(ggufs) == 1:
            p = ggufs[0]
            result["warnings"].append(f"Directory given; using {p.name}.")
        else:
            result["errors"].append(
                f"{p} is a directory with {len(ggufs)} .gguf files; "
                "give the model file itself.")
            return result
    if p.suffix.lower() != ".gguf":
        result["errors"].append(f"Not a .gguf file: {p.name}")
        return result
    shard = parse_shard(p.name)
    files = [p]
    if shard:
        index, total = shard
        if index != 1:
            result["warnings"].append(
                "This is not shard 1; llama.cpp must be pointed at "
                "shard 00001.")
        missing = []
        for i in range(1, total + 1):
            sibling = p.with_name(p.name.replace(
                f"-{index:05d}-of-{total:05d}", f"-{i:05d}-of-{total:05d}"))
            if sibling.exists():
                if sibling != p:
                    files.append(sibling)
            else:
                missing.append(sibling.name)
        files.sort(key=lambda f: f.name)
        if missing:
            result["errors"].append(
                f"Split GGUF is incomplete; missing shard(s): "
                f"{', '.join(missing)}")
            return result
    sizes = []
    for f in files:
        try:
            sizes.append(f.stat().st_size)
        except OSError as e:
            result["errors"].append(f"Cannot stat {f}: {e}")
            return result
    if not sizes or min(sizes) <= 0:
        result["errors"].append("File is empty.")
        return result
    try:
        with open(files[0], "rb") as fh:
            head = fh.read(1024 * 1024)
    except OSError as e:
        result["errors"].append(f"Cannot read {files[0]}: {e}")
        return result
    gguf = parse_gguf_header(head)
    if not gguf["magic_ok"]:
        result["errors"].append(
            f"{files[0].name} does not start with GGUF magic — not a "
            "GGUF model file (or it is truncated/corrupt).")
        return result
    result.update(ok=True, path=str(files[0]), filename=files[0].name,
                  size_bytes=sum(sizes), quant=extract_quant(files[0].name),
                  files=[str(f) for f in files], file_sizes=sizes,
                  gguf=gguf)
    if gguf.get("context_length") and gguf["context_length"] < 32768:
        result["warnings"].append(
            f"Native context is {gguf['context_length']} (<32768): "
            "chat/short tasks only, not agent-ready.")
    return result


# --------------------------------------------------------------------------
# GGUF URL
# --------------------------------------------------------------------------

class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """No https->http downgrade (loopback http stays loopback)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme == "https" or (
                parsed.scheme == "http"
                and parsed.hostname in _LOOPBACK):
            return super().redirect_request(req, fp, code, msg, headers,
                                            newurl)
        raise ConnectionError(f"refusing redirect to {newurl}")


def _default_http(method: str, url: str, headers: dict, timeout: float):
    req = urllib.request.Request(url, headers=headers, method=method)
    opener = urllib.request.build_opener(_SafeRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(65536) if method == "GET" else b""
            return resp.status, dict(resp.headers.items()), body
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()) if e.headers else {}, b""
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ConnectionError(str(e)) from e


def validate_gguf_url(url: str, transport=None, timeout: float = 15.0) -> dict:
    """https (http on loopback only), .gguf filename, HEAD for size,
    ranged GET to verify GGUF magic when the server allows it."""
    result = {"ok": False, "errors": [], "warnings": [], "url": str(url),
              "filename": None, "size_bytes": None, "quant": None,
              "content_type": None, "magic_checked": False}
    text = str(url or "").strip()
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        result["errors"].append("Not a valid http(s) URL.")
        return result
    if parsed.scheme == "http" and parsed.hostname not in _LOOPBACK:
        result["errors"].append(
            "Plain http is only accepted for loopback; use the https URL.")
        return result
    if parsed.username or parsed.password:
        result["errors"].append(
            "URL embeds credentials; remove them (they would be stored "
            "in the model registry).")
        return result
    filename = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
    if "/" in filename or "\\" in filename or filename in (".", ".."):
        result["errors"].append(f"Unsafe filename in URL: {filename!r}")
        return result
    if not filename.lower().endswith(".gguf"):
        result["errors"].append(
            f"URL does not point at a .gguf file ({filename or 'no file'}). "
            "For a Hugging Face repo page use the HF URL option.")
        return result
    result["filename"] = filename
    result["quant"] = extract_quant(filename)
    send = transport or _default_http
    headers = {"User-Agent": "atlas-local-models/1.0"}
    status, resp_headers = 0, {}
    try:
        status, resp_headers, _ = send("HEAD", text, headers, timeout)
    except Exception as e:  # noqa: BLE001 — reported, not raised
        result["warnings"].append(f"HEAD request failed ({e}); "
                                  "size unknown until download.")
    resp_headers = {str(k).lower(): v for k, v in (resp_headers or {}).items()}
    if status in (404, 410):
        result["errors"].append(f"Server returned HTTP {status} — "
                                "file not found at that URL.")
        return result
    if status in (401, 403):
        result["errors"].append(
            f"Server returned HTTP {status} — the file needs auth "
            "(gated/private?).")
        return result
    length = resp_headers.get("content-length")
    if str(length or "").isdigit():
        result["size_bytes"] = int(length)
    result["content_type"] = resp_headers.get("content-type")
    # Magic check via ranged GET; many CDNs honour Range.  Failure to
    # check is a warning, a wrong magic is an error.
    try:
        rstatus, _, body = send(
            "GET", text, {**headers, "Range": "bytes=0-3"}, timeout)
        if rstatus in (200, 206) and body:
            if body[:4] == GGUF_MAGIC:
                result["magic_checked"] = True
            else:
                result["errors"].append(
                    "Downloaded bytes do not start with GGUF magic — "
                    "that URL is not a GGUF model file.")
                return result
    except Exception as e:  # noqa: BLE001
        result["warnings"].append(f"Could not verify GGUF magic ({e}).")
    if result["size_bytes"] is None:
        result["warnings"].append("Server did not report a file size; "
                                  "disk-space check happens at download.")
    result["ok"] = True
    return result


# --------------------------------------------------------------------------
# existing server
# --------------------------------------------------------------------------

def normalize_server_url(url: str) -> str | None:
    """User input -> OpenAI base URL ending /v1, or None if unusable.
    Bare host:port is accepted (http assumed)."""
    text = str(url or "").strip().rstrip("/")
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    path = parsed.path.rstrip("/")
    if path.endswith("/v1/models"):
        path = path[:-len("/models")]
    elif not path.endswith("/v1"):
        path = path + "/v1"
    return urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, path, "", "", ""))


def probe_existing_server(url: str, transport=None,
                          timeout: float = 5.0) -> dict:
    """Probe /v1/models on an arbitrary server URL.  Filters the phantom
    llama.cpp router ``default`` model.  ``transport`` matches
    probes.default_transport: (method,url,headers,body,timeout) ->
    (status, parsed_json, raw)."""
    result = {"ok": False, "errors": [], "warnings": [], "base_url": None,
              "models": [], "model_details": [], "kind": None,
              "version": None}
    base_url = normalize_server_url(url)
    if not base_url:
        result["errors"].append(f"Not a usable server URL: {url!r}")
        return result
    result["base_url"] = base_url
    from . import probes  # sibling; no cycle (probes imports nothing here)
    send = transport or probes.default_transport
    root = base_url[:-len("/v1")]
    try:
        status, body, _ = send("GET", f"{root}/v1/models",
                               {"Accept": "application/json"}, None, timeout)
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"Could not reach {root} ({e}). "
                                "Is the server running?")
        return result
    if status != 200 or not isinstance(body, dict) or \
            not isinstance(body.get("data"), list):
        result["errors"].append(
            f"{root}/v1/models did not return an OpenAI model list "
            f"(HTTP {status}).")
        return result
    details = []
    for entry in body["data"]:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        if entry["id"] == "default":
            continue  # phantom router entry, not a real model
        ctx = entry.get("context_length") or entry.get("max_model_len")
        details.append({"id": str(entry["id"]),
                        "context_length": ctx if isinstance(ctx, int)
                        else None,
                        "owned_by": entry.get("owned_by")})
    kind, version = probes._identify(send, root, "openai_compatible",
                                     body, timeout)
    result.update(ok=True, models=[d["id"] for d in details],
                  model_details=details, kind=kind, version=version)
    if not details:
        result["warnings"].append("Server is reachable but lists no "
                                  "models yet.")
    if kind == "ollama":
        result["warnings"].append(probes._OLLAMA_WARNING)
    return result


__all__ = ["validate_local_path", "validate_gguf_url",
           "probe_existing_server", "normalize_server_url",
           "parse_gguf_header", "GGUF_MAGIC"]
