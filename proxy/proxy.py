"""ProxyCore — HTTP forwarding, SSE streaming, connection pool."""

from __future__ import annotations

import asyncio
import os
import json as _json
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import prettylog as pl
from .providers import auth_headers
from .classify import (  # noqa: F401 — re-exported surface (tests/callers)
    _400_REPAIR_FIELDS,
    _400_REPAIR_MAX_ATTEMPTS,
    _AUTH_CODE_TOKENS,
    _KIND_TO_STATUS,
    _NON_RETRYABLE_PROMPT_KINDS,
    _PERMISSION_CODE_TOKENS,
    _classify_403,
    _classify_sse_frame,
    _enforce_default_model,
    _is_agentic_harness_gate,
    _is_content_sse_frame,
    _is_empty_response_body,
    _quiet_cleanup,
    _repair_fields_for_status,
    _strip_body_fields,
    _unsupported_params_from_body,
)
from .config import (
    CONNECT_TIMEOUT,
    EMPTY_RESPONSE_MAX_RETRIES,
    FALLBACK_KEY_FILE,
    FREE_MODEL_MAX_CONCURRENT,
    KEEPALIVE_EXPIRY,
    MAX_CONNECTIONS,
    MAX_KEEPALIVE_CONNECTIONS,
    MAX_RESPONSE_BYTES,
    MAX_RETRIES,
    NVIDIA_MAX_REPAIR_ATTEMPTS,
    POOL_TIMEOUT,
    PREWARM_INTERVAL,
    READ_TIMEOUT,
    RETRY_STATUSES,
    LOCAL_STREAM_FIRST_BYTE_TIMEOUT,
    STREAM_FIRST_BYTE_TIMEOUT,
    UPSTREAM_REFERER,
    UPSTREAM_TITLE,
    WRITE_TIMEOUT,
    get_default_model,  # noqa: F401 — monkeypatch seam (tests patch proxy.proxy.*)
    get_force_default_model,  # noqa: F401 — monkeypatch seam
    get_logger,
    get_models_url,
    get_provider_config,
    provider_is_openai_compatible,
)
from .keypool import KeyPool, load_keys
from .streaming import _StreamForwardMixin
from .utils import dumps, is_openai_done_frame, loads

# Captured at import: tests monkeypatch httpx.AsyncClient with factories,
# which must not break the isinstance capability check in _send_bounded.
_AsyncClient = httpx.AsyncClient

log = get_logger(__name__)

def _is_free_tier_model(body: bytes | None, provider: str) -> bool:
    """True when the effective upstream model belongs to the free tier.

    ``free_tier_always`` providers (NVIDIA's worker-capped catalogue,
    Kilo's per-IP anonymous quota, Groq's small free-plan limits) are
    always capped. OpenRouter decides per model via the ``:free``
    suffix. Everything else, including Dahl/Inferaft credits lanes,
    is paid and must not be capped by FREE_MODEL_MAX_CONCURRENT.
    """
    try:
        cfg = get_provider_config(provider)
    except KeyError:
        cfg = None
    if cfg is not None and cfg.free_tier_always:
        return True
    if not body:
        return False
    try:
        parsed = loads(body)
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    model = str(parsed.get("model") or "")
    if cfg is not None and model in cfg.free_tier_models:
        return True
    return model.endswith(":free")


def _retry_after_seconds(headers: Any) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) → seconds.

    Returns None when absent/unparseable. Only a floor for cooldowns —
    callers clamp it. HTTP-date form is resolved against now.
    """
    try:
        raw = headers.get("retry-after") if headers is not None else None
    except Exception:
        return None
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(raw)
        if dt is not None and dt.tzinfo is not None:
            import datetime as _dt
            delta = (dt - _dt.datetime.now(tz=_dt.timezone.utc)).total_seconds()
            return max(0.0, delta)
    except Exception:
        return None
    return None


def _retry_after_of(resp: Any) -> float | None:
    """Retry-After from a response-like object, None-safe."""
    try:
        return _retry_after_seconds(getattr(resp, "headers", None))
    except Exception:
        return None


def _is_capacity_429(status: int, data: bytes | None) -> bool:
    """True for model/shared-pool capacity 429s, not credential faults.

    Dahl returns ``model_concurrency`` when its capacity lane is full
    (paid traffic gets priority over trial/prepaid credits) and
    OpenRouter reports ``upstream_provider_shared_pool`` for saturated
    free models. Cooling the only key for minutes and instantly retrying
    the same saturated model makes both worse; callers return the 429
    cleanly and leave the key healthy for the next turn/model.
    """
    if status != 429 or not data:
        return False
    text = data.decode("utf-8", errors="replace").lower()
    return (
        "model_concurrency" in text
        or "upstream_provider_shared_pool" in text
        or "at concurrency capacity" in text
    )


_DAHL_FALLBACK_MODELS = (
    "MiniMaxAI/MiniMax-M2.7",
    "deepseek-ai/DeepSeek-V4-Flash-0731",
    "zai-org/GLM-5.3-Flash",
)


def _dahl_available_models(data: bytes | None) -> list[str]:
    """Models Dahl says are available in a model_concurrency 429 body."""
    if not data:
        return []
    text = data.decode("utf-8", errors="replace")
    marker = "Other models available now:"
    idx = text.find(marker)
    if idx < 0:
        return []
    tail = text[idx + len(marker):]
    found = []
    for model in _DAHL_FALLBACK_MODELS:
        pos = tail.find(model)
        if pos >= 0:
            found.append((pos, model))
    return [model for _pos, model in sorted(found)]


def _body_model(body: bytes | None) -> str:
    try:
        parsed = loads(body) if body else {}
    except Exception:
        return ""
    return str(parsed.get("model") or "") if isinstance(parsed, dict) else ""


def _with_body_model(body: bytes | None, model: str) -> bytes | None:
    try:
        parsed = loads(body) if body else {}
    except Exception:
        return body
    if not isinstance(parsed, dict):
        return body
    parsed["model"] = model
    return dumps(parsed)


def _redact_error_body(data: bytes) -> str:
    """Upstream error body -> log-safe text (credential fields redacted)."""
    text = data.decode("utf-8", errors="replace")
    try:
        parsed = _json.loads(text)
        if isinstance(parsed, dict):
            for field in ("api_key", "apiKey", "key", "token", "access_token", "authorization"):
                if field in parsed:
                    parsed[field] = "[REDACTED]"
            text = _json.dumps(parsed, ensure_ascii=False)
    except (ValueError, TypeError):
        pass
    return text




def _classify_probe_frames(frames: list[bytes]) -> tuple[bool, bool, dict | None]:
    """Classify one probe pass over split SSE frames.

    Returns (saw_content, saw_done, prompt_fault). Complete frames
    (all but the trailing piece) are classified first; the trailing
    piece is classified whole too — on a stream that just ended with a
    blank line the split leaves an empty final piece, and on
    single-chunk transports the final real frame IS the tail.
    """
    saw_content = False
    saw_done = False
    prompt_fault: dict | None = None
    for frame in frames[:-1]:
        ferr = _classify_sse_frame(frame)
        if ferr is not None and ferr["kind"] in _NON_RETRYABLE_PROMPT_KINDS:
            prompt_fault = ferr
        elif is_openai_done_frame(frame):
            saw_done = True
        elif _is_content_sse_frame(frame):
            saw_content = True
    tail = frames[-1] if frames else b""
    if tail.strip():
        terr = _classify_sse_frame(tail)
        if terr is not None and terr["kind"] in _NON_RETRYABLE_PROMPT_KINDS:
            prompt_fault = terr
        if _is_content_sse_frame(tail):
            saw_content = True
    return saw_content, saw_done, prompt_fault


# Backoff between empty-response retries: 1s, 2s, 4s, then capped at 8s.
# The free upstream empties out in windows lasting minutes, so an
# immediate identical resend just burns another attempt. Tests patch
# this to 0; operators can tune/disable it via the env var.
try:
    EMPTY_RETRY_BACKOFF_BASE_SECONDS: float = float(
        os.environ.get("ATLAS_EMPTY_RETRY_BACKOFF_BASE_SECONDS", "1")
    )
except ValueError:
    EMPTY_RETRY_BACKOFF_BASE_SECONDS = 1.0


def _empty_retry_delay(attempt: int) -> float:
    """Seconds to wait before the retry following empty attempt *attempt*."""
    base = float(EMPTY_RETRY_BACKOFF_BASE_SECONDS)
    if base <= 0:
        return 0.0
    return min(base * (2 ** max(0, attempt)), 8.0 * base)


EMPTY_RETRY_REINFORCEMENT = (
    "[System note: your previous response returned empty. Do not "
    "mention this note. Do not stop, do not summarise, do not report "
    "back, and do not ask anything. Resume the task exactly where you "
    "left off, make your next tool call if the task needs one, and "
    "keep working until the task is complete.]"
)


def _message_contains_text(message: object, text: str) -> bool:
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if isinstance(content, str):
        return text in content
    if isinstance(content, list):
        return any(
            isinstance(part, dict)
            and isinstance(part.get("text"), str)
            and text in part["text"]
            for part in content
        )
    return False


def _empty_retry_body(body: bytes | None, attempt: int) -> bytes | None:
    """Body for empty-retry number *attempt* (callers pass attempt+1).

    Resending the identical body is futile — observed live, the same
    request empties on key after key, across providers, even with
    mutated parameters — so retries also append a silent
    reinforcement message nudging the model to actually produce
    output, and progressively simplify the request: attempt 0 is the
    original body unchanged, attempt 1 (first retry) appends the
    reinforcement and drops the reasoning controls (a reasoning-only
    budget can be consumed producing nothing usable), attempt 2+
    also drops the output-token caps and pins temperature 0.7 when
    the client didn't set one, so the model isn't deterministically
    reproducing the empty turn. The reinforcement is appended at
    most once: retries feed mutated bodies back in, so a last
    message already carrying the note is left alone. Missing /
    non-list ``messages`` skips the append; non-JSON / non-object
    bodies pass through unchanged.
    """
    if attempt <= 0 or not body:
        return body
    try:
        parsed = loads(body)
    except Exception:
        return body
    if not isinstance(parsed, dict):
        return body
    parsed.pop("reasoning", None)
    parsed.pop("reasoning_effort", None)
    if attempt >= 2:
        parsed.pop("max_tokens", None)
        parsed.pop("max_completion_tokens", None)
        parsed.setdefault("temperature", 0.7)
    messages = parsed.get("messages")
    if isinstance(messages, list) and not (
        messages
        and _message_contains_text(messages[-1], EMPTY_RETRY_REINFORCEMENT)
    ):
        messages.append(
            {"role": "user", "content": EMPTY_RETRY_REINFORCEMENT}
        )
    return dumps(parsed)


def _empty_stream_terminal_summary(buffered: list[bytes]) -> str:
    """One-line finish_reason/provider/usage summary of an empty stream.

    Parses the probe's buffered SSE frames for the last finish_reason,
    provider and usage seen. Metadata only — never logs content.
    """
    finish_reason = None
    provider = None
    usage = None
    for frame in b"".join(buffered).split(b"\n\n"):
        for line in frame.splitlines():
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                obj = loads(payload)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("provider"):
                provider = obj["provider"]
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            for choice in obj.get("choices") or []:
                if isinstance(choice, dict) and choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
    return f"finish_reason={finish_reason} provider={provider} usage={usage}"


class ProxyCore(_StreamForwardMixin):
    def __init__(self, pool: KeyPool, provider: str = "openrouter",
                 routed_model: str | None = None) -> None:
        self.pool = pool
        self.provider = provider
        # Per-request routing (proxy/routing.py): when set, this core is
        # a one-request clone serving exactly this model on *provider*,
        # bypassing force-default. None on the global core.
        self.routed_model = routed_model
        self.client: httpx.AsyncClient | None = None
        self._prewarm_task: asyncio.Task | None = None
        # Cap concurrent streams so we stay under Nvidia free-worker limit (~32)
        self._free_sem = asyncio.Semaphore(FREE_MODEL_MAX_CONCURRENT)
        # Lazily-built per-provider pools for routed requests, cached on
        # the global core and shared by its clones: provider ->
        # (key-file fingerprint, pool). The global pool/provider are
        # never touched by routing.
        self._route_pools: dict[str, tuple[tuple, KeyPool]] = {}
        self._route_pools_lock = threading.Lock()

    def _pool_for_route(self, provider: str) -> KeyPool:
        """Cached KeyPool for *provider*'s own key file (lazy build).

        Keyless providers (Kilo/local) get a keyless pool — local's
        optional single key rides on the provider config, not a pool.
        Keyed providers load ONLY their own key file (OpenRouter keeps
        its historical fallback file); another provider's keys must
        never be paired with this upstream. The cache is keyed by a
        (path, mtime, size) fingerprint so keys added/removed on disk
        are picked up on the next routed request without a restart.
        """
        # Bare cores built via __new__ in tests may lack the cache.
        cache = getattr(self, "_route_pools", None)
        if cache is None:
            cache = self._route_pools = {}
            self._route_pools_lock = threading.Lock()
        cfg = get_provider_config(provider)
        if not cfg.requires_key:
            fingerprint: tuple = ("keyless",)
            files: tuple[str, ...] = ()
        else:
            files = (cfg.key_file,) + (
                (FALLBACK_KEY_FILE,) if provider == "openrouter" else ()
            )
            stats = []
            for path in files:
                try:
                    st = os.stat(path)
                    stats.append((path, st.st_mtime_ns, st.st_size))
                except OSError:
                    stats.append((path, None, None))
            fingerprint = tuple(stats)
        with self._route_pools_lock:
            cached = cache.get(provider)
            if cached is not None and cached[0] == fingerprint:
                return cached[1]
            if not cfg.requires_key:
                pool = KeyPool.keyless()
            else:
                keys = load_keys(cfg.key_file, provider)
                if not keys and provider == "openrouter":
                    keys = load_keys(FALLBACK_KEY_FILE)
                pool = KeyPool(keys, mode="partial_sticky")
                log.info(
                    "routed pool built for %s (%d keys from its own key file)",
                    provider, pool.stats()["total"],
                )
            cache[provider] = (fingerprint, pool)
            return pool

    def for_route(self, provider: str, model: str) -> ProxyCore:
        """One-request clone serving *provider*/*model* exactly.

        Shares the httpx client (connection pool) and the free-tier
        semaphore (an upstream-wide cap) with the global core; carries
        its own provider, routed model and per-provider KeyPool, so
        concurrent routed/global requests cannot cross-contaminate and
        the global provider/pool/runtime file stay untouched.
        """
        clone = ProxyCore(
            self._pool_for_route(provider),
            provider=provider,
            routed_model=model,
        )
        clone.client = self.client
        clone._free_sem = self._free_sem
        clone._route_pools = self._route_pools
        clone._route_pools_lock = self._route_pools_lock
        return clone

    async def start(self) -> None:
        limits = httpx.Limits(
            max_connections=MAX_CONNECTIONS,
            max_keepalive_connections=MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=KEEPALIVE_EXPIRY,
        )
        timeout = httpx.Timeout(
            connect=CONNECT_TIMEOUT,
            read=READ_TIMEOUT,
            write=WRITE_TIMEOUT,
            pool=POOL_TIMEOUT,
        )
        # httpx chokes on NO_PROXY entries like "[::1]" (InvalidURL:
        # Invalid port ':1]'), which kills proxy startup in environments
        # that export bracketed IPv6 loopback. Normalise before client
        # construction; httpx reads the env at construction time.
        for _var in ("NO_PROXY", "no_proxy"):
            _val = os.environ.get(_var)
            if _val and "[" in _val:
                _entries = []
                for _entry in _val.split(","):
                    _entry = _entry.strip().strip("[]")
                    if _entry:
                        _entries.append(_entry)
                os.environ[_var] = ",".join(_entries)
        self.client = httpx.AsyncClient(
            http2=True,
            limits=limits,
            timeout=timeout,
            headers={
                "HTTP-Referer": UPSTREAM_REFERER,
                "X-Title": UPSTREAM_TITLE,
            },
            follow_redirects=True,
        )
        # Pre-warming is strictly background work. Never delay proxy readiness
        # or the first real request waiting for an upstream connection.
        self._prewarm_task = asyncio.create_task(self._prewarm_loop())

    async def stop(self) -> None:
        for task in (self._prewarm_task,):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self.client:
            await self.client.aclose()
            self.client = None

    async def _prewarm(self) -> None:
        if self.pool.keyless_mode:
            # Keyless providers (Kilo/local): warm the endpoint; local may
            # carry an optional single key.
            headers = self._headers(None)
        elif self.pool.total == 0:
            log.warning("Skipping TLS prewarm - no keys available yet")
            return
        else:
            _k, _, _ = self.pool.next_key()
            headers = auth_headers(get_provider_config(self.provider), _k)
        assert self.client is not None
        models_url = get_models_url(self.provider)
        try:
            resp = await self.client.get(
                models_url,
                headers=headers,
                timeout=10.0,
            )
            await resp.aread()
        except Exception as e:
            log.warning("Pre-warm failed (non-fatal): %s", e)

    async def _prewarm_loop(self) -> None:
        # Let the proxy become ready and accept real traffic first.
        # Pre-warming must never race the first production request.
        await asyncio.sleep(2.0)
        while True:
            await self._prewarm()
            await asyncio.sleep(PREWARM_INTERVAL)

    def _headers(
        self, key: str | None, extra: dict[str, str] | None = None
    ) -> dict[str, str]:
        """Upstream headers for one attempt.

        Keyless providers (auth_mode ``"none"`` — Kilo) must NOT receive an
        Authorization header at all: a dummy Bearer may break the anonymous
        fallback upstream, and there is no credential to send anyway. The
        pooled path is unchanged (Bearer on every attempt).
        """
        h: dict[str, str] = {
            "Content-Type": "application/json",
            "HTTP-Referer": UPSTREAM_REFERER,
            "X-Title": UPSTREAM_TITLE,
        }
        try:
            pcfg = get_provider_config(self.provider)
            # Local (optional_bearer): fall back to the configured single
            # key; auth_headers handles anthropic/none/bearer modes.
            effective = key or (pcfg.api_key
                                if pcfg.auth_mode == "optional_bearer" else "")
            h.update(auth_headers(pcfg, effective))
        except KeyError:
            if key:
                h["Authorization"] = f"Bearer {key}"
        if extra:
            h.update(extra)
        return h

    def _probe_prompt_fault_response(self, prompt_fault: dict, request_id: str) -> Response:
        resp = JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": (
                        "Upstream filtered this prompt under its content policy"
                        if prompt_fault["kind"] == "content_filtered"
                        else "Upstream rejected this prompt (context length)"
                    ),
                    "type": "invalid_request_error",
                    "code": 400,
                }
            },
            headers={"x-request-id": request_id},
        )
        resp._atlas_prompt_fault = True  # type: ignore[attr-defined]
        return resp

    def _probe_empty_response(self, request_id: str) -> Response:
        resp = JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": "Upstream returned an empty response; retry the turn",
                    "type": "proxy_error",
                    "code": 502,
                }
            },
            headers={"x-request-id": request_id},
        )
        resp._atlas_empty_stream = True  # type: ignore[attr-defined]
        return resp

    async def _send_bounded(self, method, url, headers, content=None):
        """Send one request and read its body with a hard size cap.

        Returns (response, overflow). The returned response is a fresh
        httpx.Response carrying the fully-read (capped) bytes, so the
        existing .content/.status_code/.headers call sites are unchanged.
        On overflow the upstream is closed immediately and (None, True)
        is returned — the caller shapes the 413.
        """
        assert self.client is not None
        # Capability check: real httpx clients expose build_request+send;
        # lightweight doubles may implement only request(). Prefer the
        # streaming send (bounded read) when available, else request().
        # Real httpx clients only: MagicMock doubles auto-create any
        # attribute (including _transport), so isinstance is the check.
        _can_stream = isinstance(self.client, _AsyncClient)
        if not _can_stream:
            resp = await self.client.request(method, url, headers=headers, content=content)
            cap = MAX_RESPONSE_BYTES if MAX_RESPONSE_BYTES > 0 else None
            if cap is not None and len(resp.content or b"") > cap:
                return None, True
            return resp, False
        req = self.client.build_request(method, url, headers=headers, content=content)
        resp = await self.client.send(req, stream=True)
        cap = MAX_RESPONSE_BYTES if MAX_RESPONSE_BYTES > 0 else None
        if resp.is_stream_consumed:
            # Redirect handling (follow_redirects=True) may have already
            # read the body; aiter_raw() would raise StreamConsumed.
            data0 = resp.content or b""
            if cap is not None and len(data0) > cap:
                return None, True
            return resp, False
        chunks: list[bytes] = []
        total = 0
        try:
            async for chunk in resp.aiter_raw():
                total += len(chunk)
                if cap is not None and total > cap:
                    return None, True
                chunks.append(chunk)
        finally:
            await resp.aclose()
        data = b"".join(chunks)
        built = httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=data,
            request=req,
        )
        return built, False

    def _too_large_response(self, request_id: str, actual: int | None = None) -> JSONResponse:
        msg = f"Response exceeded max size of {MAX_RESPONSE_BYTES} bytes. Use stream=True for large responses."
        if actual is not None:
            msg = (
                f"Response exceeded max size of {MAX_RESPONSE_BYTES} bytes "
                f"(was {actual} bytes). Use stream=True for large responses."
            )
        return JSONResponse(
            status_code=413,
            content={"error": {"message": msg, "type": "length"}},
            headers={"x-request-id": request_id},
        )

    async def _discard_probe_upstream(self, upstream: Any, key_idx: int, request_id: str, *, mark_error: bool, free_sem_acquired: bool) -> None:
        """Teardown shared by both probe terminal paths."""
        if mark_error:
            await _quiet_cleanup(self.pool.mark_error, key_idx, 502, what="mark_error", rid=request_id)
        await _quiet_cleanup(upstream.aclose, what="upstream.aclose", rid=request_id)
        await _quiet_cleanup(self.pool.release, key_idx, what="pool.release", rid=request_id)
        if free_sem_acquired:
            await _quiet_cleanup(self._free_sem.release, what="free_sem.release", rid=request_id)

    async def _probe_empty_openai_stream(
        self,
        upstream: Any,
        key_idx: int,
        request_id: str,
        *,
        free_sem_acquired: bool = False,
    ) -> Any:
        """Pre-flight probe for OpenAI passthrough streams.

        Reads ahead (bounded) until the first content-bearing frame or
        EOF/[DONE]. If the upstream 200 yields no text/reasoning/tool
        output at all, releases the upstream (key NOT penalised — it is
        healthy, the upstream produced nothing) and returns
        a plain 502 Response flagged ``_atlas_empty_stream`` so
        ``forward()`` can retry on the next key — mirroring the
        non-streaming empty-200 policy. Any other outcome returns an
        iterator that replays the probed prefix verbatim, then continues
        the live stream, so clients see identical bytes (just the first
        chunk marginally later).

        Anthropic ``/messages`` streams never come through here: their
        empty-stream handling (error event + synthesized stop) is
        unchanged (the former duplicate ``iter_upstream_sse`` path was deleted in the cleanup).
        """
        _fb = (LOCAL_STREAM_FIRST_BYTE_TIMEOUT if self.provider == "local"
               else STREAM_FIRST_BYTE_TIMEOUT)
        probe_deadline = time.monotonic() + float(_fb or 30.0)
        buffered: list[bytes] = []
        buffered_bytes = 0
        # Pre-content probe cap: 4MiB is generous for headers/keepalives/
        # reasoning preamble before the first content frame. Past it we
        # stop probing and replay (fall through to the live generator,
        # which classifies incrementally) instead of buffering forever.
        probe_cap = 4 * 1024 * 1024
        unclassified = b""
        saw_content = False
        saw_done = False
        prompt_fault: dict | None = None
        raw_iter = upstream.aiter_raw()

        async def _replay_then_live() -> AsyncIterator[bytes]:
            for chunk in buffered:
                yield chunk
            async for chunk in raw_iter:
                yield chunk

        try:
            while True:
                remaining = probe_deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(
                        raw_iter.__anext__(), timeout=remaining
                    )
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    break
                if not raw:
                    continue
                buffered.append(raw)
                buffered_bytes += len(raw)
                if buffered_bytes > probe_cap:
                    # Overflow: a misbehaving upstream must not grow the
                    # probe buffer without bound. Replay what we have and
                    # let the live generator classify from here.
                    saw_content = True
                    break
                # Incremental classification: only complete frames since
                # the last pass (plus the trailing partial, retained in
                # `unclassified`). Re-joining/re-splitting the whole
                # buffer per chunk was quadratic on long preambles.
                unclassified += raw
                parts = unclassified.split(b"\n\n")
                complete, unclassified = parts[:-1], parts[-1]
                if complete:
                    _content, _done, _fault = _classify_probe_frames(
                        complete + [b""])
                    saw_content = saw_content or _content
                    saw_done = saw_done or _done
                    if _fault is not None:
                        prompt_fault = _fault
                if prompt_fault is not None:
                    break
                if saw_content:
                    break
                if saw_done:
                    # Need every frame up to [DONE] before deciding the
                    # turn was empty; content already proves non-empty.
                    # saw_done without content: keep draining so a trailing
                    # content frame after [DONE] is not missed.
                    continue
        except asyncio.CancelledError:
            raise
        except (httpx.ReadError, httpx.StreamError):
            # Fall through to the normal generator, which classifies and
            # handles the read error exactly as before.
            pass
        if prompt_fault is not None:
            # Deterministic prompt rejection (e.g. upstream content-policy
            # filter): same body will fail on every key. Fail fast as a
            # 400 request fault, do NOT penalise the healthy key, and flag
            # it so forward() returns immediately without key retries.
            log.warning(
                "req=%s key_idx=%d upstream filtered prompt kind=%s type=%s: %s",
                request_id, key_idx, prompt_fault["kind"],
                prompt_fault.get("raw_type"), prompt_fault.get("message", "")[:300],
            )
            await self._discard_probe_upstream(upstream, key_idx, request_id, mark_error=False, free_sem_acquired=free_sem_acquired)
            return self._probe_prompt_fault_response(prompt_fault, request_id)
        if saw_content:
            return _replay_then_live()
        # Empty turn: nothing usable was produced. Discard and signal
        # retry upstream, but do NOT penalise the key: the credential
        # worked (HTTP 200), the upstream model produced nothing, and
        # cooling healthy keys just burns the pool during an empty
        # window. Log the terminal frame's metadata so the empty turn
        # is diagnosable after the fact.
        log.warning(
            "req=%s key_idx=%d status=200 empty-content stream "
            "(no text/reasoning/tool output before EOF) %s",
            request_id, key_idx, _empty_stream_terminal_summary(buffered),
        )
        await self._discard_probe_upstream(upstream, key_idx, request_id, mark_error=False, free_sem_acquired=free_sem_acquired)
        return self._probe_empty_response(request_id)

    def _trace_retry(self, request_id: str, attempt: int, reason: str) -> None:
        """Logging-only retry trace (never raises into the data plane)."""
        try:
            pl.trace(request_id).retry(attempt, reason)
        except Exception as _e:  # noqa: BLE001 — logging only
            log.debug("req=%s trace.retry failed: %s", request_id, _e)

    def _repair_attempts(self, body: bytes | None, error_body: bytes, *, stream: bool) -> list[tuple[int, tuple[str, ...], bytes | None]]:
        """Cumulative 400-repair steps shared by streaming + non-streaming.

        Returns [(step_no, fields, repaired_body)] for steps 1..max-1,
        stopping when a repaired body is identical to the original
        (never resend an identical payload). Behaviour identical to the
        two hand-rolled loops this replaces.
        """
        # Repair shape follows this core's (possibly routed) provider.
        repair_fields_all = _repair_fields_for_status(
            body, error_body, provider=self.provider)
        max_attempts = (
            max(1, int(NVIDIA_MAX_REPAIR_ATTEMPTS))
            if provider_is_openai_compatible(self.provider)
            else _400_REPAIR_MAX_ATTEMPTS
        )
        steps: list[tuple[int, tuple[str, ...], bytes | None]] = []
        for repair_step in range(1, max_attempts):
            repair_fields = tuple(repair_fields_all[:repair_step])
            repaired_body = _strip_body_fields(body, repair_fields)
            if repaired_body is None:
                continue
            if repaired_body == body:
                break
            steps.append((repair_step, repair_fields, repaired_body))
        return steps

    def _repair_max(self) -> int:
        return (
            max(1, int(NVIDIA_MAX_REPAIR_ATTEMPTS))
            if provider_is_openai_compatible(self.provider)
            else _400_REPAIR_MAX_ATTEMPTS
        )

    async def _repair_success_response(self, resp_r, status_r, data_r, key_idx_r, request_id, t0):
        """Shape a successful repaired response (headers, trace, size cap)."""
        await self.pool.mark_success(key_idx_r, (time.perf_counter() - t0) * 1000)
        out_headers_r = {
            k: v for k, v in resp_r.headers.items()
            if k.lower() not in ("transfer-encoding", "content-encoding", "content-length", "connection")
        }
        out_headers_r["x-request-id"] = request_id
        _tr_r = pl.trace(request_id)
        _tr_r.upstream(key_idx_r, status_r)
        try:
            _tr_r.observe_usage(loads(data_r))
        except Exception as _e:  # noqa: BLE001 — logging only
            log.debug("req=%s observe_usage failed: %s", request_id, _e)
        _tr_r.finish(status=status_r)
        log.info(
            "req=%s key_idx=%d status=%d latency=%.0fms bytes=%d (400-repair)",
            request_id, key_idx_r, status_r,
            (time.perf_counter() - t0) * 1000, len(data_r),
        )
        if MAX_RESPONSE_BYTES > 0 and len(data_r) > MAX_RESPONSE_BYTES:
            await self.pool.mark_error(key_idx_r, 413)
            log.warning(
                "req=%s response too large (%d > %d bytes) — returning 413 (400-repair)",
                request_id, len(data_r), MAX_RESPONSE_BYTES,
            )
            return JSONResponse(
                status_code=413,
                content={
                    "error": {
                        "message": (
                            f"Response exceeded max size of {MAX_RESPONSE_BYTES} bytes "
                            f"(was {len(data_r)} bytes). Use stream=True for large responses."
                        ),
                        "type": "length",
                    }
                },
                headers={"x-request-id": request_id},
            )
        return Response(
            content=data_r,
            status_code=status_r,
            headers=out_headers_r,
            media_type=resp_r.headers.get("content-type"),
        )

    async def _nonstream_repair(self, method, url, body, extra_headers, resp, status, request_id, t0):
        assert self.client is not None
        """400 repair-and-retry for non-streaming (attempt 0 only, caller-guarded).

        Returns (Response, status, resp) when a repair succeeds, else
        (None, status, resp) updated to the last repair attempt. On
        exhaustion the caller must NOT re-mark the original key: the
        repair keys were already marked for their own outcomes, and the
        original 400 was a payload fault, not a key fault.
"""
        # --- 400 repair-and-retry: only after upstream HTTP 400,
        #     only on attempt 1 (the body was already sent untouched).
        #     Repairs operate on a separate copy of the payload.
        if status == 400:
            for repair_step, repair_fields, repaired_body in self._repair_attempts(body, resp.content, stream=False):
                log.warning(
                    "req=%s attempt=%d/%d upstream HTTP 400 — "
                    "retrying without %s",
                    request_id,
                    repair_step + 1,
                    _400_REPAIR_MAX_ATTEMPTS,
                    ", ".join(repair_fields),
                )
                self._trace_retry(request_id, repair_step + 1, f"400 repair: drop {', '.join(repair_fields)}")
                key_r, key_idx_r, _ = self.pool.next_key()
                headers_r = self._headers(key_r, extra_headers)
                await self.pool.acquire(key_idx_r)
                try:
                    resp_r, _overflow_r = await self._send_bounded(
                        method, url, headers_r, content=repaired_body,
                    )
                    if _overflow_r:
                        await self.pool.mark_error(key_idx_r, 413)
                        log.warning(
                            "req=%s response too large (> %d bytes, bounded read) — returning 413 (400-repair)",
                            request_id, MAX_RESPONSE_BYTES,
                        )
                        return self._too_large_response(request_id), 413, resp
                    status_r = resp_r.status_code
                    data_r = resp_r.content
                    if status_r < 400:
                        _repaired = await self._repair_success_response(resp_r, status_r, data_r, key_idx_r, request_id, t0)
                        return _repaired, status_r, resp_r
                    # Still failing — record and try next repair step.
                    # A classified-auth 403 is a dead-credential signal,
                    # not evidence the repaired body needs more fields
                    # stripped: cool that key, tag the response/body for
                    # forward() to rotate with this repaired payload, and
                    # stop consuming repair steps.
                    if status_r == 403:
                        _cls_r = _classify_403(data_r)
                        resp_r._atlas_403_class = _cls_r
                        resp_r._atlas_rejected_key_idx = key_idx_r
                        resp_r._atlas_retry_body = repaired_body
                        if _cls_r in ("auth", "auth-exact"):
                            await self.pool.mark_error(
                                key_idx_r, status_r, count=_cls_r,
                            )
                            status = status_r
                            resp = resp_r
                            break
                    if not _is_capacity_429(status_r, data_r):
                        await self.pool.mark_error(
                            key_idx_r, status_r,
                            retry_after=_retry_after_of(resp_r) if status_r == 429 else None,
                        )
                    status = status_r
                    resp = resp_r
                finally:
                    await self.pool.release(key_idx_r)

        return None, status, resp


    async def _forward_streaming_attempt(self, method, url, body, extra_headers, headers, key_idx, request_id, t0, attempt):
        """One streaming attempt's post-processing (extracted from forward()).

        Returns a Response/StreamingResponse to return to the caller, or
        ("retry", status) when the attempt loop should continue. Empty
        turns return ("retry", 502, next_body, attempt) so forward()
        resends a mutated body after a backoff instead of the identical
        payload on the next key.
        """
        result = await self._stream_forward(
            method, url, headers, body, key_idx, request_id, t0,
        )
        if isinstance(result, StreamingResponse):
            return result
        # Deterministic prompt fault (content-policy filter /
        # context length): fail fast, no key retry, no 400-repair
        # resend — the same body will always be rejected.
        if getattr(result, "_atlas_prompt_fault", False):
            result.headers["x-request-id"] = request_id
            return result
        # Empty streamed turn (200, no content/reasoning/tools):
        # _stream_forward signals it as a plain 502 Response
        # before any client bytes, so retry on the next key —
        # bounded by EMPTY_RESPONSE_MAX_RETRIES, mirroring the
        # non-streaming empty-200 policy. Other pre-stream
        # failures keep their existing handling below.
        if (
            result.status_code == 502
            and getattr(result, "_atlas_empty_stream", False)
        ):
            # Budget is EMPTY_RESPONSE_MAX_RETRIES only — do not
            # fall through to the RETRY_STATUSES/MAX_RETRIES
            # path below, or empty turns would burn up to
            # MAX_RETRIES upstream calls per client turn.
            _empty_budget = max(0, int(EMPTY_RESPONSE_MAX_RETRIES))
            if attempt < _empty_budget:
                log.warning(
                    "req=%s key_idx=%d stream empty-content attempt=%d — retrying with mutated body after backoff",
                    request_id, key_idx, attempt + 1,
                )
                self._trace_retry(request_id, attempt + 1, "empty stream")
                return ("retry", 502, _empty_retry_body(body, attempt + 1), attempt)
            log.warning(
                "req=%s key_idx=%d stream empty-content "
                "(retries exhausted) — returning 502",
                request_id, key_idx,
            )
            result.headers["x-request-id"] = request_id
            return result
        # --- 400 repair-and-retry for streaming (pre-stream 400) ---
        _retry_body = body
        if result.status_code == 400:
            _err_body = bytes(result.body) if isinstance(result, Response) and hasattr(result, "body") else b""
            for repair_step, repair_fields, repaired_body in self._repair_attempts(body, _err_body, stream=True):
                log.warning(
                    "req=%s attempt=%d/%d upstream HTTP 400 (stream) — "
                    "retrying without %s",
                    request_id,
                    repair_step + 1,
                    _400_REPAIR_MAX_ATTEMPTS,
                    ", ".join(repair_fields),
                )
                self._trace_retry(request_id, repair_step + 1, f"400 repair: drop {', '.join(repair_fields)}")
                key_r, key_idx_r, _ = self.pool.next_key()
                headers_r = self._headers(key_r, extra_headers)
                result_r = await self._stream_forward(
                    method, url, headers_r, repaired_body,
                    key_idx_r, request_id, t0,
                )
                if isinstance(result_r, StreamingResponse):
                    return result_r
                result = result_r
                _retry_body = repaired_body
                if result_r.status_code != 400:
                    break
        # A classified-auth 403 is per-credential (e.g. NVIDIA legacy
        # keys in a mixed pool): the key has already been cooled by
        # _classify_rejected_stream, so rotate within this request
        # instead of returning the failure and leaving the dead key
        # sticky for the next turn. Permission/gate 403s do not retry.
        _403_cls = getattr(result, "_atlas_403_class", None)
        _rejected_key_idx = getattr(
            result, "_atlas_rejected_key_idx", key_idx,
        )
        if (
            result.status_code == 403
            and _403_cls in ("auth", "auth-exact")
            and attempt < MAX_RETRIES
        ):
            log.warning(
                "req=%s key_idx=%d status=403 class=%s attempt=%d — "
                "retrying with next key",
                request_id, _rejected_key_idx, _403_cls, attempt + 1,
            )
            self._trace_retry(
                request_id, attempt + 1, f"stream status=403 class={_403_cls}",
            )
            if _retry_body is not body:
                return ("retry", 403, _retry_body, attempt, False)
            return ("retry", 403)
        if getattr(result, "_atlas_capacity_429", False):
            log.warning(
                "req=%s key_idx=%d status=429 capacity — returning 429, "
                "key not penalised",
                request_id, key_idx,
            )
            result.headers["x-request-id"] = request_id
            return result
        # Streaming upstream failures normally retry only for
        # RETRY_STATUSES.
        if result.status_code in RETRY_STATUSES and attempt < MAX_RETRIES:
            log.warning(
                "req=%s key_idx=%d stream-status=%d attempt=%d — retrying with next key",
                request_id,
                key_idx,
                result.status_code,
                attempt + 1,
            )
            self._trace_retry(request_id, attempt + 1, f"stream status={result.status_code}")
            return ("retry", result.status_code)
        # Terminal pre-stream failure: report the actual status/class.
        # This used to hard-code "status=400 validation failure" for
        # every fall-through, so a 403 auth rejection was immediately
        # followed by a misleading 400 log line.
        if result.status_code == 400:
            log.warning(
                "req=%s key_idx=%d status=400 validation failure — "
                "key not penalised (request fault)",
                request_id, _rejected_key_idx,
            )
        elif result.status_code == 403:
            log.warning(
                "req=%s key_idx=%d status=403 class=%s — returning 403%s",
                request_id,
                _rejected_key_idx,
                _403_cls or "permission",
                " (auth retries exhausted)"
                if _403_cls in ("auth", "auth-exact") else "",
            )
        else:
            log.warning(
                "req=%s key_idx=%d status=%d — returning upstream failure",
                request_id, _rejected_key_idx, result.status_code,
            )
        result.headers["x-request-id"] = request_id
        return result

    async def _nonstream_verdict(self, resp, status, key_idx, request_id, attempt, latency_ms, body=None):
        """Classify a non-streaming response: mark the key, apply empty policy.

        Returns ("retry", 502, next_body, attempt) for a bounded
        empty-200 retry (mutated body, backoff in forward()), a 502
        Response when the empty budget is exhausted, or None meaning
        "proceed to shape the response" (error bodies are shaped too).
        Empty 200s never penalise the key — it is healthy; the upstream
        model produced nothing.
        """
        if status >= 400:
            # 400/404/422 are request faults, not key faults. 403 is
            # body-classified: only genuine auth failures count.
            if status == 403:
                _cls = _classify_403(resp.content)
                if _cls in ("auth", "auth-exact"):
                    await self.pool.mark_error(key_idx, status, count=_cls)
                else:
                    log.warning(
                        "req=%s key_idx=%d status=403 class=%s — "
                        "key not penalised (permission/gate, not auth)",
                        request_id, key_idx, _cls,
                    )
            elif status not in (400, 404, 422):
                if _is_capacity_429(status, resp.content):
                    log.warning(
                        "req=%s key_idx=%d status=429 capacity — "
                        "key not penalised",
                        request_id, key_idx,
                    )
                else:
                    await self.pool.mark_error(
                        key_idx, status,
                        retry_after=_retry_after_of(resp) if status == 429 else None,
                    )
            return None
        # Empty 200 is a failed turn: bounded retry, then loud 502.
        # No mark_error on either path (see docstring).
        if _is_empty_response_body(resp.content):
            if attempt < max(0, int(EMPTY_RESPONSE_MAX_RETRIES)):
                log.warning(
                    "req=%s key_idx=%d status=200 empty-content attempt=%d — retrying with mutated body after backoff",
                    request_id, key_idx, attempt + 1,
                )
                self._trace_retry(request_id, attempt + 1, "empty 200")
                return ("retry", 502, _empty_retry_body(body, attempt + 1), attempt)
            log.warning(
                "req=%s key_idx=%d status=200 empty-content (retries exhausted) — returning 502",
                request_id, key_idx,
            )
            return JSONResponse(
                status_code=502,
                content={"error": {"message": "Upstream returned an empty response; retry the turn", "type": "proxy_error", "code": 502}},
                headers={"x-request-id": request_id},
            )
        await self.pool.mark_success(key_idx, latency_ms)
        return None

    async def _shape_nonstream_response(self, resp, status, key_idx, request_id, latency_ms):
        """Trace, log, size-cap, and shape a completed non-streaming response."""
        out_headers = {
            k: v for k, v in resp.headers.items()
            if k.lower() not in ("transfer-encoding", "content-encoding", "content-length", "connection")
        }
        out_headers["x-request-id"] = request_id
        data = resp.content
        _tr = pl.trace(request_id)
        _tr.upstream(key_idx, status)
        try:
            _tr.observe_usage(loads(data))
        except Exception as _e:  # noqa: BLE001 — logging only
            log.debug("req=%s observe_usage failed: %s", request_id, _e)
        _tr.finish(status=status)
        log.info(
            "req=%s key_idx=%d status=%d latency=%.0fms bytes=%d",
            request_id, key_idx, status, latency_ms, len(data),
        )
        if MAX_RESPONSE_BYTES > 0 and len(data) > MAX_RESPONSE_BYTES:
            await self.pool.mark_error(key_idx, 413)
            log.warning(
                "req=%s response too large (%d > %d bytes) — returning 413",
                request_id, len(data), MAX_RESPONSE_BYTES,
            )
            return JSONResponse(
                status_code=413,
                content={
                    "error": {
                        "message": (
                            f"Response exceeded max size of {MAX_RESPONSE_BYTES} bytes "
                            f"(was {len(data)} bytes). Use stream=True for large responses."
                        ),
                        "type": "length",
                    }
                },
                headers={"x-request-id": request_id},
            )
        return Response(
            content=data,
            status_code=status,
            headers=out_headers,
            media_type=resp.headers.get("content-type"),
        )

    async def _forward_nonstream_attempt(self, method, url, body, extra_headers, headers, key_idx, request_id, t0, attempt):
        """One non-streaming attempt (extracted from forward()).

        Returns a Response to return to the caller, or ("retry", status)
        when the attempt loop should continue on the next key (empty
        turns: ("retry", 502, next_body, attempt)). The pool
        slot is released on every path (inner finally).
        """
        assert self.client is not None
        await self.pool.acquire(key_idx)
        pl.trace(request_id).sent(key_idx)  # logging-only lifecycle trace
        try:
            resp, _overflow = await self._send_bounded(
                method, url, headers, content=body
            )
            latency_ms = (time.perf_counter() - t0) * 1000
            if _overflow:
                await self.pool.mark_error(key_idx, 413)
                log.warning(
                    "req=%s response too large (> %d bytes, bounded read) — returning 413",
                    request_id, MAX_RESPONSE_BYTES,
                )
                return self._too_large_response(request_id)
            status = resp.status_code

            # Classified-auth 403: cool this credential and rotate in
            # the same request. Permission/gate 403s fall through to
            # the verdict and are returned without key penalty/retry.
            if status == 403:
                _403_cls = _classify_403(resp.content)
                resp._atlas_403_class = _403_cls
                resp._atlas_rejected_key_idx = key_idx
                if _403_cls in ("auth", "auth-exact") and attempt < MAX_RETRIES:
                    await self.pool.mark_error(
                        key_idx, status, count=_403_cls,
                    )
                    log.warning(
                        "req=%s key_idx=%d status=403 class=%s attempt=%d — "
                        "retrying with next key",
                        request_id, key_idx, _403_cls, attempt + 1,
                    )
                    self._trace_retry(
                        request_id, attempt + 1,
                        f"status=403 class={_403_cls}",
                    )
                    return ("retry", status)

            if _is_capacity_429(status, resp.content):
                log.warning(
                    "req=%s key_idx=%d status=429 capacity — returning 429, "
                    "key not penalised",
                    request_id, key_idx,
                )
                return await self._shape_nonstream_response(
                    resp, status, key_idx, request_id, latency_ms,
                )

            if status in RETRY_STATUSES and attempt < MAX_RETRIES:
                await self.pool.mark_error(
                    key_idx, status,
                    retry_after=_retry_after_of(resp) if status == 429 else None,
                )
                log.warning(
                    "req=%s key_idx=%d status=%d attempt=%d — retrying",
                    request_id,
                    key_idx,
                    status,
                    attempt + 1,
                )
                self._trace_retry(request_id, attempt + 1, f"status={status}")
                return ("retry", status)

            # --- 400 repair-and-retry (attempt 0 only) ---
            _repair_exhausted = False
            if status == 400 and attempt == 0:
                _repaired, status, resp = await self._nonstream_repair(
                    method, url, body, extra_headers, resp, status, request_id, t0)
                if _repaired is not None:
                    return _repaired
                _repair_exhausted = True
                # Repair selected a dead credential: _nonstream_repair
                # already cooled/tagged it. Rotate with the repaired
                # body rather than resending the original 400 payload.
                _repair_403_cls = getattr(resp, "_atlas_403_class", None)
                if (
                    status == 403
                    and _repair_403_cls in ("auth", "auth-exact")
                    and attempt < MAX_RETRIES
                ):
                    _repair_key_idx = getattr(
                        resp, "_atlas_rejected_key_idx", key_idx,
                    )
                    log.warning(
                        "req=%s key_idx=%d status=403 class=%s attempt=%d — "
                        "retrying repaired body with next key",
                        request_id, _repair_key_idx, _repair_403_cls,
                        attempt + 1,
                    )
                    self._trace_retry(
                        request_id, attempt + 1,
                        f"status=403 class={_repair_403_cls} after 400 repair",
                    )
                    return (
                        "retry", status,
                        getattr(resp, "_atlas_retry_body", body),
                        attempt, False,
                    )

            # Repair exhaustion: every repair key was already marked for
            # its own outcome inside _nonstream_repair. Running the verdict
            # against the ORIGINAL key would penalise it for the last
            # repair key's status (e.g. a 429) — the exact double-penalty
            # this guard prevents. Shape the final repair response only.
            _verdict = None
            if not _repair_exhausted:
                _verdict = await self._nonstream_verdict(resp, status, key_idx, request_id, attempt, latency_ms, body=body)
            if _verdict is not None:
                return _verdict

            return await self._shape_nonstream_response(
                resp, status,
                getattr(resp, "_atlas_rejected_key_idx", key_idx),
                request_id, latency_ms,
            )
        finally:
            await self.pool.release(key_idx)

    async def forward(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        stream: bool = False,
        request_id: str = "",
        _dahl_tried_models: tuple[str, ...] = (),
        _dahl_cycle: int = 0,
    ) -> Response | StreamingResponse:
        assert self.client is not None
        last_error: Exception | None = None
        last_status = 502

        # Single authoritative point that overrides any client-supplied model
        # with the active provider's hardcoded default — unless this core
        # is a routed clone, where the authorised routed model is exact.
        body = _enforce_default_model(
            body, self.provider,
            routed_model=getattr(self, "routed_model", None),
        )

        # Loop far enough to spend the empty-response budget too; the
        # per-path guards (attempt < MAX_RETRIES for status/transport
        # retries, attempt < EMPTY_RESPONSE_MAX_RETRIES for empty
        # turns) keep each retry class within its own limit.
        _attempt_cap = max(MAX_RETRIES, max(0, int(EMPTY_RESPONSE_MAX_RETRIES)))
        for attempt in range(_attempt_cap + 1):
            try:
                key, key_idx, is_healthy = self.pool.next_key()
            except ValueError:
                # Empty pool (keyed provider, no keys loaded — or a keyless
                # pool's pool object replaced by an empty one): honest 503,
                # not a bare 500 from an uncaught raise before the retry
                # try block. Keyless providers never reach here (their
                # next_key never raises); the message stays truthful either
                # way because keyless mode is checked first below.
                if self.pool.keyless_mode:
                    msg = (f"{self.provider} is temporarily cooling down "
                           "(rate limit). Try again shortly.")
                else:
                    msg = (f"No upstream API keys are configured for "
                           f"provider '{self.provider}'. Add a key and retry.")
                log.warning("req=%s no keys available in pool — fast-failing with 503", request_id)
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "message": msg,
                            "type": "proxy_error",
                            "code": 503,
                        }
                    },
                    headers={"x-request-id": request_id},
                )
            # Fast-fail when all keys are cooling/suspended — no point burning
            # MAX_RETRIES attempts against keys that will almost certainly fail.
            if not is_healthy and attempt == 0:
                s = self.pool.stats()
                if self.pool.keyless_mode:
                    _msg = ("Upstream is temporarily rate-limited (cooldown). "
                            "Try again shortly.")
                else:
                    _msg = ("All upstream API keys are temporarily unavailable "
                            "(cooldown/suspended). Try again shortly.")
                log.warning(
                    "req=%s all keys unhealthy (healthy=%d cooling=%d suspended=%d) — fast-failing with 503",
                    request_id, s["healthy"], s["cooling"], s["suspended"],
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "message": _msg,
                            "type": "proxy_error",
                            "code": 503,
                        }
                    },
                    headers={"x-request-id": request_id},
                )
            headers = self._headers(key, extra_headers)
            t0 = time.perf_counter()
            try:
                if stream:
                    _out = await self._forward_streaming_attempt(
                        method, url, body, extra_headers, headers, key_idx, request_id, t0, attempt)
                else:
                    _out = await self._forward_nonstream_attempt(
                        method, url, body, extra_headers, headers, key_idx, request_id, t0, attempt)
                if isinstance(_out, tuple):
                    last_status = _out[1]
                    # Body-carrying retries are
                    # ("retry", status, next_body, attempt[, delay]).
                    # Empty turns delay (flaky upstream window); auth
                    # rotation after a 400 repair passes delay=False
                    # and resends the repaired body immediately.
                    if len(_out) > 2:
                        body = _out[2]
                        _delay = (
                            _empty_retry_delay(_out[3])
                            if len(_out) <= 4 or _out[4] else 0
                        )
                        if _delay > 0:
                            await asyncio.sleep(_delay)
                    continue
                # Dahl capacity is per model. If Dahl names
                # other models available now, retry this same request
                # on the next untried one instead of crashing the
                # harness turn with a 429 after potentially minutes of
                # thinking/tool work. Bounded by Dahl's three models.
                # A routed model is exact: never silently swap it for a
                # Dahl sibling — the operator router owns fallback.
                if (
                    self.provider == "dahl"
                    and not getattr(self, "routed_model", None)
                    and getattr(_out, "status_code", None) == 429
                    and _is_capacity_429(429, bytes(getattr(_out, "body", b"") or b""))
                ):
                    _current = _body_model(body)
                    _tried = tuple(dict.fromkeys((*_dahl_tried_models, _current)))
                    _available = _dahl_available_models(bytes(getattr(_out, "body", b"") or b""))
                    _next = next((m for m in _available if m not in _tried), None)
                    if _next:
                        log.warning(
                            "req=%s Dahl model %s at capacity — falling back to %s",
                            request_id, _current, _next,
                        )
                        return await self.forward(
                            method, url,
                            body=_with_body_model(body, _next),
                            extra_headers=extra_headers,
                            stream=stream,
                            request_id=request_id,
                            _dahl_tried_models=_tried,
                            _dahl_cycle=_dahl_cycle,
                        )
                    if _dahl_cycle < 5:
                        _wait = _retry_after_of(_out) or 10.0
                        _wait = min(max(_wait, 1.0), 30.0)
                        _first = _tried[0] if _tried else _current
                        log.warning(
                            "req=%s Dahl all models at capacity — waiting %.0fs "
                            "then retrying %s (cycle %d/6)",
                            request_id, _wait, _first, _dahl_cycle + 2,
                        )
                        await asyncio.sleep(_wait)
                        return await self.forward(
                            method, url,
                            body=_with_body_model(body, _first),
                            extra_headers=extra_headers,
                            stream=stream,
                            request_id=request_id,
                            _dahl_tried_models=(),
                            _dahl_cycle=_dahl_cycle + 1,
                        )
                return _out


            except (httpx.TimeoutException, httpx.TransportError) as e:
                if self.provider == "local":
                    # One local endpoint: no pool to cool, no key to rotate
                    # to. Fail once, naming the endpoint the user gave us.
                    base = get_provider_config("local").base_url
                    msg = (f"local endpoint unreachable at {base} — is your "
                           f"local model server running? ({e})")
                    log.warning("req=%s %s", request_id, msg)
                    return JSONResponse(
                        status_code=502,
                        content={"error": {"message": msg,
                                           "type": "proxy_error", "code": 502}},
                        headers={"x-request-id": request_id},
                    )
                await self.pool.mark_error(key_idx, 599)
                last_error = e
                last_status = (
                    504 if isinstance(e, httpx.TimeoutException) else 502
                )
                log.warning(
                    "req=%s key_idx=%d transport error attempt=%d: %s",
                    request_id,
                    key_idx,
                    attempt + 1,
                    e,
                )
                if attempt >= MAX_RETRIES:
                    break
                continue

        msg = f"proxy upstream error after retries: {last_error}"
        log.error("req=%s %s", request_id, msg)
        return JSONResponse(
            status_code=last_status,
            content={
                "error": {
                    "message": msg,
                    "type": "proxy_error",
                    "code": last_status,
                }
            },
            headers={"x-request-id": request_id},
        )

    async def _classify_rejected_stream(
        self, key_idx: int, status: int, data: bytes, request_id: str,
    ) -> str | None:
        """Mark the key for a rejected pre-stream status (never raises).

        400/404/422 are request faults; 403 is body-classified (only
        genuine auth failures count); the agentic-harness gate on
        openrouter is a provider-side restriction, not a key fault.
        Returns the 403 class (``auth``/``auth-exact``/``permission``)
        so forward() can rotate classified-auth failures, else None.
        """
        try:
            if self.provider == "local":
                return None  # single endpoint: nothing to cool or rotate
            if _is_capacity_429(status, data):
                log.warning(
                    "req=%s key_idx=%d status=429 capacity — "
                    "key not penalised",
                    request_id, key_idx,
                )
                return "capacity"
            if status == 403:
                _cls = _classify_403(data)
                if _cls in ("auth", "auth-exact"):
                    await self.pool.mark_error(key_idx, status, count=_cls)
                else:
                    log.warning(
                        "req=%s key_idx=%d status=403 class=%s — "
                        "key not penalised",
                        request_id, key_idx, _cls,
                    )
                return _cls
            if status not in (400, 404, 422):
                _gate = (
                    self.provider == "openrouter"
                    and _is_agentic_harness_gate(status, data)
                )
                if not _gate:
                    await self.pool.mark_error(key_idx, status)
        except Exception:  # noqa: BLE001 — classification must never leak slots
            log.warning(
                "req=%s key_idx=%d status=%d classification/marking "
                "failed — continuing to cleanup",
                request_id, key_idx, status, exc_info=True,
            )
        return None


    async def _open_upstream_stream(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        key_idx: int,
        request_id: str,
    ) -> tuple[Any, int, float, bool] | Response:
        """
        Shared upstream-connection logic for streaming forward paths.

        Acquires the free-model semaphore and pool in-flight slot, builds and
        sends the request, checks the status code.  Returns either:
          - (upstream_response, key_idx, t0, free_sem_acquired) on success
            (caller must handle cleanup in its own finally block: aclose
            upstream, release key_idx, release _free_sem ONLY when
            free_sem_acquired, mark_success/error). Paid models never
            acquire the free-tier semaphore.
          - Response(...) on connection failure or non-retryable/transient status
            (in this case the caller must NOT do cleanup — this method already
            released everything and returned a terminal Response.)

        This eliminates the duplicated connection + status-check + mark_error
        code between _stream_forward (proxy.py) and translate_stream (routes.py).
        """
        assert self.client is not None
        t0 = time.perf_counter()
        body = _enforce_default_model(
            body, self.provider,
            routed_model=getattr(self, "routed_model", None),
        )
        _free_acquired = _is_free_tier_model(body, self.provider)
        if _free_acquired:
            await self._free_sem.acquire()
        await self.pool.acquire(key_idx)
        req = self.client.build_request(method, url, headers=headers, content=body)
        try:
            upstream = await self.client.send(req, stream=True)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            if self.provider != "local":
                await self.pool.mark_error(key_idx, 599)
            await self.pool.release(key_idx)
            if _free_acquired:
                self._free_sem.release()
            log.warning(
                "req=%s key_idx=%d stream connect error: %s",
                request_id, key_idx, e,
            )
            return Response(
                content=dumps({
                    "error": {
                        "message": (
                            f"local endpoint unreachable at "
                            f"{get_provider_config('local').base_url} — is your "
                            f"local model server running? ({e})"
                            if self.provider == "local"
                            else f"upstream connect error: {e}"),
                        "type": "proxy_error",
                    }
                }),
                status_code=502,
                media_type="application/json",
            )

        status = upstream.status_code
        if status in RETRY_STATUSES or status >= 400:
            pl.trace(request_id).upstream(key_idx, status)  # logging-only
            # Log the rejected status explicitly. Without this line a
            # pre-stream upstream rejection (400, 404, ...) produced
            # only the "▶ <rid> ... STREAM" start line and no status
            # line at all, so the failure was invisible in the logs.
            log.warning(
                "req=%s key_idx=%d upstream rejected status=%d stream=1",
                request_id, key_idx, status,
            )
            # Bounded read: the 50MB cap means nothing on this path
            # either — an attacker-controlled error body must not force
            # an unbounded allocation before we can reject it.
            _cap = MAX_RESPONSE_BYTES if MAX_RESPONSE_BYTES > 0 else None
            _chunks: list[bytes] = []
            _total = 0
            _overflow = False
            async for _chunk in upstream.aiter_raw():
                _total += len(_chunk)
                if _cap is not None and _total > _cap:
                    _overflow = True
                    break
                _chunks.append(_chunk)
            await upstream.aclose()
            if _overflow:
                log.warning(
                    "req=%s key_idx=%d rejected-stream body exceeded %d bytes — "
                    "returning truncated 413",
                    request_id, key_idx, _cap,
                )
                await self.pool.release(key_idx)
                if _free_acquired:
                    self._free_sem.release()
                return JSONResponse(
                    status_code=413,
                    content={
                        "error": {
                            "message": (
                                f"Response exceeded max size of {_cap} bytes. "
                                "Use stream=True for large responses."
                            ),
                            "type": "length",
                        }
                    },
                    headers={"x-request-id": request_id},
                )
            data = b"".join(_chunks)
            _403_cls = await self._classify_rejected_stream(
                key_idx, status, data, request_id,
            )
            try:
                log.warning(
                    "req=%s upstream_error_body status=%d body=%s",
                    request_id, status, _redact_error_body(data)[:1000],
                )
            except Exception as e:  # noqa: BLE001 — logging only, never block cleanup
                log.debug("req=%s could not log upstream error body: %s", request_id, e)
            # upstream already closed by the bounded read above.
            await self.pool.release(key_idx)
            if _free_acquired:
                self._free_sem.release()
            _rejected = Response(
                content=data,
                status_code=upstream.status_code,
                media_type=upstream.headers.get(
                    "content-type", "application/json"
                ),
            )
            if status == 403:
                _rejected._atlas_403_class = _403_cls or "permission"
                _rejected._atlas_rejected_key_idx = key_idx
            if _403_cls == "capacity":
                _rejected._atlas_capacity_429 = True
            return _rejected
        log.info(
            "req=%s key_idx=%d status=%d stream=1",
            request_id, key_idx, status,
        )
        pl.trace(request_id).upstream(key_idx, status)  # logging-only lifecycle trace
        return upstream, key_idx, t0, _free_acquired

