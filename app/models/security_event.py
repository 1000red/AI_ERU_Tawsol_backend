"""Cybersecurity Models: Persistent Blocked IPs & Network/Auth Security Events."""

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func
from app.db.base import Base


class BlockedIP(Base):
    __tablename__ = "blocked_ips"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    ip_address = Column(String(64), unique=True, nullable=False, index=True)
    reason = Column(String(255), nullable=False, default="Suspicious activity")
    blocked_by_admin_id = Column(Integer, nullable=True, index=True)
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class SecurityEvent(Base):
    __tablename__ = "security_events"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    event_type = Column(String(60), nullable=False, index=True)
    severity = Column(String(20), nullable=False, default="MEDIUM", index=True)
    ip_address = Column(String(64), nullable=True, index=True)
    path = Column(String(255), nullable=True)
    method = Column(String(16), nullable=True)
    status_code = Column(Integer, nullable=True)
    user_email = Column(String(120), nullable=True, index=True)
    user_agent = Column(String(255), nullable=True)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class IsolatedModule(Base):
    __tablename__ = "isolated_modules"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    module_key = Column(String(40), unique=True, nullable=False, index=True)
    is_isolated = Column(Boolean, nullable=False, default=False, index=True)
    reason = Column(String(255), nullable=False, default="عزل وقائي مؤقت")
    isolated_by_admin_id = Column(Integer, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
