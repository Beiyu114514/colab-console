import asyncio
from datetime import datetime, timedelta, timezone
import logging
import secrets
from typing import Literal, Optional
import weakref

from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.crypto import get_vault
from app.models.entities import AppSetting, OAuthAccount, utcnow
from app.providers.base import ColabAPIError, ColabControlProvider
from app.providers.colab_control import (
    build_google_authorize_url,
    exchange_code_for_tokens,
    fetch_google_userinfo,
    refresh_oauth_access_token,
)

logger = logging.getLogger(__name__)
_PROVIDER_MODE_SETTING_KEY = "provider_mode"

# Simple in-memory CSRF state store for OAuth login flows
_PENDING_OAUTH_STATES: dict[str, datetime] = {}
_OAUTH_REFRESH_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _get_oauth_refresh_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _OAUTH_REFRESH_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _OAUTH_REFRESH_LOCKS[loop] = lock
    return lock


def create_oauth_login_url() -> tuple[str, str]:
    settings = get_settings()
    if not settings.has_google_oauth_config:
        raise ColabAPIError(
            "Google OAuth credentials are not configured in .env (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET).",
            status_code=400,
            reason="OAUTH_NOT_CONFIGURED",
        )
    state = secrets.token_urlsafe(24)
    _PENDING_OAUTH_STATES[state] = utcnow() + timedelta(minutes=10)
    return build_google_authorize_url(state), state


def validate_oauth_state(state: str) -> bool:
    exp = _PENDING_OAUTH_STATES.pop(state, None)
    if exp is None:
        return False
    return exp > utcnow()


def persist_provider_mode(session: Session, mode: Literal["mock", "live"]) -> None:
    row = session.get(AppSetting, _PROVIDER_MODE_SETTING_KEY)
    now = utcnow()
    if row is None:
        row = AppSetting(key=_PROVIDER_MODE_SETTING_KEY, value=mode, updated_at=now)
    else:
        row.value = mode
        row.updated_at = now
    session.add(row)
    session.commit()


def restore_persisted_provider_mode(session: Session) -> Literal["mock", "live"]:
    """Restores the last persisted provider mode across backend restarts/upgrades."""
    from app.providers.registry import registry

    settings = get_settings()
    row = session.get(AppSetting, _PROVIDER_MODE_SETTING_KEY)
    if row is not None and row.value in ("mock", "live"):
        target: Literal["mock", "live"] = "live" if row.value == "live" else "mock"
        if target == "live" and not settings.has_google_oauth_config:
            logger.warning(
                "Persisted provider_mode is 'live', but Google OAuth credentials are missing; staying in '%s' mode",
                registry.mode,
            )
            return registry.mode
        return registry.set_mode(target)

    # Seamless upgrade path: if user already bound a live OAuth account before app_settings existed,
    # stay in live mode instead of silently reverting to mock on container restart.
    if settings.has_google_oauth_config:
        live_acc = session.exec(
            select(OAuthAccount).where(OAuthAccount.mode == "live")
        ).first()
        if live_acc is not None:
            logger.info("Detected existing live OAuth account (%s); restoring 'live' provider mode", live_acc.email)
            return registry.set_mode("live")

    return registry.mode


def ensure_mock_account(session: Session) -> OAuthAccount:
    acc = session.exec(select(OAuthAccount).where(OAuthAccount.mode == "mock")).first()
    if acc:
        return acc
    vault = get_vault()
    acc = OAuthAccount(
        email="demo-pro-plus@colab.local",
        display_name="Colab Sandbox User",
        subscription_tier="SUBSCRIPTION_TIER_PRO_PLUS",
        mode="mock",
        enc_access_token=vault.encrypt_str("mock-oauth-access-token"),
        enc_refresh_token=vault.encrypt_str("mock-oauth-refresh-token"),
        scopes="https://www.googleapis.com/auth/colaboratory",
        expires_at=utcnow() + timedelta(days=30),
    )
    session.add(acc)
    session.commit()
    session.refresh(acc)
    return acc


def get_active_account(session: Session, mode: str) -> Optional[OAuthAccount]:
    if mode == "mock":
        return ensure_mock_account(session)
    return session.exec(
        select(OAuthAccount).where(OAuthAccount.mode == "live").order_by(OAuthAccount.updated_at.desc())
    ).first()


async def complete_google_oauth_callback(
    session: Session,
    code: str,
    control_provider: ColabControlProvider,
) -> OAuthAccount:
    token_data = await exchange_code_for_tokens(code)
    access_token = token_data["access_token"]
    refresh_token = token_data.get("refresh_token", "")
    expires_in = int(token_data.get("expires_in", 3600))
    scopes = token_data.get("scope", "")

    userinfo = await fetch_google_userinfo(access_token)
    email = userinfo.get("email", "unknown@google.com")
    display_name = userinfo.get("name", email)

    tier = "SUBSCRIPTION_TIER_FREE"
    try:
        sub = await control_provider.get_subscription(access_token)
        tier = sub.get("tier", tier)
    except Exception:
        pass

    vault = get_vault()
    acc = session.exec(select(OAuthAccount).where(OAuthAccount.email == email)).first()
    now = utcnow()
    if acc is None:
        acc = OAuthAccount(
            email=email,
            display_name=display_name,
            subscription_tier=tier,
            mode="live",
            enc_access_token=vault.encrypt_str(access_token),
            enc_refresh_token=vault.encrypt_str(refresh_token),
            scopes=scopes,
            expires_at=now + timedelta(seconds=expires_in),
        )
        session.add(acc)
    else:
        acc.display_name = display_name
        acc.subscription_tier = tier
        acc.mode = "live"
        acc.enc_access_token = vault.encrypt_str(access_token)
        if refresh_token:
            acc.enc_refresh_token = vault.encrypt_str(refresh_token)
        acc.scopes = scopes or acc.scopes
        acc.expires_at = now + timedelta(seconds=expires_in)
        acc.updated_at = now
        session.add(acc)
    session.commit()
    session.refresh(acc)
    return acc


async def get_valid_access_token(
    session: Session,
    mode: str,
    *,
    force_refresh: bool = False,
) -> str:
    acc = get_active_account(session, mode)
    if acc is None:
        raise ColabAPIError(
            "Not authenticated with Google Colab. Please sign in with Google OAuth first.",
            status_code=401,
            reason="UNAUTHENTICATED",
        )
    vault = get_vault()
    if mode == "mock":
        return vault.decrypt_str(acc.enc_access_token) or "mock-oauth-access-token"

    def _is_fresh(account: OAuthAccount, now_ts: datetime) -> bool:
        exp = account.expires_at
        if exp is not None and exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return bool(exp and exp > now_ts + timedelta(seconds=300))

    now = utcnow()
    if not force_refresh and _is_fresh(acc, now):
        return vault.decrypt_str(acc.enc_access_token)

    async with _get_oauth_refresh_lock():
        # Re-read latest row in case a sibling coroutine just completed the refresh
        fresh_acc = session.get(OAuthAccount, acc.id)
        if fresh_acc is None:
            raise ColabAPIError(
                "Not authenticated with Google Colab. Please sign in with Google OAuth first.",
                status_code=401,
                reason="UNAUTHENTICATED",
            )
        session.refresh(fresh_acc)
        now = utcnow()
        if not force_refresh and _is_fresh(fresh_acc, now):
            return vault.decrypt_str(fresh_acc.enc_access_token)

        refresh_token = vault.decrypt_str(fresh_acc.enc_refresh_token)
        if not refresh_token:
            raise ColabAPIError(
                "OAuth access token expired and no refresh token is stored. Please re-authenticate.",
                status_code=401,
                reason="TOKEN_EXPIRED",
            )

        refreshed = await refresh_oauth_access_token(refresh_token)
        new_access = refreshed["access_token"]
        new_refresh = refreshed.get("refresh_token")
        expires_in = int(refreshed.get("expires_in", 3600))
        fresh_acc.enc_access_token = vault.encrypt_str(new_access)
        if new_refresh:
            fresh_acc.enc_refresh_token = vault.encrypt_str(new_refresh)
        fresh_acc.expires_at = now + timedelta(seconds=expires_in)
        fresh_acc.updated_at = now
        session.add(fresh_acc)
        session.commit()
        return new_access
