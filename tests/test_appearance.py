"""Appearance API: GET/POST /api/appearance.

Pins the contract:
  * defaults (theme atlas, accent null, font geist, textSize 1, cursor
    default, glow 0.6, density comfortable) until first save;
  * POST persists in the dashboard DB (single row),
    partial updates preserve the rest, accent null clears;
  * unknown fields / bad enums / malformed accent / out-of-range
    numbers are 422 and save nothing;
  * session + CSRF gates.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Set env vars BEFORE any dashboard imports so config picks them up
os.environ["DASHBOARD_ALLOWED_HOSTS"] = "localhost,127.0.0.1,::1,testserver,testserver.local"
os.environ["DASHBOARD_PUBLIC_TLS"] = "0"

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from _chat_helpers import signed_in_client  # noqa: E402

PW = "pw-Long-Enough-1"
DEFAULTS = {
    "theme": "atlas",
    "accent": None,
    "font": "geist",
    "textSize": 1,
    "cursor": "default",
    "glow": 0.6,
    "density": "comfortable",
    "background": None, "surface": None, "text": None, "border": None,
    "diffAdd": None, "diffDel": None, "diffAddBg": None, "diffDelBg": None,
    "bubble": None, "codeBg": None, "success": None, "warning": None,
    "error": None, "info": None,
    "radius": 1, "sidebarWidth": 248, "motion": "full",
}


@pytest.fixture()
def client(_db_env):
    return signed_in_client(PW, step_up=True)


@pytest.fixture()
def anon(_db_env):
    from fastapi.testclient import TestClient

    from dashboard.api.main import app
    return TestClient(app)


def test_get_defaults(client):
    r = client.get("/api/appearance")
    assert r.status_code == 200, r.text
    assert r.json() == {"appearance": DEFAULTS}


def test_post_persists_and_partial_update_preserves(client):
    full = {
        "theme": "classic",
        "accent": "#A1B2C3",
        "font": "inter",
        "textSize": 1.1,
        "cursor": "block",
        "glow": 0.25,
        "density": "compact",
    }
    r = client.post("/api/appearance", json={"appearance": full})
    assert r.status_code == 200, r.text
    # Accent normalised to lowercase; the rest round-trips as sent.
    assert r.json() == {"appearance": {**DEFAULTS, **full, "accent": "#a1b2c3"}}

    # Persisted, not in-memory: a fresh read (and the service) agree.
    assert client.get("/api/appearance").json() == r.json()
    from dashboard.api.services import appearance_service
    assert appearance_service.read_state() == r.json()["appearance"]

    # Partial update: one field changes, the rest survive; null clears.
    r = client.post("/api/appearance",
                    json={"appearance": {"density": "spacious",
                                         "accent": None}})
    assert r.status_code == 200, r.text
    saved = r.json()["appearance"]
    assert saved["density"] == "spacious"
    assert saved["accent"] is None
    assert saved["theme"] == "classic"
    assert saved["textSize"] == 1.1


def test_boundary_values_accepted(client):
    for payload in ({"textSize": 0.85}, {"textSize": 1.2},
                    {"glow": 0}, {"glow": 1}, {"glow": 0.0}):
        r = client.post("/api/appearance", json={"appearance": payload})
        assert r.status_code == 200, (payload, r.text)


@pytest.mark.parametrize("payload", [
    {"theme": "neon-unicorn"},
    {"font": "comic-sans"},
    {"cursor": "banana"},
    {"density": "squished"},
    {"theme": 3},
    {"accent": "red"},
    {"accent": "#abc"},
    {"accent": "#a1b2c3d4"},
    {"accent": "a1b2c3"},
    {"accent": 0xA1B2C3},
    {"textSize": 0.84},
    {"textSize": 1.21},
    {"textSize": "1.1"},
    {"textSize": True},
    {"glow": -0.1},
    {"glow": 1.1},
    {"glow": "0.5"},
    {"glow": False},
    {"unknownField": 1},
])
def test_invalid_values_rejected_422_and_nothing_saved(client, payload):
    r = client.post("/api/appearance", json={"appearance": payload})
    assert r.status_code == 422, (payload, r.text)
    assert client.get("/api/appearance").json() == {"appearance": DEFAULTS}


@pytest.mark.parametrize("body", [
    {},
    {"appearance": None},
    {"appearance": "midnight"},
    {"appearance": [], "extra": 1},
    {"appearance": {}, "extra": 1},
    ["appearance"],
])
def test_malformed_bodies_rejected_422(client, body):
    r = client.post("/api/appearance", json=body)
    assert r.status_code == 422, (body, r.text)
    assert client.get("/api/appearance").json() == {"appearance": DEFAULTS}


def test_invalid_json_rejected_422(client):
    r = client.post("/api/appearance", content=b"{not json",
                    headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text


def test_auth_and_csrf_gates(client, anon):
    assert anon.get("/api/appearance").status_code in (401, 403)
    assert anon.post("/api/appearance",
                     json={"appearance": {}}).status_code in (401, 403)
    # Session without the CSRF header cannot mutate.
    client.headers.pop("x-csrf-token", None)
    assert client.post("/api/appearance",
                       json={"appearance": {}}).status_code == 403


def test_custom_colours_diff_and_layout(client):
    payload = {"diffAdd": "#00FF88", "diffDel": "#ff3355",
               "diffAddBg": "#00331a", "diffDelBg": "#330011",
               "background": "#101010", "bubble": "#4455ff",
               "radius": 1.5, "sidebarWidth": 300, "motion": "off",
               "font": "serif", "cursor": "grab"}
    r = client.post("/api/appearance", json={"appearance": payload})
    assert r.status_code == 200, r.text
    saved = r.json()["appearance"]
    assert saved["diffAdd"] == "#00ff88"  # normalised lowercase
    assert saved["diffDelBg"] == "#330011"
    assert saved["radius"] == 1.5 and saved["sidebarWidth"] == 300
    assert saved["motion"] == "off"
    # Clearing one colour back to theme leaves the rest.
    r = client.post("/api/appearance", json={"appearance": {"diffAdd": None}})
    assert r.json()["appearance"]["diffAdd"] is None
    assert r.json()["appearance"]["diffDel"] == "#ff3355"
    for bad in ({"diffAdd": "green"}, {"radius": 2.5},
                {"sidebarWidth": 100}, {"motion": "wild"}):
        r = client.post("/api/appearance", json={"appearance": bad})
        assert r.status_code == 422, (bad, r.text)
