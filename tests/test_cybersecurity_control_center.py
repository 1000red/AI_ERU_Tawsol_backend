"""Comprehensive QA Tests for the Cybersecurity Control Center (SOC)."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.db.base import Base
from app.db.database import get_db
from app.core.security import create_access_token, hash_password
from app.models.user import User, UserType
from app.services.auth_security_service import auth_security_service
from app.services.cybersecurity_service import cybersecurity_service


@pytest.fixture
def soc_db():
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
    auth_security_service.reset()
    cybersecurity_service._blocked_cache.clear()
    cybersecurity_service._cache_loaded_at = 0.0

    db = TestingSession()
    db.add_all([
        UserType(code="ADM", description="Admin"),
        UserType(code="TA", description="Engineer"),
        UserType(code="STU", description="Student"),
        User(user_id=1, uni_code="ADM01", name="Admin One", email="adm@we.edu.eg", password=hash_password("AdmPass#2026!"), type_code="ADM", level=0, department="IT"),
        User(user_id=2, uni_code="TA02", name="Eng. Tariq", email="ta@we.edu.eg", password=hash_password("TaPass#2026!"), type_code="TA", level=0, department="Networking"),
        User(user_id=3, uni_code="STU03", name="Salma Student", email="stu@we.edu.eg", password=hash_password("StuPass#2026!"), type_code="STU", level=2, department="Networking"),
    ])
    db.commit()
    db.close()

    try:
        yield TestingSession
    finally:
        auth_security_service.reset()
        cybersecurity_service._blocked_cache.clear()
        if prev is not None:
            app.dependency_overrides[get_db] = prev
        else:
            app.dependency_overrides.pop(get_db, None)
        Base.metadata.drop_all(bind=engine)


def test_01_security_ui_routes_and_rbac(soc_db):
    client = TestClient(app)

    for url in ("/security", "/cybersecurity", "/admin/security"):
        r = client.get(url)
        assert r.status_code == 200
        assert "مركز قيادة الأمن السيبراني" in r.text

    stu_hdr = {"Authorization": f"Bearer {create_access_token({'sub': '3', 'type': 'STU'})}"}
    for ep in (
        "/admin/api/security/overview",
        "/admin/api/security/logins",
        "/admin/api/security/events",
        "/admin/api/security/ip-rules",
    ):
        assert client.get(ep).status_code in (401, 403)
        assert client.get(ep, headers=stu_hdr).status_code == 403


def test_02_all_role_logins_and_lockout_unlock(soc_db):
    client = TestClient(app)
    adm_hdr = {"Authorization": f"Bearer {create_access_token({'sub': '1', 'type': 'ADM'})}"}

    # Student & Engineer logins must both be recorded
    assert client.post("/auth/login", json={"email": "stu@we.edu.eg", "password": "StuPass#2026!"}).status_code == 200
    assert client.post("/auth/login", json={"email": "ta@we.edu.eg", "password": "TaPass#2026!"}).status_code == 200

    # Trigger 5 failed logins -> lockout
    for _ in range(5):
        r_fail = client.post("/auth/login", json={"email": "stu@we.edu.eg", "password": "WrongPassword!"})
        assert r_fail.status_code in (401, 429)

    rules_res = client.get("/admin/api/security/ip-rules", headers=adm_hdr)
    assert rules_res.status_code == 200
    assert any(l["target"] == "stu@we.edu.eg" for l in rules_res.json()["active_lockouts"])

    # Admin unlocks student account
    unlock_res = client.post("/admin/api/security/unlock-account", json={"target": "stu@we.edu.eg"}, headers=adm_hdr)
    assert unlock_res.status_code == 200
    assert unlock_res.json()["was_locked"] is True

    # Logins feed contains STU, TA, and LOGIN_FAILED
    logins_res = client.get("/admin/api/security/logins", headers=adm_hdr)
    assert logins_res.status_code == 200
    items = logins_res.json()
    assert any(i["email"] == "stu@we.edu.eg" and i["role"] == "STU" and i["action"] == "LOGIN_SUCCESS" for i in items)
    assert any(i["email"] == "ta@we.edu.eg" and i["role"] == "TA" and i["action"] == "LOGIN_SUCCESS" for i in items)
    assert any(i["email"] == "stu@we.edu.eg" and i["action"] == "LOGIN_FAILED" for i in items)


def test_03_ip_block_unblock_and_self_lockout_guard(soc_db):
    client = TestClient(app)
    adm_hdr = {"Authorization": f"Bearer {create_access_token({'sub': '1', 'type': 'ADM'})}"}

    # Self-lockout guard rejects loopback
    r_self = client.post(
        "/admin/api/security/block-ip",
        json={"ip_address": "127.0.0.1", "reason": "test"},
        headers=adm_hdr,
    )
    assert r_self.status_code == 400

    # Block external attacker IP
    attacker_ip = "203.0.113.55"
    r_blk = client.post(
        "/admin/api/security/block-ip",
        json={"ip_address": attacker_ip, "reason": "Brute-force probe"},
        headers=adm_hdr,
    )
    assert r_blk.status_code == 200
    assert r_blk.json()["status"] == "blocked"

    # Middleware blocks requests from attacker IP with 403
    r_denied = client.get("/health", headers={"X-Forwarded-For": attacker_ip})
    assert r_denied.status_code == 403

    # Admin unblocks IP -> access restored
    r_unblk = client.post(
        "/admin/api/security/unblock-ip",
        json={"target": attacker_ip},
        headers=adm_hdr,
    )
    assert r_unblk.status_code == 200
    assert client.get("/health", headers={"X-Forwarded-For": attacker_ip}).status_code == 200

    # Overview reflects posture & counts
    ov = client.get("/admin/api/security/overview", headers=adm_hdr)
    assert ov.status_code == 200
    assert "posture_score" in ov.json() and "telemetry" in ov.json()
