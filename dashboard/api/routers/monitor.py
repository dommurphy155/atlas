"""Live monitoring + logs routes. Read-only, session-gated, rate-limited."""
from __future__ import annotations

from fastapi import APIRouter, Request

from ..deps import rate_limit_memory, require_session
from ..http_cache import cached_json
from ..services import log_service, proxy_client

router = APIRouter(prefix="/api", tags=["monitor"])


def _push_live() -> None:
    """Publish the current /live snapshot to topic subscribers (Stage 4.7).

    Best-effort: push is an optimisation over the REST authority, never
    a correctness dependency (clients keep a slow poll as safety net).
    """
    try:
        from ..services.chat.events import hub
        if not hub.has_topic_subscribers():
            return
        hub.publish_topic("live", {
            "requests": log_service.TAIL.requests(limit=120),
            "summary": log_service.TAIL.summary(),
            "errors": log_service.TAIL.recent_errors(30),
            # Same shape as GET /live: omitting proxy here overwrote
            # the page's REST proxy state with undefined every tick,
            # which read as a false "proxy down" (lane I QA).
            "proxy": proxy_client.live_summary(),
        })
    except Exception:  # noqa: BLE001
        pass


@router.get("/live")
def live(request: Request):
    require_session(request)
    rate_limit_memory(request, 300, window=60)  # split panes + Overview traffic poll
    log_service.poll()
    return cached_json(request, {
        "requests": log_service.TAIL.requests(limit=120),
        "summary": log_service.TAIL.summary(),
        "proxy": proxy_client.live_summary(),
    }, max_age=2, swr=15)


@router.get("/live/errors")
def live_errors(request: Request):
    require_session(request)
    rate_limit_memory(request, 300, window=60)
    log_service.poll()
    return cached_json(
        request, {"errors": log_service.TAIL.recent_errors(30)},
        max_age=2, swr=15)


def _push_logs() -> None:
    """Publish the newest log lines to topic subscribers (Stage 4.7)."""
    try:
        from ..services.chat.events import hub
        if not hub.has_topic_subscribers():
            return
        hub.publish_topic("logs", {
            "lines": log_service.TAIL.raw_lines(limit=250),
        })
    except Exception:  # noqa: BLE001
        pass


@router.get("/logs")
def logs(request: Request, level: str = "", q: str = "", limit: int = 200):
    require_session(request)
    rate_limit_memory(request, 300, window=60)  # split panes share one per-IP budget
    log_service.poll()
    limit = max(10, min(int(limit), 500))
    return cached_json(request, {
        "lines": log_service.TAIL.raw_lines(limit=limit, level=level, query=q),
        "levels": ["DEBUG", "INFO", "WARNING", "ERROR", "SUCCESS"],
    }, max_age=2, swr=15)
