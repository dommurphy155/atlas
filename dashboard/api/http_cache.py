"""ETag / stale-while-revalidate JSON responses for dashboard GETs.

The dashboard polls a handful of read endpoints (overview, logs, live,
models, session list) and re-asks for the same payloads on every page
mount. Those payloads are frequently byte-identical between polls, so
each cacheable GET carries a strong ETag over its canonical JSON body:
a client revalidating with If-None-Match gets a bodyless 304 instead
of the full payload (the big win is the model catalogue and chat
session transcripts, which run to hundreds of KB).

Cache-Control is always ``private`` — every one of these payloads is
session-scoped and must never sit in a shared cache. ``max_age`` is
how long a browser may reuse the body without asking; the dashboard
client additionally keeps its own in-memory SWR copy (lib/api.ts), so
the HTTP values here are deliberately short for live data and longer
only for slow-moving catalogues. Auth endpoints use max_age=0
(must-revalidate): the ETag still saves the body, but a logged-out
browser can never be served a stale "authenticated" answer.
"""
from __future__ import annotations

import hashlib
import json

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response


def _canonical(payload) -> bytes:
    # jsonable_encoder first: exactly the encoding FastAPI applied to
    # these dicts before, so no payload shape changes under the cache.
    return json.dumps(
        jsonable_encoder(payload), sort_keys=True,
        separators=(",", ":"), ensure_ascii=False, default=str,
    ).encode("utf-8")


def etag_for(payload) -> str:
    return '"' + hashlib.sha256(_canonical(payload)).hexdigest()[:32] + '"'


def _matches(if_none_match: str, etag: str) -> bool:
    for candidate in (if_none_match or "").split(","):
        candidate = candidate.strip()
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == etag:
            return True
    return False


def cached_json(request: Request, payload, *, max_age: int,
                swr: int = 0, headers: dict | None = None) -> Response:
    """JSON response with ETag revalidation + private SWR headers.

    ``headers`` (e.g. a healed CSRF Set-Cookie on /auth/me) are sent on
    the 304 as well as the 200 — a revalidation must not lose them.
    """
    body = _canonical(payload)
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    if max_age > 0:
        cache_control = f"private, max-age={max_age}"
        if swr > 0:
            cache_control += f", stale-while-revalidate={swr}"
    else:
        cache_control = "private, max-age=0, must-revalidate"
    out = {
        "ETag": etag,
        "Cache-Control": cache_control,
        "Vary": "Cookie",
    }
    if headers:
        out.update(headers)
    if _matches(request.headers.get("if-none-match", ""), etag):
        return Response(status_code=304, headers=out)
    return Response(content=body, media_type="application/json", headers=out)
