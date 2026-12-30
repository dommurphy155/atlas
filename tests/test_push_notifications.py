"""Web Push (PWA closed-app notifications): RFC 8291 encryption vector,
VAPID JWT, subscription allowlist (SSRF guard), store CRUD, routes.

The encryption test uses the published RFC 8291 section 5 worked
example — a round-trip would only prove the module agrees with itself.
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from _chat_helpers import signed_in_client  # noqa: E402

from dashboard.api.services.chat import push  # noqa: E402


@pytest.fixture()
def store_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    return store


def _b64d(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# RFC 8291 Appendix A / section 5 published values.
RFC = {
    "plaintext": b"When I grow up, I want to be a watermelon",
    "as_private": "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw",
    "ua_public": ("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcx"
                  "aOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"),
    "salt": "DGv6ra1nlYgDCS1FRnbzlw",
    "auth_secret": "BTBZMqHH6r4Tts7J_aSIgg",
    "body": ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
             "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
             "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"),
}


def test_encrypt_payload_matches_rfc8291_vector():
    from cryptography.hazmat.primitives.asymmetric import ec

    ephemeral = ec.derive_private_key(
        int.from_bytes(_b64d(RFC["as_private"]), "big"), ec.SECP256R1())
    body = push.encrypt_payload(
        RFC["plaintext"], _b64d(RFC["ua_public"]), _b64d(RFC["auth_secret"]),
        salt=_b64d(RFC["salt"]), ephemeral_private=ephemeral)
    assert _b64e(body) == RFC["body"]
    assert len(body) == 144  # 86 header + 41 plaintext + 1 delimiter + 16 tag


def test_encrypt_payload_fresh_each_send():
    ua = _b64d(RFC["ua_public"])
    auth = _b64d(RFC["auth_secret"])
    assert push.encrypt_payload(b"same", ua, auth) != \
        push.encrypt_payload(b"same", ua, auth)


def _valid_keys() -> tuple[str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    return _b64e(public), _b64e(b"\x01" * 16)


@pytest.mark.parametrize("endpoint", [
    "https://web.push.apple.com/QABC123",          # iOS PWA
    "https://fcm.googleapis.com/fcm/send/abc",     # Chrome
    "https://updates.push.services.mozilla.com/wpush/v2/abc",  # Firefox
    "https://db5p.notify.windows.com/w/?token=abc",            # Edge
])
def test_validate_subscription_accepts_real_push_services(endpoint):
    p256dh, auth = _valid_keys()
    push.validate_subscription(endpoint, p256dh, auth)  # no raise


@pytest.mark.parametrize("endpoint", [
    "https://evil.example.com/push",               # unknown host (SSRF)
    "https://web.push.apple.com.evil.example.com/x",  # suffix trick
    "http://web.push.apple.com/x",                 # not https
    "https://127.0.0.1:8080/api/chat/settings",    # loopback
    "https://web.push.apple.com:8443/x",           # odd port
    "https://user:pass@web.push.apple.com/x",      # userinfo
    "",
])
def test_validate_subscription_rejects_everything_else(endpoint):
    p256dh, auth = _valid_keys()
    with pytest.raises(ValueError):
        push.validate_subscription(endpoint, p256dh, auth)


def test_validate_subscription_rejects_bad_keys():
    with pytest.raises(ValueError):
        push.validate_subscription(
            "https://web.push.apple.com/x", _b64e(b"\x04" * 10), _b64e(b"\x01" * 16))
    p256dh, _ = _valid_keys()
    with pytest.raises(ValueError):
        push.validate_subscription(
            "https://web.push.apple.com/x", p256dh, _b64e(b"\x01" * 8))


def test_vapid_key_generated_once_and_persisted(store_env):
    first = push.public_key()
    assert len(_b64d(first)) == 65
    assert push.public_key() == first  # never rotates under subscriptions
    # Private key must not leak through the settings surface.
    assert first not in json.dumps(store_env.get_settings())
    row = store_env.push_vapid()
    assert row["private_pem"] not in json.dumps(store_env.get_settings())


def test_vapid_authorization_jwt_verifies(store_env):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import (
        encode_dss_signature)

    private, public_b64 = push._vapid_keys()
    header = push._vapid_authorization(
        "https://web.push.apple.com/QABC", private, public_b64,
        subject="mailto:ops@example.com", expires=1893456000)
    assert header.startswith("vapid t=")
    token = header.split("t=", 1)[1].split(",", 1)[0]
    assert header.endswith(f"k={public_b64}")
    head, claims, sig = token.split(".")
    assert json.loads(_b64d(head)) == {"typ": "JWT", "alg": "ES256"}
    decoded = json.loads(_b64d(claims))
    assert decoded == {"aud": "https://web.push.apple.com",
                       "exp": 1893456000, "sub": "mailto:ops@example.com"}
    raw = _b64d(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"),
                               int.from_bytes(raw[32:], "big"))
    public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), _b64d(public_b64))
    public.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    assert serialization  # silence unused-import style checkers


def test_subscription_store_roundtrip_and_cap(store_env):
    p256dh, auth = _valid_keys()
    store_env.push_subscribe("https://web.push.apple.com/a", p256dh, auth)
    store_env.push_subscribe("https://web.push.apple.com/a", p256dh, auth)
    subs = store_env.push_subscriptions()
    assert len(subs) == 1 and subs[0]["p256dh"] == p256dh
    store_env.push_unsubscribe("https://web.push.apple.com/a")
    assert store_env.push_subscriptions() == []


def test_send_all_prunes_gone_and_counts(store_env, monkeypatch):
    p256dh, auth = _valid_keys()
    store_env.push_subscribe("https://web.push.apple.com/gone", p256dh, auth)
    store_env.push_subscribe("https://fcm.googleapis.com/fcm/send/ok",
                             p256dh, auth)
    monkeypatch.setattr(
        push, "send_one",
        lambda sub, payload, **kwargs:
            410 if "gone" in sub["endpoint"] else 201)
    result = push.send_all("Turn finished", "body", tag="t")
    assert result == {"sent": 1, "pruned": 1, "failed": 0}
    remaining = store_env.push_subscriptions()
    assert len(remaining) == 1 and "fcm" in remaining[0]["endpoint"]


def test_notify_async_respects_disabled_setting(store_env, monkeypatch):
    p256dh, auth = _valid_keys()
    store_env.push_subscribe("https://web.push.apple.com/a", p256dh, auth)
    store_env.set_settings({"notifications_enabled": "false"})
    called = []
    monkeypatch.setattr(push, "send_all", lambda *a, **k: called.append(a))
    push.notify_async("Turn finished", "body")
    assert called == []


def test_push_routes(store_env):
    client = signed_in_client("pw-Push-Test123!", step_up=False)
    key = client.get("/api/chat/push/key")
    assert key.status_code == 200
    assert len(_b64d(key.json()["public_key"])) == 65

    p256dh, auth = _valid_keys()
    bad = client.post("/api/chat/push/subscribe", json={
        "endpoint": "https://evil.example.com/x",
        "keys": {"p256dh": p256dh, "auth": auth}})
    assert bad.status_code == 400

    ok = client.post("/api/chat/push/subscribe", json={
        "endpoint": "https://web.push.apple.com/QABC",
        "keys": {"p256dh": p256dh, "auth": auth}})
    assert ok.status_code == 200 and ok.json()["subscriptions"] == 1

    gone = client.post("/api/chat/push/unsubscribe",
                       json={"endpoint": "https://web.push.apple.com/QABC"})
    assert gone.status_code == 200 and gone.json()["subscriptions"] == 0


def test_send_one_headers_high_urgency_topic_ttl(store_env, monkeypatch):
    """Finished/approval pushes must not sit in Apple's low-priority
    queue: high urgency, bounded TTL, and a Topic so a queued stale
    push for the same session is replaced by the newest."""
    import httpx

    captured = {}

    class Resp:
        status_code = 201

    def fake_post(endpoint, content=None, timeout=None,
                  follow_redirects=None, headers=None):
        captured.update(headers or {})
        captured["endpoint_host"] = endpoint.split("/")[2]
        return Resp()

    monkeypatch.setattr(httpx, "post", fake_post)
    p256dh, auth = _valid_keys()
    sub = {"endpoint": "https://web.push.apple.com/QABC",
           "p256dh": p256dh, "auth": auth}
    status = push.send_one(
        sub, {"title": "Claude Code finished", "body": "Anytime."},
        ttl=3600, urgency="high", topic=push._topic("atlas-turn-abc"))
    assert status == 201
    assert captured["Urgency"] == "high"
    assert captured["TTL"] == "3600"
    assert captured["Topic"] == push._topic("atlas-turn-abc")
    assert len(captured["Topic"]) <= 32
    assert captured["Content-Encoding"] == "aes128gcm"


def test_send_all_defaults_high_and_retries_transient(store_env, monkeypatch):
    p256dh, auth = _valid_keys()
    store_env.push_subscribe("https://web.push.apple.com/a", p256dh, auth)
    calls = []

    def flaky(sub, payload, **kwargs):
        calls.append((payload, kwargs))
        return 503 if len(calls) == 1 else 201

    monkeypatch.setattr(push, "send_one", flaky)
    monkeypatch.setattr(push.time, "sleep", lambda _s: None)
    result = push.send_all("Claude Code finished", "Anytime.",
                           tag="atlas-turn-abc")
    assert result == {"sent": 1, "pruned": 0, "failed": 0}
    assert len(calls) == 2  # one bounded retry, then success
    payload, kwargs = calls[0]
    assert kwargs["urgency"] == "high"
    assert kwargs["ttl"] == 3600
    assert kwargs["topic"] == push._topic("atlas-turn-abc")
    assert payload["title"] == "Claude Code finished"
    assert payload["renotify"] is True
    assert isinstance(payload["timestamp"], int)


def test_notification_wording_names_agent_not_app():
    from dashboard.api.services.chat.runtime import agent_label

    assert agent_label("claude") == "Claude Code"
    assert agent_label("codex") == "Codex"
    assert agent_label("opencode") == "OpenCode"
    assert agent_label("pi") == "Pi"
    assert agent_label("") == "Atlas"
    # The awkward iOS rendering was "Session completed / from Atlas";
    # titles are now "<Agent> finished|failed|needs approval".
    assert f"{agent_label('claude')} finished" == "Claude Code finished"
