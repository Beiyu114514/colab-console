import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from typing import Optional

from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, Response, WebSocket
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.db import get_engine, get_session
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


_USERNAME_RE = re.compile(r"^[a-z0-9._-]+$")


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


async def hash_password_async(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, stored_hash: str) -> bool:
    return await asyncio.to_thread(verify_password, password, stored_hash)


def generate_session_token() -> str:
    return secrets.token_urlsafe(36)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class LoginRateLimiter:
    """Thread-safe bounded in-memory brute-force guard keyed by (ip, username) and per-IP spray bucket."""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, window_seconds: int, now: Optional[float] = None) -> list[float]:
        cur = time.monotonic() if now is None else now
        existing = self._failures.get(key)
        if not existing:
            self._failures.pop(key, None)
            return []
        kept = [ts for ts in existing if cur - ts < window_seconds]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)
        return kept

    def _enforce_capacity(
        self,
        window_seconds: int,
        max_keys: int,
        now: float,
        user_limit: int,
        ip_limit: int,
    ) -> None:
        if len(self._failures) < max_keys:
            return
        for k in list(self._failures.keys()):
            self._prune(k, window_seconds, now=now)
        if len(self._failures) < max_keys:
            return

        # Evict in batches (~10% of capacity) to avoid sorting O(N log N) on every call,
        # and ALWAYS evict unlocked / low-count buckets ahead of actively locked buckets.
        batch_extra = max(1, max_keys // 10)
        to_evict = min(len(self._failures), (len(self._failures) - max_keys) + batch_extra)

        def _eviction_rank(k: str) -> tuple[int, int, float]:
            attempts = self._failures.get(k) or []
            limit = ip_limit if k.startswith("ip:") else user_limit
            is_locked = 1 if len(attempts) >= limit else 0
            last_ts = attempts[-1] if attempts else 0.0
            return (is_locked, len(attempts), last_ts)

        evict_keys = sorted(self._failures.keys(), key=_eviction_rank)[:to_evict]
        for k in evict_keys:
            self._failures.pop(k, None)

    def check_locked(self, ip: str, username: str) -> Optional[int]:
        settings = get_settings()
        now = time.monotonic()
        window = settings.login_lockout_seconds
        user_key = f"user:{ip}:{username.lower()}"
        ip_key = f"ip:{ip}"
        ip_limit = max(settings.login_max_attempts * 4, 20)

        with self._lock:
            user_attempts = self._prune(user_key, window, now=now)
            if len(user_attempts) >= settings.login_max_attempts:
                remaining = int(window - (now - user_attempts[0]))
                return max(1, remaining)

            ip_attempts = self._prune(ip_key, window, now=now)
            if len(ip_attempts) >= ip_limit:
                remaining = int(window - (now - ip_attempts[0]))
                return max(1, remaining)

            return None

    def acquire_attempt(self, ip: str, username: str) -> tuple[Optional[float], Optional[int]]:
        """Atomically checks lockout and reserves a failure slot before expensive scrypt verification."""
        settings = get_settings()
        now = time.monotonic()
        window = settings.login_lockout_seconds
        max_keys = max(16, settings.login_rate_limit_max_keys)
        user_limit = settings.login_max_attempts
        ip_limit = max(user_limit * 4, 20)
        user_key = f"user:{ip}:{username.lower()}"
        ip_key = f"ip:{ip}"

        with self._lock:
            user_attempts = self._prune(user_key, window, now=now)
            if len(user_attempts) >= user_limit:
                remaining = int(window - (now - user_attempts[0]))
                return None, max(1, remaining)

            ip_attempts = self._prune(ip_key, window, now=now)
            if len(ip_attempts) >= ip_limit:
                remaining = int(window - (now - ip_attempts[0]))
                return None, max(1, remaining)

            for key in (user_key, ip_key):
                if key not in self._failures:
                    self._enforce_capacity(window, max_keys, now=now, user_limit=user_limit, ip_limit=ip_limit)
                kept = self._prune(key, window, now=now)
                kept.append(now)
                self._failures[key] = kept
            return now, None

    def record_failure(self, ip: str, username: str) -> None:
        settings = get_settings()
        now = time.monotonic()
        window = settings.login_lockout_seconds
        max_keys = max(16, settings.login_rate_limit_max_keys)
        user_limit = settings.login_max_attempts
        ip_limit = max(user_limit * 4, 20)

        with self._lock:
            for key in (f"user:{ip}:{username.lower()}", f"ip:{ip}"):
                if key not in self._failures:
                    self._enforce_capacity(window, max_keys, now=now, user_limit=user_limit, ip_limit=ip_limit)
                kept = self._prune(key, window, now=now)
                kept.append(now)
                self._failures[key] = kept

    def reset(self, ip: str, username: str, attempt_ts: Optional[float] = None) -> None:
        with self._lock:
            self._failures.pop(f"user:{ip}:{username.lower()}", None)
            if attempt_ts is not None:
                ip_key = f"ip:{ip}"
                ip_attempts = self._failures.get(ip_key)
                if ip_attempts:
                    try:
                        ip_attempts.remove(attempt_ts)
                    except ValueError:
                        pass
                    if not ip_attempts:
                        self._failures.pop(ip_key, None)

    def clear_all(self) -> None:
        with self._lock:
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


def revoke_all_user_sessions(
    session: Session,
    user_id: str,
    exclude_token_hash: Optional[str] = None,
) -> None:
    rows = session.exec(
        select(UserSession).where(UserSession.user_id == user_id, UserSession.revoked == False)  # noqa: E712
    ).all()
    for s in rows:
        if exclude_token_hash and s.token_hash == exclude_token_hash:
            continue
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
    response.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
    )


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


def _console_unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Authentication required. Please sign in.",
        headers={"X-Auth-Scope": "console"},
    )


def get_current_user(
    request: Request,
    session: Session = Depends(get_session),
) -> User:
    user = resolve_user_by_token(session, extract_token_from_request(request))
    if not user:
        raise _console_unauthorized()
    return user


def get_current_user_short_session(request: Request) -> User:
    """Authenticates streaming endpoints using a short-lived Session so DB connections are never pinned."""
    raw_token = extract_token_from_request(request)
    with Session(get_engine()) as session:
        user = resolve_user_by_token(session, raw_token)
        if not user:
            raise _console_unauthorized()
        session.expunge(user)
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


def require_stream_role(min_role: str):
    """Role dependency for SSE / StreamingResponse endpoints that releases the DB session immediately."""
    min_level = ROLE_LEVEL[min_role]

    def _checker(user: User = Depends(get_current_user_short_session)) -> User:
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
require_stream_viewer = require_stream_role("viewer")


def is_allowed_http_csrf(
    origin: str,
    referer: str,
    sec_fetch_site: str,
) -> bool:
    """Validates Origin/Referer/Sec-Fetch-Site headers for cookie-authenticated state-changing HTTP requests."""
    allowed = {o.strip().rstrip("/").lower() for o in get_settings().allowed_origins if o.strip()}
    sfs = sec_fetch_site.strip().lower()
    if sfs == "cross-site":
        return False

    clean_origin = origin.strip().rstrip("/").lower()
    if clean_origin:
        return clean_origin in allowed

    clean_ref = referer.strip()
    if clean_ref:
        parsed = urlsplit(clean_ref)
        if not parsed.scheme or not parsed.netloc:
            return False
        ref_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        return ref_origin in allowed

    if sfs:
        return sfs == "same-origin"

    # Non-browser HTTP clients (CLI/SDK/tests) without Origin/Referer/Sec-Fetch-Site
    return True


def is_allowed_websocket_origin(websocket: WebSocket) -> bool:
    """Prevents Cross-Site WebSocket Hijacking (CSWSH) by validating the browser Origin header."""
    origin = (websocket.headers.get("origin") or "").strip().rstrip("/")
    if origin:
        allowed = {o.strip().rstrip("/").lower() for o in get_settings().allowed_origins if o.strip()}
        return origin.lower() in allowed
    sec_fetch_site = (websocket.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "same-site", "none"):
        return False
    return True


def authenticate_websocket_user(
    websocket: WebSocket,
    session: Session,
    min_role: str = "operator",
) -> Optional[User]:
    if not is_allowed_websocket_origin(websocket):
        return None
    settings = get_settings()
    raw_token: Optional[str] = None
    auth_header = websocket.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        raw_token = auth_header[7:].strip()
    if not raw_token:
        raw_token = websocket.cookies.get(settings.session_cookie_name)

    user = resolve_user_by_token(session, raw_token)
    if not user:
        return None
    if ROLE_LEVEL.get(user.role, 0) < ROLE_LEVEL[min_role]:
        return None
    return user


def bootstrap_initial_admin(session: Session) -> Optional[User]:
    """Creates an initial admin account from .env if users table is empty.

    Fails fast on partial or invalid INITIAL_ADMIN_* configuration so a misconfigured
    deployment never boots silently with /api/v1/users/auth/setup exposed publicly.
    """
    existing = session.exec(select(User)).first()
    if existing:
        return None
    settings = get_settings()
    raw_username = settings.initial_admin_username.strip()
    password = settings.initial_admin_password
    if not raw_username and not password:
        return None

    username = raw_username.lower()
    if not username or not password:
        raise ValueError(
            "Both INITIAL_ADMIN_USERNAME and INITIAL_ADMIN_PASSWORD must be set together "
            "to bootstrap the initial administrator."
        )
    if not (3 <= len(username) <= 64) or not _USERNAME_RE.match(username):
        raise ValueError(
            "Invalid INITIAL_ADMIN_USERNAME: must be 3-64 characters matching [a-zA-Z0-9._-]."
        )
    if not (8 <= len(password) <= 128):
        raise ValueError(
            "Invalid INITIAL_ADMIN_PASSWORD: length must be between 8 and 128 characters."
        )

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
