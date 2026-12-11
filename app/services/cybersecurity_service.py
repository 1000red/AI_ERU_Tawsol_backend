"""Cybersecurity Operations Center (SOC) Service.

Unifies site-wide login tracking, security events, persistent IP blocking,
brute-force lockouts, and live API telemetry into a single admin service.
"""

from collections import deque
from datetime import datetime, timedelta, timezone
import ipaddress
import threading
import time
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy import desc, or_
from sqlalchemy.orm import Session

from app.core.security import get_revoked_tokens_count
from app.core.telemetry import get_screen_telemetry, get_telemetry_summary
from app.models.admin_audit import AdminAuditLog
from app.models.security_event import BlockedIP, IsolatedModule, SecurityEvent
from app.services.admin_audit_service import admin_audit_service
from app.services.auth_security_service import auth_security_service
from app.services.platform_service import get_platform_status


_SAFE_LOOPBACK_IPS = {"127.0.0.1", "::1", "localhost", "testclient", "unknown", ""}

ISOLATABLE_MODULES: Dict[str, Dict[str, Any]] = {
    "checkin": {"label": "بوابة حضور الطلاب (QR)", "prefixes": ("/checkin", "/attendance")},
    "gateway": {"label": "ساحة التحدي التفاعلية", "prefixes": ("/gateway", "/api/v1/games")},
    "quiz": {"label": "الاختبارات الذكية (AI Quiz)", "prefixes": ("/quiz",)},
    "chat": {"label": "نظام المحادثات الفوري", "prefixes": ("/chat",)},
    "storage": {"label": "التخزين السحابي والملفات", "prefixes": ("/storage", "/content")},
    "teacher": {"label": "بوابة المعلمين والمهندسين", "prefixes": ("/teacher",)},
    "pitch": {"label": "العرض التنافسي (Pitch)", "prefixes": ("/pitch",)},
}


class CybersecurityService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._blocked_cache: Dict[str, Optional[float]] = {}
        self._cache_loaded_at: float = 0.0
        self._isolated_cache: Dict[str, str] = {}
        self._isolated_loaded_at: float = 0.0
        self._offender_hits: Dict[str, List[float]] = {}
        self._auto_block_counts: Dict[str, int] = {}
        self._memory_events: deque = deque(maxlen=250)

    @staticmethod
    def ensure_tables(db: Session) -> None:
        try:
            bind = db.get_bind()
            BlockedIP.__table__.create(bind=bind, checkfirst=True)
            SecurityEvent.__table__.create(bind=bind, checkfirst=True)
            IsolatedModule.__table__.create(bind=bind, checkfirst=True)
        except Exception:
            pass

    def refresh_blocked_cache(self, db: Session) -> None:
        self.ensure_tables(db)
        now = time.time()
        try:
            rows = db.query(BlockedIP).filter(BlockedIP.is_active == True).all()  # noqa: E712
            new_map: Dict[str, Optional[float]] = {}
            for r in rows:
                exp_ts = r.expires_at.timestamp() if r.expires_at else None
                if exp_ts is not None and exp_ts <= now:
                    r.is_active = False
                else:
                    new_map[r.ip_address] = exp_ts
            db.commit()
            with self._lock:
                self._blocked_cache = new_map
                self._cache_loaded_at = now
        except Exception:
            db.rollback()

    def is_ip_blocked(self, ip: str, db: Optional[Session] = None) -> bool:
        clean_ip = (ip or "").strip()
        if clean_ip in _SAFE_LOOPBACK_IPS:
            return False
        now = time.time()
        with self._lock:
            cache_stale = (now - self._cache_loaded_at) > 30.0
            if not cache_stale and clean_ip in self._blocked_cache:
                exp = self._blocked_cache[clean_ip]
                if exp is None or exp > now:
                    return True
                self._blocked_cache.pop(clean_ip, None)
                return False
        if cache_stale and db is not None:
            self.refresh_blocked_cache(db)
            with self._lock:
                exp = self._blocked_cache.get(clean_ip)
                return clean_ip in self._blocked_cache and (exp is None or exp > now)
        return False

    def record_event(
        self,
        event_type: str,
        severity: str = "MEDIUM",
        ip_address: Optional[str] = None,
        path: Optional[str] = None,
        method: Optional[str] = None,
        status_code: Optional[int] = None,
        user_email: Optional[str] = None,
        user_agent: Optional[str] = None,
        details: Optional[str] = None,
        db: Optional[Session] = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._memory_events.appendleft({
                "id": f"mem-{int(time.time() * 1000)}",
                "event_type": event_type,
                "severity": severity,
                "ip_address": ip_address,
                "path": path,
                "method": method,
                "status_code": status_code,
                "user_email": user_email,
                "user_agent": user_agent[:255] if user_agent else None,
                "details": details,
                "created_at": now_iso,
            })

        if db is not None:
            self.ensure_tables(db)
            try:
                ev = SecurityEvent(
                    event_type=event_type,
                    severity=severity,
                    ip_address=ip_address,
                    path=path[:255] if path else None,
                    method=method[:16] if method else None,
                    status_code=status_code,
                    user_email=user_email,
                    user_agent=user_agent[:255] if user_agent else None,
                    details=details,
                )
                db.add(ev)
                db.commit()
            except Exception:
                db.rollback()

    def block_ip(
        self,
        db: Session,
        ip_address: str,
        reason: str,
        admin_id: int,
        requester_ip: Optional[str] = None,
        duration_hours: Optional[int] = None,
        user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_ip = (ip_address or "").strip()
        try:
            ipaddress.ip_address(clean_ip)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="صيغة عنوان IP غير صالحة (IPv4 أو IPv6).") from exc

        if clean_ip in _SAFE_LOOPBACK_IPS or (requester_ip and clean_ip == requester_ip.strip()):
            raise HTTPException(
                status_code=400,
                detail="لا يمكن حظر عنوان الخادم المحلي أو عنوان IP الخاص بجهازك الحالي لتجنب إغلاق اللوحة.",
            )

        self.ensure_tables(db)
        expires_at = (
            datetime.now(timezone.utc) + timedelta(hours=duration_hours)
            if duration_hours and duration_hours > 0
            else None
        )

        existing = db.query(BlockedIP).filter(BlockedIP.ip_address == clean_ip).first()
        if existing:
            existing.reason = reason or "حظر أمني يدوي"
            existing.blocked_by_admin_id = admin_id
            existing.is_active = True
            existing.expires_at = expires_at
        else:
            existing = BlockedIP(
                ip_address=clean_ip,
                reason=reason or "حظر أمني يدوي",
                blocked_by_admin_id=admin_id,
                is_active=True,
                expires_at=expires_at,
            )
            db.add(existing)
        db.commit()
        db.refresh(existing)

        with self._lock:
            self._blocked_cache[clean_ip] = expires_at.timestamp() if expires_at else None
            self._cache_loaded_at = time.time()

        admin_audit_service.log_action(
            db,
            action="IP_BLOCKED",
            admin_id=admin_id,
            target_resource=f"ip:{clean_ip}",
            ip_address=requester_ip,
            user_agent=user_agent,
            details=f"Blocked IP {clean_ip}. Reason: {existing.reason}",
        )
        self.record_event(
            event_type="IP_BLOCKED",
            severity="HIGH",
            ip_address=clean_ip,
            details=f"Admin {admin_id} blocked IP {clean_ip}: {existing.reason}",
            db=db,
        )
        return {
            "status": "blocked",
            "ip_address": existing.ip_address,
            "reason": existing.reason,
            "expires_at": existing.expires_at.isoformat() if existing.expires_at else None,
        }

    def unblock_ip(
        self,
        db: Session,
        ip_address: str,
        admin_id: int,
        requester_ip: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_ip = (ip_address or "").strip()
        self.ensure_tables(db)
        row = db.query(BlockedIP).filter(BlockedIP.ip_address == clean_ip).first()
        if row:
            row.is_active = False
            db.commit()

        with self._lock:
            self._blocked_cache.pop(clean_ip, None)

        admin_audit_service.log_action(
            db,
            action="IP_UNBLOCKED",
            admin_id=admin_id,
            target_resource=f"ip:{clean_ip}",
            ip_address=requester_ip,
            user_agent=user_agent,
            details=f"Unblocked IP {clean_ip}",
        )
        self.record_event(
            event_type="IP_UNBLOCKED",
            severity="INFO",
            ip_address=clean_ip,
            details=f"Admin {admin_id} unblocked IP {clean_ip}",
            db=db,
        )
        return {"status": "unblocked", "ip_address": clean_ip}

    def get_site_logins(
        self,
        db: Session,
        limit: int = 150,
        status_filter: Optional[str] = None,
        role_filter: Optional[str] = None,
        search: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        login_actions = ["LOGIN_SUCCESS", "LOGIN_FAILED", "LOGOUT"]
        query = db.query(AdminAuditLog).filter(AdminAuditLog.action.in_(login_actions))

        if status_filter == "success":
            query = query.filter(AdminAuditLog.action == "LOGIN_SUCCESS")
        elif status_filter == "failed":
            query = query.filter(AdminAuditLog.action == "LOGIN_FAILED")
        elif status_filter == "logout":
            query = query.filter(AdminAuditLog.action == "LOGOUT")

        if search:
            like = f"%{search.strip()}%"
            query = query.filter(
                or_(
                    AdminAuditLog.admin_email.ilike(like),
                    AdminAuditLog.admin_name.ilike(like),
                    AdminAuditLog.ip_address.ilike(like),
                    AdminAuditLog.details.ilike(like),
                )
            )

        rows = query.order_by(desc(AdminAuditLog.created_at)).limit(min(limit * 2, 500)).all()
        items: List[Dict[str, Any]] = []
        for r in rows:
            role = "ADM" if r.admin_id and "Admin" in (r.details or "") else "USER"
            if r.details and "Role=" in r.details:
                role = r.details.split("Role=")[1].split()[0].strip("|")
            elif r.action == "LOGIN_FAILED":
                role = "GUEST"
            if role_filter and role_filter.upper() != "ALL" and role.upper() != role_filter.upper():
                continue
            items.append({
                "id": r.id,
                "action": r.action,
                "email": r.admin_email or "-",
                "name": r.admin_name or "-",
                "role": role,
                "ip_address": r.ip_address or "unknown",
                "user_agent": r.user_agent or "-",
                "details": r.details or "",
                "created_at": r.created_at.isoformat() if r.created_at else None,
            })
            if len(items) >= limit:
                break
        return items

    def get_security_events(
        self,
        db: Session,
        limit: int = 150,
        severity: Optional[str] = None,
        search: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        self.ensure_tables(db)
        combined: List[Dict[str, Any]] = []

        # 1. Persistent security_events
        try:
            q = db.query(SecurityEvent)
            if severity and severity.upper() != "ALL":
                q = q.filter(SecurityEvent.severity == severity.upper())
            for ev in q.order_by(desc(SecurityEvent.created_at)).limit(limit).all():
                combined.append({
                    "id": f"sec-{ev.id}",
                    "event_type": ev.event_type,
                    "severity": ev.severity,
                    "ip_address": ev.ip_address or "-",
                    "user_email": ev.user_email or "-",
                    "path": ev.path or "-",
                    "details": ev.details or "",
                    "created_at": ev.created_at.isoformat() if ev.created_at else None,
                })
        except Exception:
            pass

        # 2. Security-relevant AdminAuditLog rows
        sev_map = {
            "LOGIN_FAILED": "MEDIUM",
            "USER_DELETED": "HIGH",
            "PASSWORD_RESET": "HIGH",
            "KILL_SWITCH": "CRITICAL",
            "IP_BLOCKED": "HIGH",
            "IP_UNBLOCKED": "INFO",
            "ACCOUNT_UNLOCKED": "INFO",
            "LOGIN_SUCCESS": "INFO",
            "LOGOUT": "INFO",
        }
        try:
            audit_rows = db.query(AdminAuditLog).order_by(desc(AdminAuditLog.created_at)).limit(limit).all()
            for a in audit_rows:
                sev = sev_map.get(a.action, "MEDIUM")
                if severity and severity.upper() != "ALL" and sev != severity.upper():
                    continue
                combined.append({
                    "id": f"aud-{a.id}",
                    "event_type": a.action,
                    "severity": sev,
                    "ip_address": a.ip_address or "-",
                    "user_email": a.admin_email or "-",
                    "path": a.target_resource or "-",
                    "details": a.details or "",
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                })
        except Exception:
            pass

        if search:
            s = search.strip().lower()
            combined = [
                item for item in combined
                if s in (item["event_type"] or "").lower()
                or s in (item["ip_address"] or "").lower()
                or s in (item["user_email"] or "").lower()
                or s in (item["details"] or "").lower()
            ]

        combined.sort(key=lambda x: x["created_at"] or "", reverse=True)
        return combined[:limit]

    def get_ip_rules(self, db: Session) -> Dict[str, Any]:
        self.ensure_tables(db)
        now = datetime.now(timezone.utc)
        blocked_rows = (
            db.query(BlockedIP)
            .filter(BlockedIP.is_active == True)  # noqa: E712
            .order_by(desc(BlockedIP.created_at))
            .all()
        )
        blocked_list = []
        for b in blocked_rows:
            if b.expires_at and b.expires_at.replace(tzinfo=timezone.utc) <= now:
                continue
            blocked_list.append({
                "id": b.id,
                "ip_address": b.ip_address,
                "reason": b.reason,
                "blocked_by_admin_id": b.blocked_by_admin_id,
                "expires_at": b.expires_at.isoformat() if b.expires_at else None,
                "created_at": b.created_at.isoformat() if b.created_at else None,
            })

        return {
            "blocked_ips": blocked_list,
            "active_lockouts": auth_security_service.get_active_lockouts(),
            "recent_failures": auth_security_service.get_recent_failures_summary(),
        }

    def get_overview(self, db: Session) -> Dict[str, Any]:
        self.ensure_tables(db)
        since_24h = datetime.now(timezone.utc) - timedelta(hours=24)

        logins_24h = (
            db.query(AdminAuditLog)
            .filter(AdminAuditLog.action == "LOGIN_SUCCESS", AdminAuditLog.created_at >= since_24h)
            .count()
        )
        failed_24h = (
            db.query(AdminAuditLog)
            .filter(AdminAuditLog.action == "LOGIN_FAILED", AdminAuditLog.created_at >= since_24h)
            .count()
        )
        rate_limits_24h = (
            db.query(SecurityEvent)
            .filter(SecurityEvent.event_type == "RATE_LIMIT_429", SecurityEvent.created_at >= since_24h)
            .count()
        )
        ip_rules = self.get_ip_rules(db)
        tel = get_telemetry_summary()
        platform = get_platform_status(db)

        # Compute Security Posture Score (0-100)
        score = 100
        if failed_24h >= 10:
            score -= min(20, failed_24h // 2)
        if rate_limits_24h >= 5:
            score -= min(15, rate_limits_24h)
        if tel.get("error_5xx", 0) > 0:
            score -= min(15, tel["error_5xx"] * 2)
        score = max(40, score)

        return {
            "posture_score": score,
            "logins_24h": logins_24h,
            "failed_logins_24h": failed_24h,
            "active_lockouts_count": len(ip_rules["active_lockouts"]),
            "blocked_ips_count": len(ip_rules["blocked_ips"]),
            "rate_limits_24h": rate_limits_24h,
            "revoked_tokens_count": get_revoked_tokens_count(),
            "telemetry": tel,
            "platform_active": platform.get("is_active", True),
            "policies": {
                "bcrypt_hashing": True,
                "jwt_jti_revocation": True,
                "brute_force_lockout": "5 attempts / 15m",
                "rate_limiter": "180 req/min global + route rules",
                "security_headers": "HSTS, CSP, X-Frame, NoSniff",
                "password_policy": "10+ chars, upper/lower/digit/symbol",
            },
        }

    # ── Micro-Containment (Per-Screen / Module Isolation) ─────────────────────

    def refresh_isolated_cache(self, db: Session) -> None:
        self.ensure_tables(db)
        now = time.time()
        try:
            rows = db.query(IsolatedModule).filter(IsolatedModule.is_isolated == True).all()  # noqa: E712
            new_map = {r.module_key: (r.reason or "عزل وقائي مؤقت") for r in rows}
            with self._lock:
                self._isolated_cache = new_map
                self._isolated_loaded_at = now
        except Exception:
            pass

    def is_path_isolated(self, norm_path: str, db: Optional[Session] = None) -> Optional[Dict[str, str]]:
        p = (norm_path or "/").lower()
        if p.startswith("/admin") or p.startswith("/security") or p.startswith("/cybersecurity") or p.startswith("/auth") or p in ("/health", "/api/health"):
            return None
        now = time.time()
        with self._lock:
            stale = (now - self._isolated_loaded_at) > 30.0
            active_map = dict(self._isolated_cache)
        if stale and db is not None:
            self.refresh_isolated_cache(db)
            with self._lock:
                active_map = dict(self._isolated_cache)
        for mod_key, reason in active_map.items():
            meta = ISOLATABLE_MODULES.get(mod_key)
            if meta and any(p.startswith(pref) for pref in meta["prefixes"]):
                return {"module_key": mod_key, "label": meta["label"], "reason": reason}
        return None

    def isolate_module(
        self,
        db: Session,
        module_key: str,
        is_isolated: bool,
        reason: str,
        admin_id: int,
        requester_ip: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = (module_key or "").strip().lower()
        if key not in ISOLATABLE_MODULES:
            raise HTTPException(status_code=422, detail=f"وحدة غير معروفة للعزل: {module_key}")
        self.ensure_tables(db)
        row = db.query(IsolatedModule).filter(IsolatedModule.module_key == key).first()
        clean_reason = (reason or "عزل وقائي مؤقت").strip()
        if row:
            row.is_isolated = is_isolated
            row.reason = clean_reason
            row.isolated_by_admin_id = admin_id
        else:
            row = IsolatedModule(
                module_key=key,
                is_isolated=is_isolated,
                reason=clean_reason,
                isolated_by_admin_id=admin_id,
            )
            db.add(row)
        db.commit()
        with self._lock:
            if is_isolated:
                self._isolated_cache[key] = clean_reason
            else:
                self._isolated_cache.pop(key, None)
            self._isolated_loaded_at = time.time()

        action = "MODULE_ISOLATED" if is_isolated else "MODULE_RESTORED"
        admin_audit_service.log_action(
            db,
            action=action,
            admin_id=admin_id,
            target_resource=f"module:{key}",
            ip_address=requester_ip,
            details=f"{action} ({key}): {clean_reason}",
        )
        self.record_event(
            event_type=action,
            severity="CRITICAL" if is_isolated else "INFO",
            ip_address=requester_ip,
            path=ISOLATABLE_MODULES[key]["prefixes"][0],
            details=f"Admin {admin_id} {'isolated' if is_isolated else 'restored'} {key}: {clean_reason}",
            db=db,
        )
        return {"module_key": key, "label": ISOLATABLE_MODULES[key]["label"], "is_isolated": is_isolated, "reason": clean_reason}

    def get_screens_status(self, db: Session) -> List[Dict[str, Any]]:
        self.ensure_tables(db)
        self.refresh_isolated_cache(db)
        tel_map = get_screen_telemetry()
        with self._lock:
            iso_map = dict(self._isolated_cache)

        screens: List[Dict[str, Any]] = []
        for key, meta in ISOLATABLE_MODULES.items():
            stats = tel_map.get(key, {"hits": 0, "err_4xx": 0, "err_5xx": 0})
            screens.append({
                "module_key": key,
                "label": meta["label"],
                "prefixes": list(meta["prefixes"]),
                "hits": stats["hits"],
                "err_4xx": stats["err_4xx"],
                "err_5xx": stats["err_5xx"],
                "is_isolated": key in iso_map,
                "isolation_reason": iso_map.get(key, ""),
            })
        return screens

    # ── Preventive Re-Occurrence Algorithm ────────────────────────────────────

    def evaluate_and_prevent(self, ip: Optional[str], event_type: str, db: Optional[Session] = None) -> Dict[str, Any]:
        """Detect repeat offenders in a 30-min window and auto-escalate to progressive IP ban."""
        clean_ip = (ip or "").strip()
        if clean_ip in _SAFE_LOOPBACK_IPS:
            return {"action": "ignored_loopback", "hits": 0}

        now = time.time()
        window_sec = 1800  # 30 minutes
        with self._lock:
            hits = [t for t in self._offender_hits.get(clean_ip, []) if now - t < window_sec]
            hits.append(now)
            self._offender_hits[clean_ip] = hits
            hit_count = len(hits)
            prior_bans = self._auto_block_counts.get(clean_ip, 0)

        if hit_count == 2:
            self.record_event(
                event_type="REPEAT_OFFENDER_WARN",
                severity="MEDIUM",
                ip_address=clean_ip,
                details=f"Preventive Engine: {clean_ip} reached 2 offenses ({event_type}) in 30m",
                db=db,
            )
            return {"action": "warned", "hits": hit_count}

        if hit_count >= 3 and db is not None:
            duration_hours = 24 if prior_bans >= 1 else 1
            with self._lock:
                self._auto_block_counts[clean_ip] = prior_bans + 1
            try:
                self.block_ip(
                    db=db,
                    ip_address=clean_ip,
                    reason=f"حظر وقائي تلقائي (منع التكرار: {hit_count} مخالفات {event_type})",
                    admin_id=0,
                    duration_hours=duration_hours,
                )
            except HTTPException:
                pass
            self.record_event(
                event_type="AUTO_PREVENTIVE_BLOCK",
                severity="CRITICAL",
                ip_address=clean_ip,
                details=f"Preventive Engine auto-blocked {clean_ip} for {duration_hours}h after {hit_count} offenses",
                db=db,
            )
            return {"action": "auto_blocked", "hits": hit_count, "duration_hours": duration_hours}

        return {"action": "tracked", "hits": hit_count}

    @staticmethod
    def get_attack_taxonomy_and_playbooks() -> Dict[str, Any]:
        return {
            "nist_phases": [
                {"phase": "1. التحضير والاستباق (Preparation)", "status": "ACTIVE", "desc": "تجهيز مصفوفة التهديدات، ترويسات HSTS/CSP، وتعقيد كلمات المرور."},
                {"phase": "2. الرصد والتحليل (Detection & Analysis)", "status": "ACTIVE", "desc": "مراقبة الدخولات لجميع الأدوار وتتبع الشاشات الثماني لحظياً."},
                {"phase": "3. العزل والاحتواء (Containment)", "status": "READY", "desc": "عزل أي شاشة/وحدة مصابة جزئياً (503) أو حظر IP المهاجم فوراً."},
                {"phase": "4. الاستئصال والتعافي (Eradication & Recovery)", "status": "READY", "desc": "إبطال التوكنات، فك قفل الحسابات الشرعية، وإعادة تشغيل الوحدة المعزولة."},
                {"phase": "5. منع التكرار (Preventive Re-Occurrence)", "status": "ACTIVE", "desc": "تصعيد تلقائي (ساعة ثم 24 ساعة) عند تكرار 3+ مخالفات من نفس الـ IP."},
            ],
            "attack_taxonomy": [
                {"id": "brute_force", "name": "هجوم التخمين (Brute-Force)", "stage": "Credential Access", "signal": "LOGIN_FAILED / ACCOUNT_LOCKED", "action": "قفل تلقائي 15د + حظر IP عند التكرار"},
                {"id": "rate_flood", "name": "إغراق الطلبات (API Flood / DoS)", "stage": "Impact", "signal": "RATE_LIMIT_429", "action": "حظر تصاعدي تلقائي عبر خوارزمية منع التكرار"},
                {"id": "module_abuse", "name": "استهداف وحدة محددة (Screen Abuse)", "stage": "Execution", "signal": "ارتفاع 4xx/5xx على شاشة واحدة", "action": "عزل جزئي للشاشة المستهدفة مع بقاء الموقع حياً"},
                {"id": "unauth_probe", "name": "استكشاف صلاحيات الإدارة (Admin Probe)", "stage": "Discovery", "signal": "401/403 متكررة على /admin/api", "action": "رصد IP وتطبيق حظر فوري"},
            ],
        }


cybersecurity_service = CybersecurityService()
