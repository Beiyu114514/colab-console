import ipaddress
import threading

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import (
    clear_session_cookie,
    create_user_session,
    extract_token_from_request,
    get_current_user,
    get_optional_user,
    hash_password,
    hash_token,
    login_rate_limiter,
    require_admin,
    revoke_all_user_sessions,
    set_session_cookie,
    user_to_out,
    verify_password,
)
from app.models.entities import User, UserSession, utcnow
from app.models.schemas import (
    ChangePasswordIn,
    ConsoleAuthStatusOut,
    LoginIn,
    LoginOut,
    SetupAdminIn,
    UserCreateIn,
    UserOut,
    UserUpdateIn,
)

router = APIRouter(prefix="/api/v1/users", tags=["users-auth"])
_SETUP_LOCK = threading.Lock()
_ADMIN_MUTATION_LOCK = threading.Lock()


def _normalize_ip(raw: str) -> str:
    try:
        addr = ipaddress.ip_address(raw.strip())
    except ValueError:
        return raw.strip() or "unknown"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def _client_ip(request: Request) -> str:
    peer_ip = _normalize_ip(request.client.host if request.client else "unknown")
    settings = get_settings()
    if not settings.is_trusted_proxy(peer_ip):
        return peer_ip

    xff_headers = request.headers.getlist("x-forwarded-for")
    if not xff_headers:
        return peer_ip

    valid_hops: list[str] = []
    for header_val in xff_headers:
        for raw in header_val.split(","):
            candidate = raw.strip()
            if not candidate:
                continue
            try:
                addr = ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            valid_hops.append(str(addr))

    for hop in reversed(valid_hops):
        if not settings.is_trusted_proxy(hop):
            return hop
    return valid_hops[0] if valid_hops else peer_ip


@router.get("/auth/status", response_model=ConsoleAuthStatusOut)
def console_auth_status(
    user: User | None = Depends(get_optional_user),
    session: Session = Depends(get_session),
) -> ConsoleAuthStatusOut:
    any_user = session.exec(select(User)).first()
    return ConsoleAuthStatusOut(
        setup_required=any_user is None,
        authenticated=user is not None,
        user=user_to_out(user) if user else None,
    )


@router.post("/auth/setup", response_model=LoginOut)
def setup_initial_admin(
    body: SetupAdminIn,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> LoginOut:
    with _SETUP_LOCK:
        if session.exec(select(User)).first() is not None:
            raise HTTPException(
                status_code=403,
                detail="Initial administrator has already been configured.",
            )

        admin = User(
            username=body.username.strip().lower(),
            display_name=body.display_name.strip() or body.username.strip(),
            password_hash=hash_password(body.password),
            role="admin",
            is_active=True,
            created_by="web_setup",
        )
        session.add(admin)
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            raise HTTPException(
                status_code=403,
                detail="Initial administrator has already been configured.",
            ) from exc
        session.refresh(admin)

        raw_token, sess = create_user_session(
            session,
            admin,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
        )
    set_session_cookie(response, raw_token)
    return LoginOut(
        access_token=raw_token,
        expires_at=sess.expires_at,
        user=user_to_out(admin),
    )


@router.post("/auth/login", response_model=LoginOut)
def login(
    body: LoginIn,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> LoginOut:
    ip = _client_ip(request)
    username = body.username.strip().lower()

    attempt_ts, lock_remaining = login_rate_limiter.acquire_attempt(ip, username)
    if lock_remaining is not None:
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed login attempts. Try again in {lock_remaining}s.",
        )

    user = session.exec(select(User).where(User.username == username)).first()
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    if not user.is_active:
        login_rate_limiter.reset(ip, username, attempt_ts=attempt_ts)
        raise HTTPException(status_code=403, detail="Account is disabled. Contact an administrator.")

    login_rate_limiter.reset(ip, username, attempt_ts=attempt_ts)
    raw_token, sess = create_user_session(
        session,
        user,
        ip_address=ip,
        user_agent=request.headers.get("user-agent", ""),
    )
    set_session_cookie(response, raw_token)
    return LoginOut(
        access_token=raw_token,
        expires_at=sess.expires_at,
        user=user_to_out(user),
    )


@router.post("/auth/logout")
def logout_console(
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    raw_token = extract_token_from_request(request)
    if raw_token:
        th = hash_token(raw_token)
        sess = session.exec(select(UserSession).where(UserSession.token_hash == th)).first()
        if sess:
            sess.revoked = True
            session.add(sess)
            session.commit()
    clear_session_cookie(response)
    return {"status": "logged_out"}


@router.post("/auth/change-password")
def change_own_password(
    body: ChangePasswordIn,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> LoginOut:
    if not verify_password(body.current_password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")

    current_user.password_hash = hash_password(body.new_password)
    current_user.updated_at = utcnow()
    session.add(current_user)
    session.commit()

    # Revoke all existing sessions across devices, then issue a fresh one for current device
    revoke_all_user_sessions(session, current_user.id)
    raw_token, sess = create_user_session(
        session,
        current_user,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    set_session_cookie(response, raw_token)
    return LoginOut(
        access_token=raw_token,
        expires_at=sess.expires_at,
        user=user_to_out(current_user),
    )


@router.get("", response_model=list[UserOut])
def list_users(
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> list[UserOut]:
    users = session.exec(select(User).order_by(User.created_at.asc())).all()
    return [user_to_out(u) for u in users]


@router.post("", response_model=UserOut)
def create_user(
    body: UserCreateIn,
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> UserOut:
    username = body.username.strip().lower()
    if session.exec(select(User).where(User.username == username)).first():
        raise HTTPException(status_code=409, detail=f"Username '{username}' already exists.")

    user = User(
        username=username,
        display_name=body.display_name.strip() or username,
        password_hash=hash_password(body.password),
        role=body.role,
        is_active=body.is_active,
        created_by=admin.username,
    )
    session.add(user)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=f"Username '{username}' already exists.") from exc
    session.refresh(user)
    return user_to_out(user)


@router.patch("/{user_id}", response_model=UserOut)
def update_user(
    user_id: str,
    body: UserUpdateIn,
    request: Request,
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> UserOut:
    with _ADMIN_MUTATION_LOCK:
        target = session.get(User, user_id)
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")

        # Prevent locking out the last active admin
        active_admins = session.exec(
            select(User).where(User.role == "admin", User.is_active == True)  # noqa: E712
        ).all()
        is_last_active_admin = len(active_admins) == 1 and active_admins[0].id == target.id

        if is_last_active_admin:
            if body.role is not None and body.role != "admin":
                raise HTTPException(status_code=400, detail="Cannot demote the last active administrator.")
            if body.is_active is False:
                raise HTTPException(status_code=400, detail="Cannot disable the last active administrator.")

        must_revoke = False
        if body.display_name is not None:
            target.display_name = body.display_name.strip() or target.username
        if body.role is not None:
            target.role = body.role
        if body.is_active is not None:
            target.is_active = body.is_active
            if not body.is_active:
                must_revoke = True
        if body.new_password:
            target.password_hash = hash_password(body.new_password)
            must_revoke = True

        target.updated_at = utcnow()
        session.add(target)
        session.commit()
        session.refresh(target)

    if must_revoke:
        if target.id == admin.id and body.is_active is not False:
            current_raw = extract_token_from_request(request)
            current_hash = hash_token(current_raw) if current_raw else None
            revoke_all_user_sessions(session, target.id, exclude_token_hash=current_hash)
        else:
            revoke_all_user_sessions(session, target.id)

    return user_to_out(target)


@router.delete("/{user_id}")
def delete_user(
    user_id: str,
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    with _ADMIN_MUTATION_LOCK:
        target = session.get(User, user_id)
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")
        if target.id == admin.id:
            raise HTTPException(status_code=400, detail="Cannot delete your own currently signed-in account.")

        active_admins = session.exec(
            select(User).where(User.role == "admin", User.is_active == True)  # noqa: E712
        ).all()
        if len(active_admins) == 1 and active_admins[0].id == target.id:
            raise HTTPException(status_code=400, detail="Cannot delete the last active administrator.")

        revoke_all_user_sessions(session, target.id)
        sessions = session.exec(select(UserSession).where(UserSession.user_id == target.id)).all()
        for s in sessions:
            session.delete(s)
        session.delete(target)
        session.commit()
    return {"status": "deleted", "user_id": user_id}
