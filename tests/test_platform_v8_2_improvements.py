"""Verification tests for Q-WSM v8.2 Platform Improvements:
1. API latency telemetry middleware (X-Process-Time-Ms) & /admin/api/telemetry RBAC.
2. Egress-optimized ETag / 304 Not Modified on /api/v1/games/ledger.
3. Offline-resilient check-in queue & dashboard telemetry KPI card presence.
"""

from fastapi.testclient import TestClient

from app.main import app
from app.core.security import create_access_token


def test_telemetry_header_and_admin_endpoint():
    client = TestClient(app)

    # Unauthenticated request rejected 401/403 on /admin/api/telemetry
    r_unauth = client.get("/admin/api/telemetry")
    assert r_unauth.status_code in (401, 403)
    assert "X-Process-Time-Ms" in r_unauth.headers

    # Student rejected 403
    stu_hdr = {"Authorization": f"Bearer {create_access_token({'sub': '3', 'type': 'STU'})}"}
    r_stu = client.get("/admin/api/telemetry", headers=stu_hdr)
    assert r_stu.status_code == 403

    # Admin receives telemetry summary
    adm_hdr = {"Authorization": f"Bearer {create_access_token({'sub': '1', 'type': 'ADM'})}"}
    r_adm = client.get("/admin/api/telemetry", headers=adm_hdr)
    assert r_adm.status_code == 200
    body = r_adm.json()
    assert body["total_requests"] >= 1
    assert "p95_ms" in body and "avg_ms" in body and "error_rate_pct" in body


def test_ledger_etag_304_not_modified():
    client = TestClient(app)
    r1 = client.get("/api/v1/games/ledger")
    assert r1.status_code == 200
    etag = r1.headers.get("ETag")
    assert etag

    r2 = client.get("/api/v1/games/ledger", headers={"If-None-Match": etag})
    assert r2.status_code == 304


def test_html_v8_2_features_present():
    client = TestClient(app)
    chk = client.get("/checkin")
    assert chk.status_code == 200
    assert "flushOfflineCheckinQueue" in chk.text
    assert "we_offline_checkin_queue" in chk.text

    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert "telemetry-kpi-card" in dash.text
    assert "/admin/api/telemetry" in dash.text
