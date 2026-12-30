"""Web Push for the dashboard PWA (RFC 8030 + 8291 + 8292).

The in-app bell and the page-level Notification constructor only work
while a tab is open (and the constructor does not exist at all on iOS).
This module is the closed-app path: the browser subscribes through its
push service, we store the subscription, and turn-finished / approval
events are POSTed to the push service encrypted end-to-end.

No new dependency: payload encryption (aes128gcm) and the VAPID JWT
are built on ``cryptography``, already pinned for the TOTP envelope.
The encryption is verified against the RFC 8291 section 5 test vector
in tests/test_push_notifications.py — a round-trip test would only
prove the module agrees with itself.

Security notes:
- Subscription endpoints are attacker-shaped input and we POST to
  them, so only real browser push services are accepted (allowlist
  below). Anything else is refused at subscribe time, which keeps
  this from becoming an SSRF cannon pointed at the LAN.
- The VAPID private key lives in its own table, never in
  chat_setting: get_settings() surfaces every setting to the client.
- Payloads carry title/body only, truncated; no keys, no prompts
  beyond the short notification body the bell already shows.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

from . import store

log = logging.getLogger("atlas.chat.push")
# The dashboard has no root logging config (uvicorn only configures its
# own loggers), so give push timing its own stderr handler or the
# info-level send records below would never reach the journal.
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False

# Browser push services. Exact hosts plus the Windows suffix (Edge
# endpoints are per-region subdomains of notify.windows.com).
_PUSH_HOSTS = {
    "web.push.apple.com",                 # Safari / iOS PWA
    "fcm.googleapis.com",                 # Chrome / Chromium
    "updates.push.services.mozilla.com",  # Firefox
}
_PUSH_HOST_SUFFIXES = (".notify.windows.com",)  # Edge

# VAPID "sub": a contact URI for the push service. Operators can point
# it at their own mailbox; the default is the project page.
_SUBJECT = os.environ.get("ATLAS_PUSH_SUBJECT", "https://github.com/dommurphy155/atlas")

MAX_PAYLOAD = 3000  # bytes of JSON; RFC 8291 ceiling is 3993


def _b64url_decode(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + pad)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def validate_subscription(endpoint: str, p256dh: str, auth: str) -> None:
    """Raise ValueError unless this is a plausible browser subscription."""
    if not endpoint or len(endpoint) > 2048:
        raise ValueError("bad endpoint")
    url = urlparse(endpoint)
    host = (url.hostname or "").lower()
    if url.scheme != "https" or url.username or url.password:
        raise ValueError("endpoint must be https")
    if url.port not in (None, 443):
        raise ValueError("endpoint port not allowed")
    if host not in _PUSH_HOSTS and not host.endswith(_PUSH_HOST_SUFFIXES):
        raise ValueError("unknown push service")
    try:
        ua_public = _b64url_decode(p256dh)
        auth_secret = _b64url_decode(auth)
    except Exception:
        raise ValueError("bad subscription keys") from None
    if len(ua_public) != 65 or ua_public[0] != 0x04:
        raise ValueError("bad p256dh key")
    if len(auth_secret) < 16:
        raise ValueError("bad auth secret")


# ---------------------------------------------------------------------------
# VAPID keys (generated once, persisted; rotating would orphan every
# existing subscription, so they are never regenerated while present)
# ---------------------------------------------------------------------------
def _vapid_keys() -> tuple[Any, str]:
    """(private_key, public_key_b64url), creating + storing on first use."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    row = store.push_vapid()
    if row is not None:
        private = serialization.load_pem_private_key(
            row["private_pem"].encode(), password=None)
        return private, row["public_b64"]
    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    public_b64 = _b64url_encode(public_raw)
    store.push_set_vapid(pem, public_b64)
    # A concurrent first-use may have won the insert; honour the stored
    # pair so the key we hand out always matches the key we sign with.
    row = store.push_vapid()
    if row is not None and row["public_b64"] != public_b64:
        private = serialization.load_pem_private_key(
            row["private_pem"].encode(), password=None)
        return private, row["public_b64"]
    return private, public_b64


def public_key() -> str:
    return _vapid_keys()[1]


def _vapid_authorization(endpoint: str, private: Any, public_b64: str,
                         subject: str = _SUBJECT,
                         expires: int | None = None) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import (
        decode_dss_signature)

    url = urlparse(endpoint)
    aud = f"{url.scheme}://{url.netloc}"
    header = {"typ": "JWT", "alg": "ES256"}
    claims = {"aud": aud, "exp": expires or int(time.time()) + 12 * 3600,
              "sub": subject}
    signing_input = ".".join(
        _b64url_encode(json.dumps(part, separators=(",", ":")).encode())
        for part in (header, claims))
    der = private.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    token = f"{signing_input}.{_b64url_encode(raw_sig)}"
    return f"vapid t={token}, k={public_b64}"


# ---------------------------------------------------------------------------
# Payload encryption (RFC 8291 aes128gcm, single record)
# ---------------------------------------------------------------------------
def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=length,
                salt=salt, info=info).derive(ikm)


def encrypt_payload(plaintext: bytes, ua_public: bytes, auth_secret: bytes,
                    *, salt: bytes | None = None,
                    ephemeral_private: Any | None = None) -> bytes:
    """Encrypt one push payload. salt/ephemeral are injectable only so
    the RFC test vector can pin the output byte-for-byte."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(plaintext) > 3993:
        raise ValueError("payload too large for one push record")
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), ua_public)
    ephemeral = ephemeral_private or ec.generate_private_key(ec.SECP256R1())
    as_public = ephemeral.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    shared = ephemeral.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(auth_secret, shared,
                b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    # RFC 8188: plaintext + 0x02 last-record delimiter, one record.
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + (4096).to_bytes(4, "big") + bytes([len(as_public)]) + as_public
    return header + ciphertext


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------
def _topic(tag: str) -> str:
    """RFC 8030 Topic: <=32 URL-safe chars. Hash the notification tag
    so a still-queued older push for the same session/approval is
    replaced by the newest one instead of arriving stale behind it."""
    digest = hashlib.sha256((tag or "atlas").encode()).digest()
    return _b64url_encode(digest)[:22]


def send_one(subscription: dict[str, Any], payload: dict[str, Any],
             ttl: int = 3600, urgency: str = "high",
             topic: str = "") -> int:
    """POST one encrypted push. Returns the push service status code."""
    import httpx

    endpoint = subscription["endpoint"]
    body = encrypt_payload(
        json.dumps(payload, separators=(",", ":")).encode()[:MAX_PAYLOAD],
        _b64url_decode(subscription["p256dh"]),
        _b64url_decode(subscription["auth"]))
    private, public_b64 = _vapid_keys()
    headers = {
        "Authorization": _vapid_authorization(endpoint, private, public_b64),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(max(0, ttl)),
        "Urgency": urgency,
    }
    if topic:
        headers["Topic"] = topic
    response = httpx.post(
        endpoint, content=body, timeout=10.0, follow_redirects=False,
        headers=headers)
    return response.status_code


def send_all(title: str, body: str = "", tag: str = "",
             url: str = "./#chat", urgency: str = "high",
             ttl: int = 3600, event_started: float | None = None) -> dict[str, int]:
    """Push to every stored subscription; prune ones the push service
    reports gone (404/410). Never raises — a dead push service must not
    take a chat turn down with it.

    Timing is logged per subscription (queue + request ms, status,
    urgency/ttl, host only — never the endpoint) so a delayed banner
    can be attributed to us vs the push service vs the device.
    Transient failures (429/5xx/network) get one bounded retry; the
    Topic/tag pair means a retry that duplicates an accepted push
    collapses into the same banner on the device."""
    started = event_started if event_started is not None else time.monotonic()
    payload = {"title": (title or "Atlas")[:120], "body": (body or "")[:300],
               "tag": tag or "atlas", "url": url,
               "timestamp": int(time.time() * 1000), "renotify": True}
    topic = _topic(payload["tag"])
    sent = pruned = failed = 0
    for sub in store.push_subscriptions():
        host = urlparse(sub["endpoint"]).hostname
        status: int | None = None
        attempts = 0
        for attempt in (1, 2):
            attempts = attempt
            request_started = time.monotonic()
            try:
                status = send_one(sub, payload, ttl=ttl, urgency=urgency,
                                  topic=topic)
            except Exception:  # noqa: BLE001 - logged, counted, move on
                status = None
                log.exception(
                    "push send failed host=%s attempt=%s urgency=%s ttl=%s "
                    "queue_ms=%s request_ms=%s", host, attempt, urgency, ttl,
                    int((request_started - started) * 1000),
                    int((time.monotonic() - request_started) * 1000))
            else:
                log.info(
                    "push sent host=%s status=%s attempt=%s urgency=%s "
                    "ttl=%s queue_ms=%s request_ms=%s", host, status,
                    attempt, urgency, ttl,
                    int((request_started - started) * 1000),
                    int((time.monotonic() - request_started) * 1000))
            transient = status is None or status == 429 or status >= 500
            if not transient or attempt == 2:
                break
            time.sleep(1.5)
        if status in (404, 410):
            store.push_unsubscribe(sub["endpoint"])
            pruned += 1
        elif status is not None and 200 <= status < 300:
            sent += 1
        else:
            if status is not None:
                log.warning("push service returned %s host=%s attempts=%s",
                            status, host, attempts)
            failed += 1
    return {"sent": sent, "pruned": pruned, "failed": failed}

def notify_async(title: str, body: str = "", tag: str = "",
                 urgency: str = "high", ttl: int = 3600) -> None:
    """Fire-and-forget push honouring the notifications setting.

    Atlas notifications are all time-sensitive (a finished turn the
    user is waiting on, a failure, an approval that expires), so the
    default urgency is high: "normal" lets Apple/FCM defer delivery
    to save battery, which reads as Atlas being slow."""
    event_started = time.monotonic()
    try:
        if store.get_settings().get("notifications_enabled", "true") != "true":
            return
        if not store.push_subscriptions():
            return
    except Exception:  # noqa: BLE001
        return
    threading.Thread(
        target=send_all, args=(title, body, tag),
        kwargs={"urgency": urgency, "ttl": ttl,
                "event_started": event_started}, daemon=True,
        name="atlas-push").start()
