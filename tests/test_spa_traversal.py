"""Regression tests for the SPA catch-all path traversal (CWE-22).

The catch-all built ``WEB_DIST / full_path``; a leading-slash path makes
pathlib discard WEB_DIST, so ``//etc/hostname`` served any file on disk
unauthenticated. These tests pin the confinement.
"""

import pytest


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from fastapi.testclient import TestClient

    from dashboard.api.main import app
    return TestClient(app)


TRAVERSAL_PATHS = [
    "//etc/hostname",
    "//etc/passwd",
    "//root/atlas/.env",
    "/%2fetc%2fhostname",
    "/..%2f..%2fetc%2fhostname",
]


@pytest.mark.parametrize("path", TRAVERSAL_PATHS)
def test_spa_catchall_refuses_outside_dist(client, path):
    r = client.get(path)
    # Must never serve the target file: either 404 or the SPA index.html.
    assert r.status_code in (200, 404)
    body = r.text
    assert "<!doctype html>" in body.lower() or r.status_code == 404
    assert "root:" not in body
    assert "DASHBOARD_" not in body


def test_spa_catchall_still_serves_index(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "<!doctype html>" in r.text.lower()


def test_spa_catchall_serves_real_dist_asset(client):
    from dashboard.api.config import WEB_DIST
    asset = next((WEB_DIST / "assets").glob("*.js"), None)
    if asset is None:
        pytest.skip("no built assets in dist/ — run `npm run build` in dashboard/web "
                    "(CI builds first; a local skip here must not read as coverage)")
    r = client.get(f"/assets/{asset.name}")
    assert r.status_code == 200