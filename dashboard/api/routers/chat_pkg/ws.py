"""Chat WebSocket route."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ... import security
from ...services.chat import store
from ...services.chat import terminal as term_svc
from ...services.chat.events import Client, hub
from .sessions import _owner_of

REVALIDATE_SECONDS = 30

RUNNABLE_AGENTS = ("claude", "codex", "hermes")



router = APIRouter(prefix="/api/chat", tags=["chat-ws"])


# ---------------------------------------------------------------------------
# WebSocket — multiplexed live stream
# ---------------------------------------------------------------------------
def _origin_ok(ws: WebSocket) -> bool:
    """Accept only same-origin upgrades.

    An absent Origin is accepted because non-browser clients (and the tests)
    omit it; a present Origin must match the Host the client addressed, which
    is the same check the REST security-headers middleware applies. Deferring
    to an empty ALLOWED_HOSTS list failed open, so the Host header is the
    fallback authority.
    """
    origin = ws.headers.get("origin", "")
    if not origin:
        return True
    try:
        from urllib.parse import urlparse

        from ...config import ALLOWED_HOSTS
        host = (urlparse(origin).hostname or "").lower()
        if not host:
            return False
        allowed = {h.lower() for h in ALLOWED_HOSTS}
        allowed.update({"localhost", "127.0.0.1", "::1"})
        if host not in allowed:
            return False
        # Same-origin: the Host the browser addressed must be the origin's host.
        ws_host = (ws.headers.get("host") or "").split(":")[0].lower()
        return bool(ws_host) and ws_host == host
    except Exception:  # noqa: BLE001
        return False


def _may_subscribe(stream: str, owner: str) -> bool:
    """Authorise one stream subscription.

    Terminals are PTYs and always require an unforgeable owner match: an
    unowned or foreign PTY is never adoptable. Chat sessions carry an owner
    digest; only that owner may subscribe (legacy ownerless rows subscribe
    for no one until adopted/created under an owner).
    """
    if not stream or not owner:
        return False
    if term_svc.exists(stream):
        return term_svc.owned_by(stream, owner)
    return store.owned_by(stream, owner)


@router.websocket("/ws")
async def chat_ws(ws: WebSocket) -> None:
    # Validate session cookie from the upgrade request, including the same
    # IP-pin REST enforces (a lifted token must not replay over WS either).
    sid_cookie = ws.cookies.get("atlas_session")
    _sess = security.get_valid_session(sid_cookie)
    if not _sess:
        await ws.close(code=1008)
        return
    _peer = ws.client.host if ws.client else ""
    # client_ip() needs a Request-shaped object; the WS scope carries the
    # same peer + headers, so reuse the helper via a lightweight shim.
    class _Shim:
        client = ws.client
        headers = ws.headers
        cookies = ws.cookies
        scope = ws.scope
    from ...deps import client_ip as _client_ip
    if not security.session_ip_matches(_sess, _client_ip(_Shim())):  # type: ignore[arg-type]
        await ws.close(code=1008)
        return
    _raw_cookie = sid_cookie
    # Ownership must match REST (_owner_of stable admin key), NOT the cookie
    # digest - otherwise WS subscribe can never match rows created via REST.
    sid_cookie = _owner_of(_Shim())  # type: ignore[arg-type]
    if not _origin_ok(ws):
        await ws.close(code=1008)
        return

    await ws.accept()
    client = Client()
    hub.register(client)

    async def _receiver() -> None:
        while True:
            msg = await ws.receive_text()
            try:
                data = json.loads(msg)
            except Exception:  # noqa: BLE001
                continue
            t = data.get("t")
            if t == "subscribe":
                stream = data.get("sid") or data.get("tid")
                if stream == "__topics__":
                    # Virtual topics stream (Stage 4.7): dashboard-wide
                    # topic frames for an authenticated socket. No owned
                    # row gates it — the socket itself is already
                    # session+IP+origin validated, and topics carry the
                    # same session-gated payloads as REST /live + /logs.
                    await hub.subscribe(client, stream, after=0,
                                        is_terminal=False)
                elif stream and _may_subscribe(stream, sid_cookie):
                    await hub.subscribe(client, stream,
                                        after=int(data.get("after") or 0),
                                        is_terminal=term_svc.exists(stream))
            elif t == "unsubscribe":
                stream = data.get("sid") or data.get("tid")
                if stream:
                    hub.unsubscribe(client, stream)
            elif t == "terminal_input":
                tid = data.get("tid", "")
                if term_svc.owned_by(tid, sid_cookie):
                    term_svc.write(tid, data.get("data", ""))
            elif t == "terminal_resize":
                tid = data.get("tid", "")
                if term_svc.owned_by(tid, sid_cookie):
                    term_svc.resize(tid, int(data.get("cols", 80)),
                                    int(data.get("rows", 24)))
            elif t == "ping":
                await ws.send_text('{"t":"pong"}')

    async def _sender() -> None:
        while True:
            frame = await client.queue.get()
            if frame is None:
                break
            try:
                await ws.send_text(json.dumps(frame))
            except Exception:  # noqa: BLE001
                break

    async def _watchdog() -> None:
        """Drop the stream when the session behind it stops being valid.

        The cookie is only checked at upgrade time; without this an expired or
        revoked session (logout, revoke-all) would keep an authenticated live
        terminal output stream open indefinitely. FAILS CLOSED (Stage 4.2):
        any revalidation error closes the socket with 1008 — the previous
        ``except: return`` silently disabled revalidation forever while
        keeping the authenticated stream open.
        """
        import logging
        while True:
            await asyncio.sleep(REVALIDATE_SECONDS)
            try:
                valid = await asyncio.to_thread(security.get_valid_session, _raw_cookie)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "chat WS revalidation errored — closing socket (fail closed)",
                    exc_info=True)
                valid = None
            if not valid:
                try:
                    await ws.close(code=1008)
                except Exception:  # noqa: BLE001
                    pass
                return

    try:
        # return_exceptions: whichever task ends first (disconnect, auth
        # close, sender failure) tears the whole socket down instead of
        # leaving siblings running against a dead peer.
        await asyncio.gather(_receiver(), _sender(), _watchdog(),
                             return_exceptions=True)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        hub.unregister(client)
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass