"""Atlas Dashboard API entrypoint — independent process from the proxy.

Run:  .venv/bin/python -m dashboard.api.main
"""
from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as _StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from . import config as _config
from . import db
from .config import (
    ALLOWED_HOSTS,
    APP_HOST,
    APP_PORT,
    PUBLIC_TLS,
    SECURITY_CONTACT,
    WEB_DIST,
)
from .routers import (
    analytics,
    appearance,
    auth,
    config,
    git,
    harness,
    keys,
    models,
    monitor,
    room,
    security,
    system,
)
from .routers.chat_pkg import atlas as _chat_atlas
from .routers.chat_pkg import attachments as _chat_attachments
from .routers.chat_pkg import discovery as _chat_discovery
from .routers.chat_pkg import folders as _chat_folders
from .routers.chat_pkg import meta as _chat_meta
from .routers.chat_pkg import sessions as _chat_sessions
from .routers.chat_pkg import terminals as _chat_terminals
from .routers.chat_pkg import ws as _chat_ws
from .services import analytics_service, log_service


async def _topics_ticker() -> None:
    """Push /live + Logs snapshots to topic subscribers every 2s (Stage 4.7).

    Polling each REST endpoint on demand remains the authority; this
    ticker only feeds the WebSocket topic channel so Live/Logs pages
    can drop their 2-3s polls to a slow safety net. Failures are
    swallowed per-tick (push is best-effort) but never silently: the
    first failure logs, repeats are quiet.
    """
    import logging

    from .routers import monitor as _monitor
    logged = False
    tick = 0
    while True:
        await asyncio.sleep(2.0)
        tick += 1
        try:
            if tick % 30 == 0:  # ~60s: reap idle harness processes
                from .services.chat import runtime as _rt
                await _rt.reap_idle()
            from .services.chat.events import hub
            if not hub.has_topic_subscribers():
                continue  # nobody listening: build no snapshots at all
            # Sync pushes (log tail reads, snapshot building) run in a
            # worker thread: on the event loop they stalled every request
            # and WebSocket for their duration, every 2 seconds.
            await asyncio.to_thread(_monitor._push_live)
            await asyncio.to_thread(_monitor._push_logs)
            logged = False
        except Exception:  # noqa: BLE001
            if not logged:
                logging.getLogger(__name__).warning("topics ticker tick failed", exc_info=True)
                logged = True


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _startup()
    ticker = asyncio.create_task(_topics_ticker())
    # Delegation watcher: resume persisted watches from before the
    # restart (rows in atlas_delegation_watch) and follow them up.
    try:
        from .services.atlas import watcher as _watcher
        _watcher.ensure()
        _watcher.start_service()
    except Exception:  # noqa: BLE001 — never block boot on the watcher
        import logging
        logging.warning("delegation watcher start failed", exc_info=True)
    try:
        yield
    finally:
        try:
            from .services.atlas import watcher as _watcher
            await _watcher.stop_service()
        except Exception:  # noqa: BLE001
            pass
        ticker.cancel()
        try:
            await ticker
        except asyncio.CancelledError:
            pass
        await _shutdown_async()


app = FastAPI(
    title="Atlas Dashboard",
    version=_config.VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,  # Disable OpenAPI schema in production
    lifespan=_lifespan,
)


class _HeadMiddleware:
    """HEAD = GET without a body (RFC 9110), for every GET route.

    FastAPI/Starlette here registers GET routes as methods={"GET"} with
    no automatic HEAD, so probes 405'd. Rewriting the method at the
    ASGI edge covers current and future routes in one place; response
    headers (ETag, Content-Length, cache) pass through untouched and
    only body chunks are dropped. Non-HTTP scopes pass through.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "HEAD":
            await self.app(scope, receive, send)
            return
        scope = {**scope, "method": "GET"}

        async def send_no_body(message):
            if message["type"] == "http.response.body":
                message = {**message, "body": b"", "more_body": False}
                # A streaming GET may emit several body messages; the
                # first one terminates the HEAD response. Later chunks
                # are swallowed by the flag below.
                if getattr(send_no_body, "_done", False):
                    return
                send_no_body._done = True
            await send(message)

        await self.app(scope, receive, send_no_body)


app.add_middleware(_HeadMiddleware)

# ---------------------------------------------------------------------------
# CORS — explicitly disabled. Same-origin only. No cross-origin API access.
# The CSRF middleware + Host allowlist are the enforcement layer.
# CORSMiddleware is deliberately NOT added: this is stricter than preflight.
# Any cross-origin request is blocked at the origin-check middleware.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Content-Security-Policy (hardened)
# script-src 'self' + script-src-attr 'none' blocks all XSS vectors.
# style-src 'unsafe-inline' is required for React inline layout props
# (developer-controlled, not user input — minimal risk).
# upgrade-insecure-requests forces HTTPS when available.
# ---------------------------------------------------------------------------
CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "worker-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "script-src-attr 'none'; "
    "upgrade-insecure-requests;"
)

# ---------------------------------------------------------------------------
# Custom error pages (no stack traces, no info leak)
# ---------------------------------------------------------------------------
ERROR_PAGES = {
    400: ("Bad Request", "The request could not be understood."),
    401: ("Unauthorized", "Authentication is required to access this resource."),
    403: ("Forbidden", "You do not have permission to access this resource."),
    404: ("Not Found", "The requested resource could not be found."),
    405: ("Method Not Allowed", "This method is not allowed for the requested resource."),
    409: ("Conflict", "The request conflicts with the current state."),
    410: ("Gone", "This resource is no longer available."),
    413: ("Payload Too Large", "The request body exceeds the allowed limit."),
    415: ("Unsupported Media Type", "Mutating API requests must use application/json."),
    429: ("Too Many Requests", "Rate limit exceeded. Please try again later."),
    500: ("Internal Server Error", "An unexpected error occurred. Please try again."),
    502: ("Bad Gateway", "The upstream service is unavailable."),
    503: ("Service Unavailable", "The service is temporarily unavailable."),
}


def _error_response(status_code: int, detail: str = "") -> JSONResponse:
    title, default_msg = ERROR_PAGES.get(status_code, ("Error", "An error occurred."))
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": status_code,
                "title": title,
                "detail": detail or default_msg,
            }
        },
    )


# ---------------------------------------------------------------------------
# Middleware stack. Starlette executes @app.middleware LAST-registered FIRST
# (outermost), so definitions below run: security_headers (outermost, added
# last) -> csrf_protection -> body_size_limit -> request_id (innermost).
# Error responses from inner layers therefore still pass back through
# security_headers and carry CSP and friends.
# ---------------------------------------------------------------------------

@app.middleware("http")
async def request_id(request: Request, call_next):
    """Attach a request ID for correlation (X-Request-ID)."""
    rid = request.headers.get("x-request-id", "")
    if not rid:
        rid = secrets.token_hex(8)
    request.state.request_id = rid
    resp = await call_next(request)
    resp.headers["X-Request-ID"] = rid
    return resp


@app.middleware("http")
async def body_size_limit(request: Request, call_next):
    """Reject oversized bodies by counting streamed bytes (not the header).

    Trusting Content-Length alone let chunked bodies (no length header)
    bypass the limit entirely. Wrap receive() so the counter aborts with
    413 as soon as the real byte count passes the configured limit.
    """
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        # Composer attachment upload is the one large-body route
        # (25MB video as base64 JSON); everything else keeps the
        # tight global cap. Auth+CSRF+rate-limit still apply there.
        limit = (40 * 1024 * 1024
                 if request.url.path.endswith("/api/chat/attachments")
                 else 26 * 1024 * 1024
                 if request.url.path.endswith(
                     ("/api/chat/atlas/voice/transcribe",
                      "/api/chat/atlas/voice/transcribe/partial"))
                 else _config.MAX_BODY_BYTES)
        cl = request.headers.get("content-length")
        if cl:
            try:
                if int(cl) > limit:
                    return _error_response(413, "Request body too large")
            except ValueError:
                return _error_response(400, "Invalid Content-Length")
        original_receive = request.receive
        state = {"seen": 0, "overflow": False}

        class _BodyTooLarge(Exception):
            pass

        async def counting_receive():
            message = await original_receive()
            if message["type"] == "http.request":
                body = message.get("body") or b""
                state["seen"] += len(body)
                if state["seen"] > limit:
                    # Abort WHILE the handler is reading: raising here means
                    # the handler never finishes (and never executes its
                    # mutation). Starlette's JSON parser may translate the
                    # raise into a 400 on some paths; the overflow flag is
                    # re-checked after call_next and the 413 envelope wins.
                    state["overflow"] = True
                    raise _BodyTooLarge()
            return message

        request._receive = counting_receive
        try:
            resp = await call_next(request)
        except _BodyTooLarge:
            return _error_response(413, "Request body too large")
        except Exception:
            if state.get("overflow"):
                return _error_response(413, "Request body too large")
            raise
        # Starlette/FastAPI translate the in-handler raise into a 400
        # validation response *inside* the exception middleware, so the
        # exception never reaches us - but the overflow flag does. The
        # 413 envelope wins over any such 400 (evaluator-verified).
        if state.get("overflow"):
            return _error_response(413, "Request body too large")
        return resp
    return await call_next(request)


def _host_only(value: str) -> str:
    """Bare lowercase hostname from a Host header value.

    Handles bracketed IPv6 ("[::1]:8080" -> "::1", where split(":")[0]
    gave "["), ports, case ("LOCALHOST" -> "localhost") and a trailing
    root dot. Returns "" for empty/unparseable input.
    """
    host = (value or "").strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end > 0 else ""
    return host.split(":")[0].rstrip(".")


@app.middleware("http")
async def csrf_protection(request: Request, call_next):
    """Reject cross-origin / non-JSON state-changing requests.

    Localhost is reachable from any browser tab, so these headers are
    checked here rather than trusting browser SameSite behaviour alone:

    * Origin present -> its host must match the addressed Host
      (same-origin), not merely be allowlisted. A cross-origin page
      cannot forge Origin, and a same-host page is our own SPA.
    * Sec-Fetch-Site present and == "cross-site" -> reject outright.
    * Body-bearing API mutations must be application/json. Simple
      cross-origin requests (form posts, text/plain fetches) cannot set
      a JSON content type without a CORS preflight, which we never
      grant — so smuggled bodies die here with 415 before any handler.
      Requests without Origin (curl, tests, same-origin fetch always
      sends one for POST) still need the JSON type when they carry a
      body; body-less POSTs (logout) are exempt only with no
      Content-Length/body.
    Requests without Origin and without a body fall through to the
    per-route require_csrf() double-submit check.
    """
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        fetch_site = (request.headers.get("sec-fetch-site") or "").lower()
        if fetch_site == "cross-site":
            return _error_response(403, "Cross-origin request blocked")
        origin = request.headers.get("origin")
        if origin:
            # urlparse().hostname lowercases and strips brackets/port.
            origin_host = (urlparse(origin).hostname or "").rstrip(".")
            req_host = _host_only(request.headers.get("host") or "")
            allowed = {_host_only(h) for h in ALLOWED_HOSTS}
            if origin_host not in allowed and origin_host not in ("localhost", "127.0.0.1", "::1", "testserver"):
                return _error_response(403, "Cross-origin request blocked")
            if req_host and origin_host != req_host and req_host != "testserver":
                return _error_response(403, "Cross-origin request blocked")
        if request.url.path.startswith("/api/"):
            ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
            clen = request.headers.get("content-length") or ""
            has_body = bool(clen and clen != "0") or "chunked" in (request.headers.get("transfer-encoding") or "").lower()
            if has_body and ctype != "application/json":
                # Deliberate single exception: Atlas voice upload is
                # multipart audio. Origin/Sec-Fetch checks above and
                # the per-route session+CSRF double-submit still gate
                # it; a cross-origin form cannot set the CSRF header.
                if not (request.url.path.endswith(
                        ("/api/chat/atlas/voice/transcribe",
                         "/api/chat/atlas/voice/transcribe/partial"))
                        and ctype == "multipart/form-data"):
                    return _error_response(
                        415, "Content-Type must be application/json")
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Host allowlist + security headers on every response."""
    host = _host_only(request.headers.get("host") or "")
    allowed = {_host_only(h) for h in ALLOWED_HOSTS}
    if allowed and host not in allowed and host not in ("", "testserver"):
        return _error_response(400, "Host not allowed")

    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = (
        "geolocation=(), microphone=(self), camera=(), "
        "payment=(), usb=(), magnetometer=(), gyroscope=(), "
        "accelerometer=(), autoplay=(), "
        "encrypted-media=(), fullscreen=(), gamepad=(), "
        "midi=(), picture-in-picture=(), publickey-credentials-get=(), "
        "screen-wake-lock=(), sync-xhr=(), xr-spatial-tracking=()"
    )
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    resp.headers["Cross-Origin-Embedder-Policy"] = "require-corp"
    resp.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    resp.headers["X-DNS-Prefetch-Control"] = "off"
    resp.headers["X-Download-Options"] = "noopen"
    resp.headers["X-XSS-Protection"] = "0"  # deprecated, but explicitly off
    if PUBLIC_TLS:
        resp.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains; preload"
        )
    # Hide server version
    if "server" in resp.headers:
        del resp.headers["server"]
    resp.headers["Server"] = "atlas"
    return resp


# ---------------------------------------------------------------------------
# Custom exception handlers (override FastAPI defaults — no stack traces)
#
# ONE envelope for every HTTP error (Stage 5.1): router-raised
# HTTPExceptions previously leaked FastAPI's {detail} shape while
# middleware errors used {error:{...}} — the frontend dual-parsed both.
# Handler-raised headers (429 Retry-After from the login flow) are
# preserved verbatim.
# ---------------------------------------------------------------------------


@app.exception_handler(_StarletteHTTPException)
async def http_error(request: Request, exc: _StarletteHTTPException):
    detail = exc.detail if isinstance(exc.detail, str) else ""
    resp = _error_response(exc.status_code, detail)
    for k, v in (exc.headers or {}).items():
        resp.headers[k] = v
    return resp


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # Standard envelope, NO echo of offending input (a mistyped password
    # field must never be reflected back).
    return _error_response(400, "The request data is invalid.")


@app.exception_handler(500)
async def internal_error(request: Request, exc):
    return _error_response(500)


# ---------------------------------------------------------------------------
# Security.txt (RFC 9116)
# ---------------------------------------------------------------------------
@app.get("/.well-known/security.txt", response_class=PlainTextResponse)
async def security_txt():
    return (
        f"Contact: mailto:{SECURITY_CONTACT}\n"
        "Expires: 2026-12-31T23:59:59.000Z\n"
        "Preferred-Languages: en\n"
        "Canonical: https://atlas.local/.well-known/security.txt\n"
        "Policy: https://atlas.local/security\n"
    )


# ---------------------------------------------------------------------------
# Startup / shutdown
# ---------------------------------------------------------------------------
def _harden_file_permissions() -> None:
    """Private-by-default files: umask 0077 + tighten existing logs.

    Dashboard/proxy/runtime logs can carry prompts, paths and key-shaped
    strings; created under a default 0022 umask they were world-readable
    on a shared box. The umask covers everything this process creates
    from now on (DB/WAL, backups, attachments, token); existing log
    files are chmodded 0600. The systemd unit also sets UMask=0077 so
    the append-mode dashboard.log is private from its first byte.
    """
    import os
    try:
        os.umask(0o077)
    except (AttributeError, OSError):  # Windows: ACLs, no umask
        pass
    for path in (_config.PROXY_LOG, _config.RUNTIME_LOG,
                 _config.DASHBOARD_LOG):
        try:
            if path.is_file() and not path.is_symlink():
                os.chmod(path, 0o600)
        except OSError:
            pass


def _startup() -> None:
    _harden_file_permissions()
    # Local-session token for the TUI (0600 in the data dir). Failure is
    # loud but not fatal: password login still works, and the endpoint
    # fails closed without a readable token file.
    try:
        from .deps import ensure_local_token
        ensure_local_token()
    except Exception:  # noqa: BLE001
        import logging
        logging.warning(
            "local-session token unavailable; TUI local login disabled "
            "until the data dir is writable", exc_info=True)
    db.init_db()
    log_service.bootstrap()
    log_service.poll()
    analytics_service.start_sampler()

    # Chat workspace tables (additive; created IF NOT EXISTS).
    try:
        from .services.chat import store as _chat_store
        _chat_store.init_chat_tables()
        # Multi-Agent Room tables (additive, same pattern).
        from .services.room import store as _room_store
        _room_store.init_room_tables()
        # Atlas Operator tables (additive, same pattern).
        from .services.atlas import store as _atlas_store
        _atlas_store.ensure()
        # A turn that died with the previous process must not leave its row
        # "active" forever — that would wedge the composer for that session.
        from .services.chat import runtime as _chat_runtime
        _reconciled = _chat_store.reconcile_active(
            exclude=set(_chat_runtime.running_ids()))
        _pruned = _chat_store.prune()
        if _pruned:
            import logging
            logging.info("pruned %d expired chat session(s)", _pruned)
        if _reconciled:
            import logging
            logging.warning("reconciled %d orphaned active chat session(s)",
                            _reconciled)
    except Exception:  # noqa: BLE001 — never block boot on chat
        import logging
        logging.warning("chat tables init failed", exc_info=True)

    from . import security
    from .config import AUDIT_HMAC_KEY, PUBLIC_TLS

    # Anchor any audit rows that predate the external anchor, so the first
    # verification after an upgrade has something to compare against.
    # A failure here must be LOUD, not swallowed: without the anchor the
    # chain's truncation detection is off, which is exactly the failure
    # mode the audit exists to catch.
    try:
        security.anchor_audit_chain()
    except Exception:  # noqa: BLE001
        import logging
        logging.warning(
            "audit chain anchoring failed; truncation detection degraded",
            exc_info=True)

    if not AUDIT_HMAC_KEY:
        import logging
        if PUBLIC_TLS:
            # Fail closed: a tamper-evident audit log is a hard requirement
            # for a publicly reachable admin surface.
            raise RuntimeError(
                "DASHBOARD_AUDIT_HMAC_KEY is not set but DASHBOARD_PUBLIC_TLS "
                "is enabled. Refusing to start without a tamper-evident audit "
                "chain; set a 32-byte key or disable public access."
            )
        logging.warning(
            "DASHBOARD_AUDIT_HMAC_KEY not set — audit chain not tamper-evident. "
            "Set a 32-byte key before exposing this instance."
        )


async def _shutdown_async() -> None:
    analytics_service.stop_sampler()
    # Reap any live PTY terminals and agent processes so nothing is orphaned.
    # Properly awaited on the running loop (the old sync handler called
    # asyncio.run() inside the event loop thread and the coroutine was
    # never awaited - agents could be orphaned at shutdown).
    try:
        from .services.chat import terminal as _term
        _term.kill_all()
    except Exception:  # noqa: BLE001 — a reaping failure must be visible
        import logging
        logging.warning("terminal reaping failed at shutdown", exc_info=True)
    try:
        from .services.chat import runtime as _rt
        await _rt.close_all()
    except Exception:  # noqa: BLE001
        import logging
        logging.warning("chat runtime close failed at shutdown", exc_info=True)


# ---------------------------------------------------------------------------
# Routers — every router requires session auth (except auth + security.txt)
# ---------------------------------------------------------------------------
app.include_router(auth.router)        # /auth/* — login, logout, status (public)
app.include_router(system.router)      # /overview, /system/* — session required
app.include_router(keys.router)        # /keys/* — session + CSRF (no reauth once logged in)
app.include_router(config.router)      # /config/* — session + CSRF (no reauth once logged in)
app.include_router(monitor.router)     # /live, /logs — session required
app.include_router(analytics.router)   # /analytics/* — session required
app.include_router(security.router)    # /security/* — session + CSRF (no reauth once logged in)
app.include_router(models.router)      # /models/* — session + CSRF (no reauth once logged in)
app.include_router(harness.router)     # /harness/* — session + CSRF (no reauth: agent setup)
app.include_router(appearance.router)  # /appearance — session + CSRF
app.include_router(git.router)         # /git/* — session + CSRF (mutations audited)
app.include_router(room.router)        # /room/* — Multi-Agent Room (session + CSRF)
app.include_router(_chat_sessions.router)  # /chat/sessions*
app.include_router(_chat_discovery.router)  # /chat/agents, /chat/commands
app.include_router(_chat_terminals.router)  # /chat/terminals*
app.include_router(_chat_folders.router)  # /chat/folders*
app.include_router(_chat_meta.router)       # /chat/notifications*, /chat/settings
app.include_router(_chat_ws.router)         # /chat/ws
app.include_router(_chat_attachments.router)  # /chat/attachments*, /chat/capabilities
app.include_router(_chat_atlas.router)        # /chat/atlas/* — operator brain/voice/controls


@app.get("/api/health")
def api_health() -> dict:
    """Health check — no auth required (load balancer probe)."""
    return {"status": "ok", "service": "atlas-dashboard"}


# ---------------------------------------------------------------------------
# Static frontend (served when built)
# ---------------------------------------------------------------------------

app.add_middleware(GZipMiddleware, minimum_size=1024)

def _accepted_encodings(header: str) -> dict:
    """Accept-Encoding -> {coding: q}. Malformed q reads as 0 (refused),
    never as accepted — serving br to a client that cannot decode it
    would blank the dashboard."""
    out = {}
    for part in (header or "").split(","):
        bits = [b.strip() for b in part.split(";")]
        if not bits or not bits[0]:
            continue
        q = 1.0
        for param in bits[1:]:
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        out[bits[0].lower()] = q
    return out


_STATIC_MEDIA_TYPES = {
    ".js": "text/javascript",
    ".css": "text/css",
    ".html": "text/html",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json",
}


def _static_file(request: Request, target, headers: dict,
                 precompress: bool = True):
    """Static file with build-time precompression + ETag revalidation.

    Serves the .br/.gz sibling of ``target`` when the client accepts
    it (vite.config precompress plugin). Brotli first: on the index
    bundle it is ~15% smaller than gzip-9, and because it is
    compressed once at build time the per-request CPU of the old
    GZipMiddleware pass disappears too. Identity otherwise —
    including Range requests, whose offsets are defined over the
    selected representation and must not be answered from a
    compressed file the client asked to slice (GZipMiddleware still
    covers identity statics + API JSON).

    Starlette's FileResponse sets an ETag but never answers
    If-None-Match, so the no-cache shell (and manifest/offline page)
    re-downloaded in full on every load. The ETag here is computed
    with Starlette's own formula over the SELECTED variant file, so
    identity/br/gz each revalidate against their own tag and a match
    is a bodyless 304.
    """
    import hashlib
    import mimetypes
    from pathlib import Path as _P

    from fastapi.responses import Response as _Response

    selected = _P(str(target))
    encoding = None
    if precompress and not request.headers.get("range"):
        accepted = _accepted_encodings(
            request.headers.get("accept-encoding", ""))
        for coding, suffix in (("br", ".br"), ("gzip", ".gz")):
            if accepted.get(coding, accepted.get("*", 0)) <= 0:
                continue
            variant = _P(str(target) + suffix)
            if variant.is_file():
                selected, encoding = variant, coding
                break
    try:
        stat = selected.stat()
    except OSError:
        return _error_response(404)
    etag = '"' + hashlib.md5(
        f"{stat.st_mtime}-{stat.st_size}".encode(),
        usedforsecurity=False).hexdigest() + '"'
    out = {**headers, "ETag": etag, "Vary": "Accept-Encoding"}
    if encoding:
        out["Content-Encoding"] = encoding
    if_none_match = request.headers.get("if-none-match", "")
    candidates = [c.strip().removeprefix("W/")
                  for c in if_none_match.split(",")]
    if etag in candidates or "*" in candidates:
        return _Response(status_code=304, headers=out)
    media_type = _STATIC_MEDIA_TYPES.get(
        _P(str(target)).suffix.lower())
    if media_type is None:
        media_type, _ = mimetypes.guess_type(str(target))
    return FileResponse(
        str(selected),
        media_type=media_type or "application/octet-stream",
        headers=out,
    )

if WEB_DIST.exists() and (WEB_DIST / "index.html").exists():
    # ONE asset path: a route with immutable caching for Vite's hashed
    # filenames (the old StaticFiles mount shadowed/duplicated it).
    @app.get("/assets/{asset_path:path}")
    async def _serve_asset(asset_path: str, request: Request):
        from pathlib import Path as _P

        target = (_P(str(WEB_DIST / "assets")) / asset_path).resolve()
        base = _P(str(WEB_DIST / "assets")).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            return _error_response(404)
        headers = {"Cache-Control": "public, max-age=31536000, immutable"}
        return _static_file(request, target, headers)

    @app.get("/{full_path:path}")
    def spa(full_path: str, request: Request):
        # API paths are a JSON 404, never the SPA shell. Bare "api"
        # (no trailing slash) slipped past startswith("api/") and
        # served index.html 200; the /atlas mount prefix is the same
        # namespace behind the subpath reverse proxy.
        if full_path in ("api", "atlas/api") or full_path.startswith(
                ("api/", "atlas/api/")):
            return _error_response(404)
        target = (WEB_DIST / full_path).resolve()
        if (
            full_path
            and target.is_file()
            and target.is_relative_to(WEB_DIST.resolve())
        ):
            # PWA control files must revalidate like the shell: a cached
            # sw.js would delay worker updates (browsers cap SW script
            # cache at 24h, but explicit no-cache makes updates land on
            # the next navigation), and a stale manifest would pin old
            # icons/name. MIME is guessed correctly by FileResponse
            # (application/manifest+json, text/javascript, image/png).
            # Service-Worker-Allowed pins the max scope to this mount
            # point so registration scope "./" is always permitted.
            if full_path in ("sw.js", "manifest.webmanifest", "index.html", "offline.html"):
                headers = {"Cache-Control": "no-cache, must-revalidate"}
                if full_path == "sw.js":
                    headers["Service-Worker-Allowed"] = "/"
                    # sw.js always identity: worker update checks are
                    # byte-compared, keep that path exactly as before
                    # (ETag revalidation still applies).
                    return _static_file(request, target, headers,
                                        precompress=False)
                return _static_file(request, target, headers)
            return _static_file(request, target, {})
        # The HTML shell must revalidate every load: it references the
        # current hashed bundles. Without this, a long-lived phone tab can
        # keep running a stale JS bundle forever (assets are immutable,
        # the shell must not be). User-confirmed: stale bundle = frozen chat.
        shell_headers = {"Cache-Control": "no-cache, must-revalidate"}
        return _static_file(request, WEB_DIST / "index.html", shell_headers)


def main() -> None:
    # SINGLE-WORKER INVARIANT (Stage 5.4): the dashboard is deliberately
    # single-process. The chat EventHub (in-memory rings/seq), the log
    # tailer, the analytics sampler and the pending-audit queue are
    # process-local; running --workers 2 would silently fork all of them
    # (split terminal state, forked audit chain). Never add workers here
    # without moving those onto shared state first. See THREAT_MODEL.
    import uvicorn
    uvicorn.run(app, host=APP_HOST, port=APP_PORT, log_level="info",
                server_header=False, workers=1)


if __name__ == "__main__":
    main()
