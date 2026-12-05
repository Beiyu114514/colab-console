from datetime import datetime, timedelta, timezone
import secrets
from typing import Optional

from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.crypto import get_vault
from app.models.entities import OAuthAccount, utcnow
from app.providers.base import ColabAPIError, ColabControlProvider
from app.providers.colab_control import (
    build_google_authorize_url,
    exchange_code_for_tokens,
    fetch_google_userinfo,
    refresh_oauth_access_token,
)

# Simple in-memory CSRF state store for OAuth login flows
_PENDING_OAUTH_STATES: dict[str, datetime] = {}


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


async def get_valid_access_token(session: Session, mode: str) -> str:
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

    now = utcnow()
    expires_at = acc.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if expires_at and expires_at > now + timedelta(seconds=300):
        return vault.decrypt_str(acc.enc_access_token)

    refresh_token = vault.decrypt_str(acc.enc_refresh_token)
    if not refresh_token:
        raise ColabAPIError(
            "OAuth access token expired and no refresh token is stored. Please re-authenticate.",
            status_code=401,
            reason="TOKEN_EXPIRED",
        )

    refreshed = await refresh_oauth_access_token(refresh_token)
    new_access = refreshed["access_token"]
    expires_in = int(refreshed.get("expires_in", 3600))
    acc.enc_access_token = vault.encrypt_str(new_access)
    acc.expires_at = now + timedelta(seconds=expires_in)
    acc.updated_at = now
    session.add(acc)
    session.commit()
    return new_access
