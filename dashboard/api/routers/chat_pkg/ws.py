"""Chat WebSocket route."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ... import security
from ...services.chat import store
from ...services.chat import runtime as agent_svc
from ...services.chat import terminal as term_svc
from ...services.chat.agents import RUNNABLE_AGENTS  # noqa: F401  (re-export, canonical registry)
from ...services.chat.events import Client, hub
from .sessions import _owner_of

REVALIDATE_SECONDS = 30
MAX_FRAME_CHARS = 262144        # inbound WS frame cap
MAX_TERMINAL_INPUT = 65536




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

    _send_lock = asyncio.Lock()

    async def _send(text: str) -> None:
        async with _send_lock:
            await ws.send_text(text)

    async def _receiver() -> None:
        while True:
            msg = await ws.receive_text()
            # Malformed frames must never crash the receiver: validate
            # shape/types and clamp every numeric before use. (A list
            # frame, int("x") cols, or a huge paste previously raised
            # out of the loop and killed the socket / blocked it.)
            if not isinstance(msg, str) or len(msg) > MAX_FRAME_CHARS:
                continue
            try:
                data = json.loads(msg)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            t = data.get("t")
            if not isinstance(t, str):
                continue
            if t == "subscribe":
                stream = data.get("sid") or data.get("tid")
                if not isinstance(stream, str) or not stream or len(stream) > 256:
                    continue
                after = data.get("after") or 0
                if isinstance(after, bool) or not isinstance(after, int):
                    continue
                after = max(0, min(after, 2**53))
                if stream == "__topics__":
                    await hub.subscribe(client, stream, after=0,
                                        is_terminal=False)
                elif _may_subscribe(stream, sid_cookie):
                    await hub.subscribe(client, stream, after=after,
                                        is_terminal=term_svc.exists(stream))
            elif t == "unsubscribe":
                stream = data.get("sid") or data.get("tid")
                if isinstance(stream, str) and stream:
                    hub.unsubscribe(client, stream)
            elif t == "terminal_input":
                tid = data.get("tid", "")
                payload = data.get("data", "")
                if (isinstance(tid, str) and isinstance(payload, str)
                        and len(payload) <= MAX_TERMINAL_INPUT
                        and term_svc.owned_by(tid, sid_cookie)):
                    # Off-loop: PTY write can block on a full buffer;
                    # sequential receiver keeps input ordering.
                    await asyncio.to_thread(term_svc.write, tid, payload)
            elif t == "terminal_resize":
                tid = data.get("tid", "")
                cols, rows = data.get("cols", 80), data.get("rows", 24)
                if (isinstance(tid, str)
                        and isinstance(cols, int) and not isinstance(cols, bool)
                        and isinstance(rows, int) and not isinstance(rows, bool)
                        and term_svc.owned_by(tid, sid_cookie)):
                    term_svc.resize(tid, max(10, min(cols, 500)),
                                    max(5, min(rows, 300)))
            elif t == "approval_response":
                # Same owner check as subscribe: only the session's
                # owner may answer its approval cards.
                stream = data.get("sid")
                approval_id = data.get("approval_id")
                decision = data.get("decision")
                if (isinstance(stream, str) and stream
                        and len(stream) <= 256
                        and isinstance(approval_id, str)
                        and 0 < len(approval_id) <= 128
                        and decision in ("allow", "always", "deny")
                        and _may_subscribe(stream, sid_cookie)):
                    await agent_svc.resolve_approval(
                        stream, approval_id, decision)
            elif t == "ping":
                await _send('{"t":"pong"}')

    async def _sender() -> None:
        while True:
            frame = await client.queue.get()
            if frame is None:
                break
            try:
                await _send(json.dumps(frame))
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

    tasks = [asyncio.create_task(coro) for coro in
             (_receiver(), _sender(), _watchdog())]
    try:
        # FIRST_COMPLETED + cancel the rest: gather() waited for ALL
        # tasks, so a disconnect (receiver ends) still hung teardown on
        # the sender queue and the 30s watchdog, leaking the hub client.
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        # Unregister FIRST and synchronously: if the outer task itself was
        # cancelled (client vanished), awaits in this finally may raise
        # CancelledError immediately, and hub cleanup must not depend on
        # them completing.
        hub.unregister(client)
        for task in tasks:
            task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=2)
        except BaseException:  # noqa: BLE001 - teardown must not escape
            pass
        try:
            await asyncio.wait_for(ws.close(), timeout=1)
        except BaseException:  # noqa: BLE001
            pass