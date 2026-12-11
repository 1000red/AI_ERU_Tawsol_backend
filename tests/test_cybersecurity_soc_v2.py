"""QA Tests for Cybersecurity SOC v2.0: Per-Screen Monitoring, Micro-Containment & Preventive Re-Occurrence."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.db.base import Base
from app.db.database import get_db
from app.core.security import create_access_token
from app.services.cybersecurity_service import cybersecurity_service


@pytest.fixture
def soc_v2_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    prev = app.dependency_overrides.get(get_db)

    def _db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    cybersecurity_service._isolated_cache.clear()
    cybersecurity_service._isolated_loaded_at = 0.0
    cybersecurity_service._blocked_cache.clear()
    cybersecurity_service._offender_hits.clear()
    cybersecurity_service._auto_block_counts.clear()

    try:
        yield TestingSession
    finally:
        cybersecurity_service._isolated_cache.clear()
        cybersecurity_service._blocked_cache.clear()
        if prev is not None:
            app.dependency_overrides[get_db] = prev
        else:
            app.dependency_overrides.pop(get_db, None)
        Base.metadata.drop_all(bind=engine)


def test_micro_containment_isolates_single_screen_only(soc_v2_db):
    client = TestClient(app)
    adm_hdr = {"Authorization": f"Bearer {create_access_token({'sub': '1', 'type': 'ADM'})}"}

    # Before isolation: /gateway & /checkin both 200
    assert client.get("/gateway").status_code == 200
    assert client.get("/checkin").status_code == 200

    # Isolate /gateway only
    r_iso = client.post(
        "/admin/api/security/isolate-module",
        json={"module_key": "gateway", "is_isolated": True, "reason": "Suspicious traffic"},
        headers=adm_hdr,
    )
    assert r_iso.status_code == 200
    assert r_iso.json()["is_isolated"] is True

    # /gateway returns 503 while /checkin & /security remain 200
    assert client.get("/gateway").status_code == 503
    assert client.get("/checkin").status_code == 200
    assert client.get("/security").status_code == 200

    # Screens endpoint reflects isolation and hits
    screens = client.get("/admin/api/security/screens", headers=adm_hdr)
    assert screens.status_code == 200
    gw = next(s for s in screens.json() if s["module_key"] == "gateway")
    assert gw["is_isolated"] is True
    assert gw["hits"] >= 1

    # Restore /gateway -> 200 again
    r_res = client.post(
        "/admin/api/security/isolate-module",
        json={"module_key": "gateway", "is_isolated": False, "reason": "Cleared"},
        headers=adm_hdr,
    )
    assert r_res.status_code == 200
    assert client.get("/gateway").status_code == 200


def test_preventive_reoccurrence_auto_blocks_repeat_offender(soc_v2_db):
    db = soc_v2_db()
    attacker_ip = "198.51.100.77"

    res1 = cybersecurity_service.evaluate_and_prevent(attacker_ip, "RATE_LIMIT_429", db=db)
    assert res1["action"] == "tracked"

    res2 = cybersecurity_service.evaluate_and_prevent(attacker_ip, "RATE_LIMIT_429", db=db)
    assert res2["action"] == "warned"

    res3 = cybersecurity_service.evaluate_and_prevent(attacker_ip, "RATE_LIMIT_429", db=db)
    assert res3["action"] == "auto_blocked"
    assert res3["duration_hours"] == 1
    assert cybersecurity_service.is_ip_blocked(attacker_ip, db=db) is True
    db.close()


def test_playbooks_and_nist_phases_endpoint(soc_v2_db):
    client = TestClient(app)
    adm_hdr = {"Authorization": f"Bearer {create_access_token({'sub': '1', 'type': 'ADM'})}"}
    res = client.get("/admin/api/security/playbooks", headers=adm_hdr)
    assert res.status_code == 200
    data = res.json()
    assert len(data["nist_phases"]) == 5
    assert len(data["attack_taxonomy"]) >= 4
