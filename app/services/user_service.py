from sqlalchemy.orm import Session
from sqlalchemy import func, or_
from fastapi import HTTPException, status
from datetime import datetime, timedelta, timezone
import random
import string

from app.models.user import User
from app.models.password_reset_otp import PasswordResetOTP
from app.schemas.user import UserUpdate
from app.core.security import hash_password, verify_password, create_access_token, create_reset_token, decode_token
from app.utils.email import send_otp_email, send_welcome_email, send_password_changed_email
from app.core.config import OTP_EXPIRE_MINUTES, settings


_otp_store: dict[str, dict] = {}


def _generate_otp(length: int = 6) -> str:
    return "".join(random.choices(string.digits, k=length))


# ── User CRUD ─────────────────────────────────────────────────────────────────

def get_user_by_id(db: Session, user_id: int) -> User:
    user = db.query(User).filter(User.user_id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="User not found"
        )
    from app.models.material import MaterialTeacher
    rows = db.query(MaterialTeacher.material_id).filter(MaterialTeacher.user_id == user_id).all()
    user.assigned_courses = [r[0] for r in rows]
    return user


def get_user_by_email(db: Session, email: str) -> User | None:
    cleaned = (email or '').strip().lower()
    return db.query(User).filter(
        or_(
            func.lower(User.email) == cleaned,
            func.lower(User.uni_code) == cleaned
        )
    ).first()


def update_user(db: Session, user_id: int, data: UserUpdate) -> User:
    user = get_user_by_id(db, user_id)
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(user, field, value)
    db.commit()
    db.refresh(user)
    return user


# ── Auth ──────────────────────────────────────────────────────────────────────

def login_user(
    db: Session,
    email: str,
    password: str,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict:
    from app.services.auth_security_service import auth_security_service
    from app.services.admin_audit_service import admin_audit_service

    # Check brute-force lockout
    auth_security_service.check_login_allowed(email, ip)

    user = get_user_by_email(db, email)
    if not user or not verify_password(password, user.password):
        attempts, is_locked = auth_security_service.record_failed_attempt(email, ip)
        admin_audit_service.log_action(
            db,
            action="LOGIN_FAILED",
            admin_id=user.user_id if user and user.type_code == "ADM" else None,
            admin_email=email,
            target_resource="auth:login",
            ip_address=ip,
            user_agent=user_agent,
            details=f"Failed login attempt {attempts}. Locked={is_locked}",
        )
        if is_locked:
            from app.services.cybersecurity_service import cybersecurity_service
            cybersecurity_service.record_event(
                event_type="ACCOUNT_LOCKED",
                severity="HIGH",
                ip_address=ip,
                path="/auth/login",
                method="POST",
                status_code=429,
                user_email=email,
                user_agent=user_agent,
                details=f"Account/IP locked after {attempts} failed attempts",
                db=db,
            )
            cybersecurity_service.evaluate_and_prevent(ip, "ACCOUNT_LOCKED", db=db)
            auth_security_service.check_login_allowed(email, ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    # Success: clear failure counters
    auth_security_service.record_successful_login(email, ip)

    admin_audit_service.log_action(
        db,
        action="LOGIN_SUCCESS",
        admin_id=user.user_id,
        admin_email=user.email,
        admin_name=user.name,
        target_resource="auth:login",
        ip_address=ip,
        user_agent=user_agent,
        details=f"Role={user.type_code} | User logged in successfully",
    )

    if user.type_code != "ADM":
        from app.services.platform_service import PlatformStoppedError, get_platform_status
        platform_state = get_platform_status(db)
        if not platform_state.get("is_active", True):
            raise PlatformStoppedError(
                platform_state["maintenance_message"],
                platform_state.get("stopped_at"),
            )
    token = create_access_token({"sub": str(user.user_id), "type": user.type_code})
    return {"access_token": token, "token_type": "bearer", "user": user}


def change_password(db: Session, user_id: int, old_password: str, new_password: str) -> None:
    from app.services.auth_security_service import auth_security_service
    user = get_user_by_id(db, user_id)
    if not verify_password(old_password, user.password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="كلمة المرور الحالية غير صحيحة",
        )
    is_valid, msg = auth_security_service.validate_password_strength(new_password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg,
        )
    user.password = hash_password(new_password)
    user.current_password = False
    db.commit()
    send_password_changed_email(user.email, user.name)


# ── OTP / Password ─────────────────────────────────────────────────────

def request_otp(db: Session, email: str) -> dict:
    cleaned = (email or "").strip().lower()
    user = get_user_by_email(db, cleaned)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="البريد الإلكتروني أو كود المستخدم غير مسجل في النظام. يرجى التأكد من صحة البيانات."
        )

    # Invalidate prior unused OTPs for this user
    db.query(PasswordResetOTP).filter(
        PasswordResetOTP.user_id == user.user_id,
        PasswordResetOTP.is_used == False
    ).update({"is_used": True})

    otp = _generate_otp()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=OTP_EXPIRE_MINUTES)
    
    otp_record = PasswordResetOTP(
        user_id=user.user_id,
        email=user.email,
        otp_code=otp,
        expires_at=expires_at,
        is_used=False
    )
    db.add(otp_record)
    db.commit()

    # Deliver the OTP by email. Never return the code in the HTTP response:
    # doing so would let anyone reset any account without access to the inbox.
    email_sent = False
    try:
        email_sent = send_otp_email(user.email, otp, user.name)
    except Exception as e:
        print(f"[OTP] Could not deliver email: {e}")

    if not email_sent:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="تعذر إرسال رمز التحقق إلى بريدك الإلكتروني. يرجى المحاولة لاحقاً أو التواصل مع الدعم الفني.",
        )

    return {
        "message": f"تم إرسال رمز التحقق إلى البريد الإلكتروني {user.email}. صالح لمدة {OTP_EXPIRE_MINUTES} دقائق.",
        "email": user.email,
        "expires_in_minutes": OTP_EXPIRE_MINUTES,
        "otp_sent": True,
    }


import time

_FAILED_OTP_ATTEMPTS: dict[str, list[float]] = {}


def verify_otp(db: Session, email: str, otp: str) -> str:
    cleaned = (email or "").strip().lower()
    cleaned_otp = (otp or "").strip()

    # Brute-force protection: Max 5 failed OTP attempts in 10 minutes
    now = time.time()
    history = _FAILED_OTP_ATTEMPTS.get(cleaned, [])
    history = [t for t in history if now - t < 600]
    _FAILED_OTP_ATTEMPTS[cleaned] = history
    if len(history) >= 5:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="تم حظر محاولات التحقق مؤقتاً بسبب تكرار إدخال رمز خاطئ. يرجى الانتظار 10 دقائق والمحاولة لاحقاً.",
        )

    # Locate user by email or student code
    user = get_user_by_email(db, cleaned)
    user_id = user.user_id if user else None

    now_utc = datetime.now(timezone.utc)
    query = db.query(PasswordResetOTP).filter(
        PasswordResetOTP.is_used == False,
        PasswordResetOTP.expires_at > now_utc
    )
    if user_id:
        query = query.filter(or_(PasswordResetOTP.user_id == user_id, func.lower(PasswordResetOTP.email) == cleaned))
    else:
        query = query.filter(func.lower(PasswordResetOTP.email) == cleaned)

    record = query.order_by(PasswordResetOTP.created_at.desc()).first()

    if not record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No valid OTP requested for this email or OTP has expired. Please request a new one."
        )

    if record.otp_code != cleaned_otp:
        history.append(now)
        _FAILED_OTP_ATTEMPTS[cleaned] = history
        remaining = max(0, 5 - len(history))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"رمز التحقق غير صحيح. متبقي لديك {remaining} محاولات قبل الحظر المؤقت."
        )

    # Successful verification
    _FAILED_OTP_ATTEMPTS.pop(cleaned, None)
    record.is_used = True
    db.commit()

    reset_token = create_reset_token(record.user_id)
    return reset_token


def reset_password(db: Session, reset_token: str, new_password: str) -> None:
    from app.services.auth_security_service import auth_security_service
    payload = decode_token(reset_token)
    if payload.get("purpose") != "reset":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid token purpose"
        )
    is_valid, msg = auth_security_service.validate_password_strength(new_password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg,
        )
    user = get_user_by_id(db, int(payload["sub"]))
    user.password = hash_password(new_password)
    user.current_password = False
    db.commit()
    try:
        send_password_changed_email(user.email, user.name)
    except Exception as e:
        print(f"[ResetPassword] Could not deliver confirmation email: {e}")



# ── Admin User Management & Dashboard Services ───────────────────────────────

def list_all_users(
    db: Session,
    search: str | None = None,
    role: str | None = None,
    department: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[User]:
    query = db.query(User)
    if role:
        query = query.filter(User.type_code == role.strip().upper())
    if department:
        query = query.filter(User.department.ilike(f"%{department.strip()}%"))
    if search:
        s = f"%{search.strip().lower()}%"
        query = query.filter(
            or_(
                func.lower(User.name).like(s),
                func.lower(User.email).like(s),
                func.lower(User.uni_code).like(s),
            )
        )
    users = query.order_by(User.user_id).offset(offset).limit(limit).all()
    user_ids = [u.user_id for u in users]
    if user_ids:
        from app.models.material import MaterialTeacher
        rows = db.query(MaterialTeacher.user_id, MaterialTeacher.material_id).filter(MaterialTeacher.user_id.in_(user_ids)).all()
        course_map = {}
        for uid, mid in rows:
            course_map.setdefault(uid, []).append(mid)
        for u in users:
            u.assigned_courses = course_map.get(u.user_id, [])
    return users


def create_user_admin(db: Session, data) -> User:
    from app.services.auth_security_service import auth_security_service
    # check email or uni_code unique
    existing = db.query(User).filter(
        or_(
            func.lower(User.email) == data.email.strip().lower(),
            func.lower(User.uni_code) == data.uni_code.strip().lower()
        )
    ).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"User with this email ({data.email}) or university code ({data.uni_code}) already exists."
        )

    is_valid, msg = auth_security_service.validate_password_strength(data.password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg,
        )

    user = User(
        uni_code=data.uni_code.strip(),
        name=data.name.strip(),
        email=data.email.strip().lower(),
        password=hash_password(data.password),
        type_code=data.type_code.strip().upper(),
        level=data.level or 0,
        department=data.department.strip() if data.department else None,
        current_password=bool(data.current_password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    try:
        send_welcome_email(user.email, user.name)
    except Exception as e:
        print(f"[CreateUser] Could not deliver welcome email: {e}")
    return user


def update_user_admin(db: Session, user_id: int, data) -> User:
    user = get_user_by_id(db, user_id)
    
    if data.name is not None and data.name.strip():
        user.name = data.name.strip()
        
    if data.email is not None and data.email.strip():
        new_email = data.email.strip().lower()
        if new_email != user.email.lower():
            existing = db.query(User).filter(func.lower(User.email) == new_email, User.user_id != user_id).first()
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"البريد الإلكتروني ({new_email}) مستخدم بالفعل من قبل حساب آخر."
                )
            user.email = new_email
            
    if data.uni_code is not None and data.uni_code.strip():
        new_code = data.uni_code.strip()
        if new_code != user.uni_code:
            existing = db.query(User).filter(func.lower(User.uni_code) == new_code.lower(), User.user_id != user_id).first()
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"الكود التعريفي ({new_code}) مستخدم بالفعل من قبل حساب آخر."
                )
            user.uni_code = new_code
            
    if data.type_code is not None and data.type_code.strip():
        user.type_code = data.type_code.strip().upper()
        
    if data.level is not None:
        user.level = data.level
        
    if data.department is not None:
        dept = data.department.strip()
        user.department = dept if dept else None
        
    if hasattr(data, "password") and data.password and data.password.strip():
        from app.services.auth_security_service import auth_security_service
        is_valid, msg = auth_security_service.validate_password_strength(data.password.strip())
        if not is_valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=msg,
            )
        user.password = hash_password(data.password.strip())
        user.current_password = False
        
    if data.current_password is not None:
        user.current_password = bool(data.current_password)

    if hasattr(data, "assigned_courses") and data.assigned_courses is not None:
        from app.models.material import MaterialTeacher
        db.query(MaterialTeacher).filter(MaterialTeacher.user_id == user_id).delete()
        for cid in data.assigned_courses:
            cid_clean = str(cid).strip()
            if cid_clean:
                db.add(MaterialTeacher(material_id=cid_clean, user_id=user_id))

    db.commit()
    db.refresh(user)
    from app.models.material import MaterialTeacher
    rows = db.query(MaterialTeacher.material_id).filter(MaterialTeacher.user_id == user_id).all()
    user.assigned_courses = [r[0] for r in rows]
    return user


def reset_password_admin(db: Session, user_id: int, new_password: str) -> None:
    from app.services.auth_security_service import auth_security_service
    user = get_user_by_id(db, user_id)
    is_valid, msg = auth_security_service.validate_password_strength(new_password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg,
        )
    user.password = hash_password(new_password)
    user.current_password = False
    db.commit()


def delete_user_admin(db: Session, user_id: int) -> None:
    user = get_user_by_id(db, user_id)
    # clean up foreign key references if any
    from app.models.material import MaterialStudent, MaterialTeacher
    db.query(MaterialStudent).filter(MaterialStudent.user_id == user_id).delete(synchronize_session=False)
    db.query(MaterialTeacher).filter(MaterialTeacher.user_id == user_id).delete(synchronize_session=False)
    db.delete(user)
    db.commit()


def get_dashboard_stats(db: Session) -> dict:
    stats = {
        "total_users": 0,
        "students_count": 0,
        "doctors_count": 0,
        "admins_count": 0,
        "courses_count": 0,
        "announcements_count": 0,
        "assignments_count": 0,
        "files_count": 0,
        "messages_count": 0,
        "status": "healthy"
    }
    try:
        stats["total_users"] = db.query(func.count(User.user_id)).scalar() or 0
        stats["students_count"] = db.query(func.count(User.user_id)).filter(User.type_code == "STU").scalar() or 0
        stats["doctors_count"] = db.query(func.count(User.user_id)).filter(User.type_code.in_(("DR", "TA"))).scalar() or 0
        stats["admins_count"] = db.query(func.count(User.user_id)).filter(User.type_code == "ADM").scalar() or 0
    except Exception as e:
        print("[Stats] Error querying users:", e)

    try:
        from app.models.material import Material
        stats["courses_count"] = db.query(func.count(Material.material_id)).scalar() or 0
    except Exception as e:
        print("[Stats] Error querying material:", e)

    try:
        from app.models.content.announcement import Announcement
        stats["announcements_count"] = db.query(func.count(Announcement.announcement_id)).scalar() or 0
    except Exception as e:
        pass

    try:
        from app.models.content.assignment import Assignment
        stats["assignments_count"] = db.query(func.count(Assignment.assignment_id)).scalar() or 0
    except Exception as e:
        pass

    try:
        from app.models.content.material_file import MaterialFile
        stats["files_count"] = db.query(func.count(MaterialFile.file_id)).scalar() or 0
    except Exception as e:
        pass

    try:
        from app.models.chat import ChatHistory
        stats["messages_count"] = db.query(func.count(ChatHistory.chat_id)).scalar() or 0
    except Exception as e:
        pass

    try:
        from app.models.attendance import AttendanceRecord
        stats["attendance_records_count"] = db.query(func.count(AttendanceRecord.record_id)).scalar() or 0
    except Exception as e:
        pass

    return stats
