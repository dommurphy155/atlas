"""Hugging Face search for GGUF local models (official Hub API only).

Endpoints used (all documented Hub API, no scraping):
  GET https://huggingface.co/api/models?search=&filter=gguf&sort=downloads
      &direction=-1&limit=&author=&pipeline_tag=&expand[]=…
  GET https://huggingface.co/api/models/{repo_id}
  GET https://huggingface.co/api/models/{repo_id}/tree/{revision}?recursive=true

Anonymous use works; if HF_TOKEN / HUGGING_FACE_HUB_TOKEN is set in the
environment it is sent as a Bearer token (gated repos) and never logged
or persisted.  Responses are cached on disk (default 15 min) under the
caller's cache_dir; on rate-limit (429) or offline failure a stale cache
entry is served with a warning instead of failing the flow.  Without a
cache, failures raise HFError with a user-readable message — the browser
shows it and returns to the menu, it never crashes the picker.

Transport is injectable for tests:
  transport(url, headers, timeout) -> (status, headers_dict, body_bytes)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_BASE = "https://huggingface.co/api"
HF_BASE = "https://huggingface.co"
USER_AGENT = "atlas-local-models/1.0 (+https://github.com/dommurphy155/atlas)"
DEFAULT_CACHE_TTL = 900
SORTS = ("downloads", "likes", "trendingScore", "lastModified", "createdAt")
_EXPAND = ("author", "downloads", "downloadsAllTime", "likes",
           "trendingScore", "lastModified", "createdAt", "pipeline_tag",
           "library_name", "tags", "gated", "cardData", "gguf",
           "safetensors", "sha")


class HFError(RuntimeError):
    """kind: rate_limited | offline | not_found | http | bad_response."""

    def __init__(self, kind: str, message: str, status: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """HTTPS-only redirects; never forward Authorization cross-host
    (urllib does by default, which would leak the HF token)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise HFError("http", f"refusing non-HTTPS redirect: {newurl}")
        new_req = super().redirect_request(req, fp, code, msg, headers,
                                           newurl)
        if new_req is not None and urllib.parse.urlparse(
                newurl).hostname != urllib.parse.urlparse(
                req.full_url).hostname:
            new_req.remove_header("Authorization")
        return new_req


def _default_transport(url: str, headers: dict, timeout: float):
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_SafeRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as e:  # 4xx/5xx still carry a body
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, dict(e.headers.items()) if e.headers else {}, body
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise HFError("offline",
                      f"Could not reach Hugging Face ({e}). "
                      "Check the connection and try again.") from e


# --------------------------------------------------------------------------
# quant / filename parsing
# --------------------------------------------------------------------------

# Order matters: longest/most specific first.  Covers llama.cpp GGUF names:
# UD-Q4_K_XL (Unsloth dynamic), IQ4_XS, Q4_K_M, Q8_0, TQ2_0, MXFP4, BF16…
_QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"UD-(?:IQ\d+_[A-Z]+|Q\d+_K_[A-Z]+|Q\d+_\d+)"
    r"|IQ\d+_[A-Z]+"
    r"|Q\d+_K_[A-Z]+"
    r"|Q\d+_\d+"
    r"|TQ\d+_\d+"
    r"|MXFP\d+"
    r"|BF16|F16|F32"
    r"|Q\d+"
    r")(?![A-Za-z0-9])", re.IGNORECASE)
_SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)


def extract_quant(filename: str) -> str | None:
    """Quant token from a GGUF filename, upper-cased, or None."""
    stem = Path(str(filename or "")).name
    if stem.lower().endswith(".gguf"):
        stem = stem[:-5]
    m = _QUANT_RE.search(stem)
    return m.group(1).upper() if m else None


def is_mmproj(filename: str) -> bool:
    return "mmproj" in Path(str(filename or "")).name.lower()


def is_imatrix(filename: str) -> bool:
    name = Path(str(filename or "")).name.lower()
    return "imatrix" in name or name.endswith(".dat")


def parse_shard(filename: str) -> tuple[int, int] | None:
    """(index, total) for split GGUFs like model-Q4_K_M-00001-of-00003.gguf."""
    m = _SHARD_RE.search(str(filename or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def group_gguf_files(files: list[dict]) -> list[dict]:
    """Group tree files into selectable quant groups.

    Input files: [{filename|path, size_bytes|size, sha256}] (tree shape
    normalised by ``_parse_tree`` or raw).  Split shards of one model
    collapse into one group (sizes summed, completeness checked);
    mmproj projectors are returned as their own flagged group; imatrix
    and non-GGUF files are dropped.  Groups sort by size ascending
    (unknown sizes last), mmproj last.
    """
    groups: dict[tuple, dict] = {}
    for raw in files or []:
        filename = raw.get("filename") or raw.get("path") or ""
        if not filename.lower().endswith(".gguf") or is_imatrix(filename):
            continue
        size = raw.get("size_bytes", raw.get("size"))
        entry = {"filename": filename, "size_bytes": size,
                 "sha256": raw.get("sha256")}
        quant = extract_quant(filename)
        shard = parse_shard(filename)
        stem = _SHARD_RE.sub("", filename)
        if stem.lower().endswith(".gguf"):
            stem = stem[:-5]
        # Group identity: path stem minus the quant token, so two models
        # sharing a quant in one repo stay separate groups.
        base = _QUANT_RE.sub("", stem, count=1) if quant else stem
        base = re.sub(r"[-_. ]+$", "", base)
        key = (base.lower(), quant, is_mmproj(filename))
        group = groups.setdefault(key, {
            "quant": quant, "base": base, "files": [], "size_bytes": None,
            "split": False, "shard_count": None, "complete": True,
            "mmproj": is_mmproj(filename), "_shards": {}})
        group["files"].append(entry)
        if shard:
            group["split"] = True
            group["shard_count"] = shard[1]
            group["_shards"][shard[0]] = entry
    out = []
    for group in groups.values():
        group["files"].sort(key=lambda f: f["filename"])
        sizes = [f["size_bytes"] for f in group["files"]]
        group["size_bytes"] = (sum(sizes) if sizes and
                               all(isinstance(s, int) for s in sizes)
                               else None)
        if group["split"]:
            expected = set(range(1, (group["shard_count"] or 0) + 1))
            group["complete"] = set(group["_shards"]) == expected
        del group["_shards"]
        out.append(group)
    out.sort(key=lambda g: (g["mmproj"],
                            g["size_bytes"] is None,
                            g["size_bytes"] or 0,
                            g["quant"] or ""))
    return out


# --------------------------------------------------------------------------
# model parsing
# --------------------------------------------------------------------------

def parse_model(raw: dict) -> dict:
    """Normalise one /api/models entry (or model-info response)."""
    raw = raw or {}
    card = raw.get("cardData") or {}
    licence = card.get("license") or raw.get("license")
    if isinstance(licence, list):
        licence = licence[0] if licence else None
    tags = raw.get("tags") or []
    if not licence:
        licence = next((t.split(":", 1)[1] for t in tags
                        if isinstance(t, str) and t.startswith("license:")),
                       None)
    gguf = raw.get("gguf") or {}
    safetensors = raw.get("safetensors") or {}
    config = raw.get("config") or {}
    params = gguf.get("total") or safetensors.get("total")
    gated = raw.get("gated")
    return {
        "repo_id": raw.get("id") or raw.get("modelId"),
        "author": raw.get("author"),
        "downloads": raw.get("downloads"),
        "downloads_all_time": raw.get("downloadsAllTime"),
        "likes": raw.get("likes"),
        "trending_score": raw.get("trendingScore"),
        "last_modified": raw.get("lastModified"),
        "created_at": raw.get("createdAt"),
        "pipeline_tag": raw.get("pipeline_tag"),
        "library": raw.get("library_name"),
        "tags": tags,
        "licence": licence,
        "gated": bool(gated) and gated != "false",
        "params_total": int(params) if isinstance(params, (int, float))
        and params else None,
        "architecture": gguf.get("architecture")
        or config.get("model_type"),
        "context_max": gguf.get("context_length")
        if isinstance(gguf.get("context_length"), int) else None,
        "sha": raw.get("sha"),
        "siblings": raw.get("siblings") or [],
    }


def parse_hf_url(url: str) -> dict | None:
    """Parse an HF repo/file URL -> {repo_id, revision, filename} or None.

    Accepts huggingface.co / hf.co repo pages, /tree/<rev>[/path],
    /blob/<rev>/<file> and /resolve/<rev>/<file>.  A bare ``org/name``
    string is also accepted as a repo id.
    """
    text = str(url or "").strip()
    if re.fullmatch(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*", text) \
            and ".." not in text:
        return {"repo_id": text, "revision": None, "filename": None}
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("https", "http") or parsed.hostname not in (
            "huggingface.co", "hf.co", "www.huggingface.co"):
        return None
    parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
    if any(p in (".", "..") or "/" in p or "\\" in p for p in parts[:2]):
        return None
    if len(parts) < 2 or parts[0] in ("models", "datasets", "spaces",
                                       "docs", "blog", "papers"):
        return None
    repo_id = f"{parts[0]}/{parts[1]}"
    rest = parts[2:]
    if not rest:
        return {"repo_id": repo_id, "revision": None, "filename": None}
    if rest[0] in ("tree", "blob", "resolve") and len(rest) >= 2:
        revision = rest[1]
        filename = "/".join(rest[2:]) or None
        if revision in (".", "..") or (filename and any(
                p in (".", "..") for p in filename.split("/"))):
            return None
        if rest[0] == "tree" and filename and \
                not filename.lower().endswith(".gguf"):
            filename = None  # browsing a folder, not a file
        return {"repo_id": repo_id, "revision": revision,
                "filename": filename}
    return {"repo_id": repo_id, "revision": None, "filename": None}


# --------------------------------------------------------------------------
# client
# --------------------------------------------------------------------------

class HFClient:
    def __init__(self, transport=None, cache_dir=None,
                 cache_ttl: float = DEFAULT_CACHE_TTL, timeout: float = 15.0,
                 token: str | None = None, clock=time.time):
        self.transport = transport or _default_transport
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.cache_ttl = cache_ttl
        self.timeout = timeout
        self.token = token if token is not None else (
            os.environ.get("HF_TOKEN")
            or os.environ.get("HUGGING_FACE_HUB_TOKEN"))
        self.clock = clock

    # -- cache -----------------------------------------------------------
    def _cache_path(self, url: str) -> Path | None:
        if not self.cache_dir:
            return None
        digest = hashlib.sha256(url.encode()).hexdigest()[:32]
        return self.cache_dir / f"hf-{digest}.json"

    def _cache_read(self, url: str):
        path = self._cache_path(url)
        if not path:
            return None, None
        try:
            blob = json.loads(path.read_text())
            return blob["data"], float(blob["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None, None

    def _cache_write(self, url: str, data) -> None:
        path = self._cache_path(url)
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"fetched_at": self.clock(),
                                       "url": url, "data": data}))
            os.replace(tmp, path)
        except OSError:
            pass

    # -- HTTP ------------------------------------------------------------
    def _get_json(self, url: str):
        """(data, meta) — meta: {from_cache, stale, warning}."""
        cached, fetched_at = self._cache_read(url)
        if cached is not None and fetched_at is not None and \
                self.clock() - fetched_at <= self.cache_ttl:
            return cached, {"from_cache": True, "stale": False,
                            "warning": None}
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            status, resp_headers, body = self.transport(
                url, headers, self.timeout)
        except HFError:
            if cached is not None:
                return cached, {"from_cache": True, "stale": True,
                                "warning": "Hugging Face unreachable; "
                                           "showing cached results."}
            raise
        resp_headers = {str(k).lower(): v
                        for k, v in (resp_headers or {}).items()}
        if status == 429:
            retry = resp_headers.get("retry-after")
            retry_after = float(retry) if str(retry or "").isdigit() else None
            if cached is not None:
                return cached, {"from_cache": True, "stale": True,
                                "warning": "Hugging Face rate limit hit; "
                                           "showing cached results."}
            raise HFError(
                "rate_limited",
                "Hugging Face rate limit hit (HTTP 429)"
                + (f"; retry after ~{int(retry_after)}s." if retry_after
                   else "; wait a minute and try again."),
                status=429, retry_after=retry_after)
        if status == 404:
            raise HFError("not_found",
                          "Not found on Hugging Face (HTTP 404) — check "
                          "the repo id / URL.", status=404)
        if status in (401, 403):
            raise HFError("http",
                          f"Hugging Face refused the request (HTTP {status})"
                          " — the repo may be gated/private and need a "
                          "token + licence acceptance.", status=status)
        if status != 200:
            if cached is not None:
                return cached, {"from_cache": True, "stale": True,
                                "warning": f"Hugging Face returned HTTP "
                                           f"{status}; showing cached "
                                           "results."}
            raise HFError("http",
                          f"Hugging Face request failed (HTTP {status}).",
                          status=status)
        try:
            data = json.loads(body.decode("utf-8", "replace")
                              if isinstance(body, (bytes, bytearray))
                              else body)
        except (ValueError, TypeError) as e:
            raise HFError("bad_response",
                          "Hugging Face returned unparseable JSON.") from e
        self._cache_write(url, data)
        return data, {"from_cache": False, "stale": False, "warning": None}

    # -- API -------------------------------------------------------------
    def search_models(self, query: str = "", *, author: str | None = None,
                      task: str | None = None, licence: str | None = None,
                      min_params_b: float | None = None,
                      max_params_b: float | None = None,
                      sort: str = "downloads", limit: int = 20) -> dict:
        """GGUF model search.  Returns {results, warning, from_cache}.

        ``query`` matches name/publisher/family via the API ``search``
        parameter; ``author``/``task`` (pipeline_tag) narrow server-side;
        params bounds go to the API ``num_parameters`` facet and are also
        enforced client-side when the repo reports a parameter total.
        """
        if sort not in SORTS:
            raise ValueError(f"sort must be one of {SORTS}")
        params: list[tuple[str, str]] = [
            ("filter", "gguf"), ("sort", sort), ("direction", "-1"),
            ("limit", str(max(1, min(int(limit), 100))))]
        if query:
            params.append(("search", query))
        if author:
            params.append(("author", author))
        if task:
            params.append(("pipeline_tag", task))
        if licence:
            params.append(("filter", f"license:{licence}"))
        if min_params_b is not None or max_params_b is not None:
            lo = f"{min_params_b:g}B" if min_params_b is not None else "0"
            hi = f"{max_params_b:g}B" if max_params_b is not None else "1000B"
            params.append(("num_parameters", f"min:{lo},max:{hi}"))
        params += [("expand[]", field) for field in _EXPAND]
        url = f"{API_BASE}/models?" + urllib.parse.urlencode(params)
        data, meta = self._get_json(url)
        if not isinstance(data, list):
            raise HFError("bad_response",
                          "Hugging Face search returned an unexpected shape.")
        results = []
        for raw in data:
            if not isinstance(raw, dict):
                continue
            model = parse_model(raw)
            total = model["params_total"]
            if total:
                if min_params_b is not None and total < min_params_b * 1e9:
                    continue
                if max_params_b is not None and total > max_params_b * 1e9:
                    continue
            results.append(model)
        return {"results": results, **meta}

    def trending_gguf(self, limit: int = 15) -> dict:
        return self.search_models("", sort="trendingScore", limit=limit)

    def popular_gguf(self, limit: int = 15) -> dict:
        return self.search_models("", sort="downloads", limit=limit)

    @staticmethod
    def _check_repo_id(repo_id: str) -> str:
        if not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*",
                str(repo_id or "")) or ".." in str(repo_id):
            raise HFError("http", f"unsafe Hugging Face repo id: {repo_id!r}")
        return str(repo_id)

    def model_info(self, repo_id: str) -> dict:
        """{model: parse_model(...), warning, from_cache}"""
        url = f"{API_BASE}/models/{self._check_repo_id(repo_id)}"
        data, meta = self._get_json(url)
        if not isinstance(data, dict):
            raise HFError("bad_response",
                          "Hugging Face model info returned an unexpected "
                          "shape.")
        return {"model": parse_model(data), **meta}

    def repo_files(self, repo_id: str, revision: str = "main") -> dict:
        """{files: [{filename,size_bytes,sha256}], warning, from_cache}
        — GGUF files only, from the repo tree API (recursive)."""
        rev = urllib.parse.quote(revision or "main", safe="")
        url = (f"{API_BASE}/models/{self._check_repo_id(repo_id)}/tree/{rev}"
               "?recursive=true")
        data, meta = self._get_json(url)
        if not isinstance(data, list):
            raise HFError("bad_response",
                          "Hugging Face repo tree returned an unexpected "
                          "shape.")
        files = []
        for entry in data:
            if not isinstance(entry, dict) or entry.get("type") != "file":
                continue
            path = entry.get("path") or ""
            if not path.lower().endswith(".gguf"):
                continue
            lfs = entry.get("lfs") or {}
            files.append({"filename": path,
                          "size_bytes": lfs.get("size") or entry.get("size"),
                          "sha256": lfs.get("oid")})
        return {"files": files, **meta}

    def quant_groups(self, repo_id: str, revision: str = "main") -> dict:
        """{groups, warning, from_cache} — selectable quants for a repo."""
        result = self.repo_files(repo_id, revision)
        groups = group_gguf_files(result["files"])
        for group in groups:
            group["revision"] = revision
        return {"groups": groups, "warning": result["warning"],
                "from_cache": result["from_cache"]}


__all__ = ["HFClient", "HFError", "parse_model", "parse_hf_url",
           "extract_quant", "parse_shard", "group_gguf_files",
           "is_mmproj", "is_imatrix", "SORTS", "API_BASE"]
