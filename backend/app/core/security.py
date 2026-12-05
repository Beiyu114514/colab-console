from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import secrets
import time
from typing import Optional

from fastapi import Depends, HTTPException, Request, Response, WebSocket
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.db import get_session
from app.models.entities import User, UserSession, utcnow
from app.models.schemas import UserOut

ROLE_LEVEL: dict[str, int] = {
    "viewer": 1,
    "operator": 2,
    "admin": 3,
}

# Scrypt parameters (strong interactive KDF using Python stdlib)
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, n_s, r_s, p_s, salt_hex, dk_hex = stored_hash.split("$")
        if algo != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def generate_session_token() -> str:
    return secrets.token_urlsafe(36)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class LoginRateLimiter:
    """In-memory brute-force guard keyed by (ip, username)."""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = defaultdict(list)

    def _prune(self, key: str, window_seconds: int) -> list[float]:
        now = time.monotonic()
        kept = [ts for ts in self._failures[key] if now - ts < window_seconds]
        self._failures[key] = kept
        return kept

    def check_locked(self, ip: str, username: str) -> Optional[int]:
        settings = get_settings()
        key = f"{ip}:{username.lower()}"
        attempts = self._prune(key, settings.login_lockout_seconds)
        if len(attempts) >= settings.login_max_attempts:
            oldest = attempts[0]
            remaining = int(settings.login_lockout_seconds - (time.monotonic() - oldest))
            return max(1, remaining)
        return None

    def record_failure(self, ip: str, username: str) -> None:
        key = f"{ip}:{username.lower()}"
        self._failures[key].append(time.monotonic())

    def reset(self, ip: str, username: str) -> None:
        key = f"{ip}:{username.lower()}"
        self._failures.pop(key, None)

    def clear_all(self) -> None:
        self._failures.clear()


login_rate_limiter = LoginRateLimiter()


def user_to_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        display_name=user.display_name or user.username,
        role=user.role,  # type: ignore[arg-type]
        is_active=user.is_active,
        created_by=user.created_by,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
    )


def create_user_session(
    session: Session,
    user: User,
    ip_address: str = "",
    user_agent: str = "",
) -> tuple[str, UserSession]:
    settings = get_settings()
    raw_token = generate_session_token()
    now = utcnow()
    sess = UserSession(
        user_id=user.id,
        token_hash=hash_token(raw_token),
        ip_address=ip_address[:64],
        user_agent=user_agent[:240],
        expires_at=now + timedelta(hours=settings.session_ttl_hours),
        revoked=False,
        created_at=now,
        last_used_at=now,
    )
    user.last_login_at = now
    user.updated_at = now
    session.add(sess)
    session.add(user)
    session.commit()
    session.refresh(sess)
    return raw_token, sess


def revoke_all_user_sessions(session: Session, user_id: str) -> None:
    rows = session.exec(
        select(UserSession).where(UserSession.user_id == user_id, UserSession.revoked == False)  # noqa: E712
    ).all()
    for s in rows:
        s.revoked = True
        session.add(s)
    session.commit()


def set_session_cookie(response: Response, raw_token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        max_age=settings.session_ttl_hours * 3600,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(key=settings.session_cookie_name, path="/")


def extract_token_from_request(request: Request) -> Optional[str]:
    settings = get_settings()
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        tok = auth_header[7:].strip()
        if tok:
            return tok
    cookie_tok = request.cookies.get(settings.session_cookie_name)
    if cookie_tok:
        return cookie_tok
    query_tok = request.query_params.get("token")
    if query_tok:
        return query_tok
    return None


def resolve_user_by_token(session: Session, raw_token: Optional[str]) -> Optional[User]:
    if not raw_token:
        return None
    th = hash_token(raw_token)
    sess = session.exec(
        select(UserSession).where(UserSession.token_hash == th, UserSession.revoked == False)  # noqa: E712
    ).first()
    if not sess:
        return None

    exp = sess.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp <= utcnow():
        sess.revoked = True
        session.add(sess)
        session.commit()
        return None

    user = session.get(User, sess.user_id)
    if not user or not user.is_active:
        return None
    return user


def get_optional_user(
    request: Request,
    session: Session = Depends(get_session),
) -> Optional[User]:
    return resolve_user_by_token(session, extract_token_from_request(request))


def get_current_user(
    request: Request,
    session: Session = Depends(get_session),
) -> User:
    user = resolve_user_by_token(session, extract_token_from_request(request))
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required. Please sign in.")
    return user


def require_role(min_role: str):
    min_level = ROLE_LEVEL[min_role]

    def _checker(user: User = Depends(get_current_user)) -> User:
        if ROLE_LEVEL.get(user.role, 0) < min_level:
            raise HTTPException(
                status_code=403,
                detail=f"Insufficient permissions: requires '{min_role}' role (current: '{user.role}').",
            )
        return user

    return _checker


require_viewer = require_role("viewer")
require_operator = require_role("operator")
require_admin = require_role("admin")


def authenticate_websocket_user(
    websocket: WebSocket,
    session: Session,
    min_role: str = "operator",
) -> Optional[User]:
    settings = get_settings()
    raw_token: Optional[str] = None
    auth_header = websocket.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        raw_token = auth_header[7:].strip()
    if not raw_token:
        raw_token = websocket.cookies.get(settings.session_cookie_name)
    if not raw_token:
        raw_token = websocket.query_params.get("token")

    user = resolve_user_by_token(session, raw_token)
    if not user:
        return None
    if ROLE_LEVEL.get(user.role, 0) < ROLE_LEVEL[min_role]:
        return None
    return user


def bootstrap_initial_admin(session: Session) -> Optional[User]:
    """Creates an initial admin account from .env if users table is empty."""
    existing = session.exec(select(User)).first()
    if existing:
        return None
    settings = get_settings()
    username = settings.initial_admin_username.strip()
    password = settings.initial_admin_password
    if not username or len(password) < 8:
        return None
    admin = User(
        username=username,
        display_name="Administrator",
        password_hash=hash_password(password),
        role="admin",
        is_active=True,
        created_by="env_bootstrap",
    )
    session.add(admin)
    session.commit()
    session.refresh(admin)
    return admin
