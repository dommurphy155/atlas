"""FastAPI app, lifespan, and uvicorn entrypoint.

Run:
  python -m proxy.main
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import prettylog as _prettylog
from . import responses_api as _responses_api
from . import routes
from .config import (
    ATLAS_API_TOKEN,
    CORS_ORIGINS,
    FALLBACK_KEY_FILE,
    KEEPALIVE_EXPIRY,
    LISTEN_HOST,
    LISTEN_PORT,
    LOG_LEVEL,
    MAX_REQUEST_BYTES,
    PROVIDER,
    SYSTEM_PROMPT_OVERRIDE_FILE,
    VERSION,
    get_default_model,
    get_force_default_model,
    get_key_file,
    get_key_prefix,
    get_provider,
    get_provider_config,
    is_loopback_bind,
    log,
    reload_runtime_provider,
    reload_system_prompt_override,
)
from .keypool import KeyPool, load_keys
from .proxy import ProxyCore

# Cross-platform console encoding: configure streams before logging handlers attach.
for _console_stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_console_stream, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8", errors="backslashreplace")
        except (OSError, ValueError):
            pass

# Runtime wiring that used to run at import time (prettylog attach/mirror,
# uvloop.install) now runs from _configure_runtime(), called by main().
# Importing this module (tests, tooling) must not mutate global logging or
# the event-loop policy. _configure_runtime is idempotent.
_USE_UVLOOP = False
_RUNTIME_CONFIGURED = False


def _configure_runtime() -> None:
    """Attach pretty logging + mirror file; install uvloop off-Windows."""
    global _USE_UVLOOP, _RUNTIME_CONFIGURED
    if _RUNTIME_CONFIGURED:
        return
    _RUNTIME_CONFIGURED = True
    # Logging-only: swap the pretty formatter onto the existing root
    # handler(s), then mirror every line into proxy/logs/atlas-proxy.log.
    _prettylog.attach()
    _prettylog.mirror_file()
    # Optional high-performance event loop. uvloop is not supported on Windows.
    if sys.platform != "win32":
        try:
            import uvloop
            uvloop.install()
            _USE_UVLOOP = True
        except (ImportError, RuntimeError, ValueError):
            pass


def _provider_requires_key() -> bool:
    """True when the active provider serves through an API-key pool."""
    try:
        return get_provider_config().requires_key
    except KeyError:
        return True


def _load_provider_keys() -> list[str]:
    """Load keys from the provider-appropriate file.

    Returns keys from the active provider's key file. OpenRouter uses
    KEY_FILE, NVIDIA uses NV_KEY_FILE via the registry. Keyless providers
    (Kilo) have no key file to load — callers must check
    ``_provider_requires_key()`` first (lifespan does).
    """
    return load_keys(get_key_file(), get_provider())


# Public alias retained for the test-suite / external callers.
_load_active_keys = _load_provider_keys


def _reload_keys_for_provider() -> list[str]:
    """Reload keys for the ACTIVE provider's own key file.

    Never reads another provider's file (KEY_FILE is the OpenRouter path
    — sending those keys to a different upstream would be a credential
    leak). OpenRouter keeps its historical FALLBACK_KEY_FILE behaviour.
    """
    keys = load_keys(get_key_file(), get_provider())
    if not keys and get_provider() == "openrouter":
        keys = load_keys(FALLBACK_KEY_FILE)
        if keys:
            log.warning(
                "Primary keys file missing – using fallback %s (%d keys)",
                FALLBACK_KEY_FILE,
                len(keys),
            )
    return keys


@asynccontextmanager
async def lifespan(app: FastAPI):
    _keyless = not _provider_requires_key()

    # --- Shuffle key file in-place before pool construction (startup only) ---
    # Randomises key order so fresh boots don't hammer the same keys in
    # sequence after repeated local testing/restarts.
    # Pure-Python (replaces `shuf`) so it works on macOS too.
    # Keyless providers have no key file — skip entirely. Always the
    # ACTIVE provider's file (KEY_FILE is the OpenRouter path).
    _key_file = get_key_file()
    if not _keyless:
        try:
            import random
            with open(_key_file, encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
            random.shuffle(lines)
            tmp = Path(str(_key_file) + ".tmp")
            # Create the temp file owner-only. A plain open() takes the mode from
            # the umask (0644 here), and os.replace() carries that mode onto the
            # real key file — leaving pooled credentials world-readable.
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(lines) + "\n")
            os.replace(tmp, _key_file)
            os.chmod(_key_file, 0o600)
        except FileNotFoundError:
            pass  # no key file yet — pool starts empty and hot-reloads
        except Exception as e:
            log.warning("key-file shuffle failed (non-fatal): %s", e)

    if _keyless:
        # Keyless provider (Kilo): no keys to load, no pool, no reloader.
        # next_key() returns the keyless identity; retry/cooldown machinery
        # applies to the single anonymous identity.
        pool = KeyPool.keyless()
        log.info("Keyless provider %s — no API keys required (mode=keyless)", PROVIDER)
    else:
        keys = _reload_keys_for_provider()

        if not keys:
            log.warning(
                "No keys found yet. Expected file: %s (one %s key per line). "
                "Proxy will start and auto-load keys as they become available.",
                get_key_file(),
                get_key_prefix(),
            )
            keys = []  # Start with empty pool, will be populated

        pool_mode = "partial_sticky"
        log.info("Loaded %d %s keys (mode=%s)", len(keys), PROVIDER, pool_mode)
        pool = KeyPool(keys, mode=pool_mode) if keys else KeyPool([], mode=pool_mode)

        # For OpenRouter, preserve existing fallback behavior
        if PROVIDER == "openrouter" and not keys:
            fallback_keys = load_keys(FALLBACK_KEY_FILE)
            if fallback_keys:
                log.warning(
                    "Primary keys file missing – using fallback %s (%d keys)",
                    FALLBACK_KEY_FILE,
                    len(fallback_keys),
                )
                pool = KeyPool(fallback_keys)

    core = ProxyCore(pool, provider=PROVIDER)

    # Start background reloader. It also hot-applies runtime_provider.json
    # (provider/model switch without a restart), so it runs for keyless
    # providers too — switching AWAY from Kilo/local needs it alive.
    reload_task = asyncio.create_task(_reload_keys_periodically(pool, core))

    await core.start()
    # Primary wiring: app.state (handlers use get_proxy). The module
    # global is kept one release for external importers.
    app.state.proxy_core = core
    routes.proxy = core
    log.info(
        "Proxy listening on http://%s:%d  (keys=%d, healthy=%d, "
        "provider=%s, default_model=%s, force=%s)",
        LISTEN_HOST,
        LISTEN_PORT,
        pool.stats()["total"],
        pool.stats()["healthy"],
        PROVIDER,
        get_default_model(),
        get_force_default_model(),
    )
    yield
    reload_task.cancel()
    await core.stop()
    app.state.proxy_core = None
    routes.proxy = None
    log.info("Shutdown complete")


async def _reload_keys_periodically(pool: KeyPool, core: ProxyCore) -> None:
    """Periodically reload keys from file and update pool.

    Uses the active provider's key file (see _load_provider_keys). Also
    hot-reloads the system prompt override and runtime_provider.json:
    a provider/model switch (dashboard picker, `atlas switch`) applies
    live within one tick instead of restarting the proxy and dropping
    in-flight streams. The config flip, key-pool swap and
    core.provider assignment happen in one synchronous block (no await
    between), so no request can pair one provider's key with another
    provider's upstream.

    Change detection is content-based, not mtime-based: we compare the
    parsed key list against the pool's current keys.  This means rapid
    successive writes, preserved mtimes, or partial writes that happen
    to share a timestamp cannot leave the pool stale.
    """
    last_override_mtime = 0.0
    last_key_fingerprint: tuple | None = None  # (file_path, tuple_of_keys)

    while True:
        try:
            await asyncio.sleep(5)  # Check every 5 seconds

            override_file = Path(SYSTEM_PROMPT_OVERRIDE_FILE)
            if override_file.exists():
                omtime = override_file.stat().st_mtime
                if omtime > last_override_mtime:
                    last_override_mtime = omtime
                    reload_system_prompt_override()

            # Hot-apply provider/model switch — synchronous block, no
            # await between config flip, pool swap and core.provider.
            switch = reload_runtime_provider()
            if switch["changed"]:
                keyless = not _provider_requires_key()
                new_keys = [] if keyless else _reload_keys_for_provider()
                pool.swap_provider(new_keys, keyless=keyless)
                core.provider = switch["provider"]
                last_key_fingerprint = None
                log.info(
                    "Hot-switched to %s/%s (keys=%d, keyless=%s) — no restart",
                    switch["provider"], switch["model"],
                    pool.stats()["total"], keyless,
                )

            if pool.keyless_mode:
                continue

            # Provider-specific key file
            key_file_path = get_key_file()

            key_file = Path(key_file_path)
            if not key_file.exists():
                continue

            new_keys = _load_provider_keys()
            fingerprint = (key_file_path, tuple(new_keys))

            # Skip if nothing changed (content-based, not mtime)
            if fingerprint == last_key_fingerprint:
                continue
            last_key_fingerprint = fingerprint

            current_key_strs = [k.key for k in pool._keys]
            if new_keys and new_keys != current_key_strs:
                old_count = len(pool._keys)
                added, removed, kept = await pool.reload_keys(new_keys)
                log.info(
                    "Reloaded keys from %s (%d → %d keys, +%d/-%d/=%d kept)",
                    key_file_path,
                    old_count,
                    len(pool._keys),
                    added,
                    removed,
                    kept,
                )
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.error("Error reloading keys: %s", e)


app = FastAPI(
    title="OpenRouter Translation Proxy",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
    expose_headers=["x-request-id", "x-atlas-provider", "x-atlas-model"],
)

# FAIL-CLOSED BIND GUARD (audit fix): a non-loopback bind with no
# ATLAS_API_TOKEN would hand pooled upstream keys to anyone who can reach
# the port. Refuse to start in that combination instead of relying on an
# operator reading a comment. Loopback binds (the default) are unaffected.
if not is_loopback_bind(LISTEN_HOST) and not ATLAS_API_TOKEN:
    raise RuntimeError(
        f"refusing to bind proxy on non-loopback LISTEN_HOST={LISTEN_HOST!r} "
        "without ATLAS_API_TOKEN: the proxy serves pooled upstream keys and "
        "would be unauthenticated. Set ATLAS_API_TOKEN or bind 127.0.0.1."
    )


class _BodyTooLarge(Exception):
    pass


@app.middleware("http")
async def _request_body_cap(request, call_next):
    """Streamed inbound body cap (mirrors the dashboard middleware).

    Counts real bytes as the handler reads (Content-Length alone is
    spoofable/absent on chunked requests). Over-cap aborts the read with
    413 before the handler can buffer unbounded memory. 0 disables.
    """
    if MAX_REQUEST_BYTES <= 0 or request.method not in ("POST", "PUT", "PATCH"):
        return await call_next(request)
    # Content-Length fast path (reject before reading anything).
    _cl = request.headers.get("content-length")
    if _cl:
        try:
            if int(_cl) > MAX_REQUEST_BYTES:
                from fastapi.responses import JSONResponse as _JR0
                return _JR0(
                    status_code=413,
                    content={"error": {"message": "request body too large", "type": "invalid_request_error", "code": 413}},
                )
        except ValueError:
            pass
    original_receive = request.receive
    state = {"seen": 0, "overflow": False}

    async def _counting_receive():
        message = await original_receive()
        if message["type"] == "http.request":
            state["seen"] += len(message.get("body") or b"")
            if state["seen"] > MAX_REQUEST_BYTES:
                # Flag + raise: Starlette's JSON parser may translate the
                # raise into a 400 inside the handler; the flag is
                # re-checked after call_next so the 413 always wins
                # (mirrors dashboard.api.main body_size_limit).
                state["overflow"] = True
                raise _BodyTooLarge()
        return message

    request._receive = _counting_receive
    try:
        resp = await call_next(request)
    except _BodyTooLarge:
        from fastapi.responses import JSONResponse as _JR
        return _JR(
            status_code=413,
            content={"error": {"message": "request body too large", "type": "invalid_request_error", "code": 413}},
        )
    if state["overflow"]:
        from fastapi.responses import JSONResponse as _JR2
        return _JR2(
            status_code=413,
            content={"error": {"message": "request body too large", "type": "invalid_request_error", "code": 413}},
        )
    return resp


# No-op unless ATLAS_API_TOKEN is set: loopback clients (the Hermes plugin, the
# dashboard, the atlas CLI) always pass, and the default loopback bind means
# there is nothing to gate. Set a token the moment LISTEN_HOST is bound wider,
# because the proxy serves pooled keys with no other authentication.
if ATLAS_API_TOKEN:
    from .auth_gate import AuthGateMiddleware
    app.add_middleware(AuthGateMiddleware, token=ATLAS_API_TOKEN)
    log.info("auth gate enabled: non-loopback clients must present ATLAS_API_TOKEN")

app.include_router(routes.router)

app.include_router(_responses_api.router)


def _write_bound_port() -> None:
    """Record the actually-bound port for health checks (factory._health_url).

    Written to the canonical data dir (ATLAS_DATA_DIR-aware, mirroring
    runtime_pkg.base.data_dir) so npm installs and GitHub installs agree.
    Best-effort: a read-only data dir must never stop the proxy starting.
    """
    try:
        import os
        override = os.environ.get("ATLAS_DATA_DIR")
        if override:
            from pathlib import Path as _P
            data_dir = _P(override)
        else:
            from pathlib import Path as _P
            data_dir = _P(__file__).resolve().parent.parent / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "bound_port").write_text(str(LISTEN_PORT), encoding="utf-8")
    except OSError:
        pass


def main() -> None:
    _configure_runtime()
    _write_bound_port()
    import uvicorn

    # Pass the app object, not "proxy.main:app" — the string form makes uvicorn
    # re-import this module while __main__ already ran it, double-executing all
    # module-level setup (incl. logging handlers).
    uvicorn.run(
        app,
        host=LISTEN_HOST,
        port=LISTEN_PORT,
        log_level=LOG_LEVEL.lower(),
        loop="uvloop" if _USE_UVLOOP else "asyncio",
        http="auto",
        timeout_keep_alive=int(KEEPALIVE_EXPIRY),
        access_log=False,
    )


if __name__ == "__main__":
    main()
