"""Verification tests for Q-WSM v8.3 Continuous Improvement Plan:
1. Persistent CSAT feedback endpoint (/attendance/public-csat) + telemetry SLA alerts.
2. Gemini / quiz generation TTL caching in edugame (_QUIZ_GEN_CACHE).
3. Scheduled cron endpoint (/api/cron/quarantine-purge) telemetry digest.
"""

import os
from unittest.mock import AsyncMock, patch
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.security import create_access_token
from app.routers import edugame


def test_public_csat_and_telemetry_sla_integration():
    client = TestClient(app)

    # Validation bounds
    bad = client.post("/attendance/public-csat", json={"stars": 6, "source": "checkin"})
    assert bad.status_code == 422

    # Valid rating
    ok = client.post("/attendance/public-csat", json={"stars": 5, "source": "checkin"})
    assert ok.status_code == 200
    assert ok.json()["status"] == "success"
    assert ok.json()["total_ratings"] >= 1

    # Admin telemetry includes csat & sla_alerts
    adm_hdr = {"Authorization": f"Bearer {create_access_token({'sub': '1', 'type': 'ADM'})}"}
    tel = client.get("/admin/api/telemetry", headers=adm_hdr)
    assert tel.status_code == 200
    body = tel.json()
    assert "csat" in body and body["csat"]["total_ratings"] >= 1
    assert isinstance(body["sla_alerts"], list)


@pytest.mark.anyio
async def test_edugame_quiz_generation_ttl_cache():
    edugame._QUIZ_GEN_CACHE.clear()
    sample_text = "OSI Model Layer 3 is Network Layer responsible for IP routing and packet forwarding. " * 6

    with patch("app.routers.edugame.generate_quiz", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = []
        q1 = await edugame.generate_grounded_questions_from_text(
            text=sample_text,
            filename="osi_test.txt",
            num_questions=4,
            difficulty="applied",
            mode="speed_challenge",
        )
        q2 = await edugame.generate_grounded_questions_from_text(
            text=sample_text,
            filename="osi_test.txt",
            num_questions=4,
            difficulty="applied",
            mode="speed_challenge",
        )

    assert len(q1) >= 1 and q1 == q2
    assert mock_gen.await_count == 1


def test_cron_quarantine_purge_includes_telemetry_digest():
    client = TestClient(app)
    cron_secret = os.getenv("CRON_SECRET", "test-cron-secret")
    with patch.dict(os.environ, {"CRON_SECRET": cron_secret}):
        res = client.get(
            "/api/cron/quarantine-purge",
            headers={"Authorization": f"Bearer {cron_secret}"},
        )
    assert res.status_code == 200
    data = res.json()
    assert "telemetry_digest" in data
    assert "p95_ms" in data["telemetry_digest"]
