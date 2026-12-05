from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from sqlmodel import Session

from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import require_admin, require_viewer
from app.models.entities import OAuthAccount, User
from app.models.schemas import ModeSwitchIn, SystemStatusOut
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.auth_service import (
    complete_google_oauth_callback,
    create_oauth_login_url,
    get_active_account,
    validate_oauth_state,
)
from app.services.runtime_service import seed_demo_data_if_empty, sync_runtimes_from_provider

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.get("/status", response_model=SystemStatusOut)
async def get_auth_status(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> SystemStatusOut:
    settings = get_settings()
    mode = registry.mode
    acc = get_active_account(session, mode)
    return SystemStatusOut(
        mode=mode,
        has_google_oauth_config=settings.has_google_oauth_config,
        authenticated=acc is not None,
        account_email=acc.email if acc else None,
        subscription_tier=acc.subscription_tier if acc else "SUBSCRIPTION_TIER_FREE",
        colab_api_base_url=settings.colab_api_base_url,
        monitor_interval_seconds=settings.monitor_interval_seconds,
        token_refresh_lead_seconds=settings.token_refresh_lead_seconds,
    )


@router.post("/mode", response_model=SystemStatusOut)
async def switch_mode(
    body: ModeSwitchIn,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> SystemStatusOut:
    registry.set_mode(body.mode)
    if body.mode == "mock":
        await seed_demo_data_if_empty()
    return await get_auth_status(_admin, session)


@router.get("/google/login")
async def google_login(_admin: User = Depends(require_admin)) -> dict[str, str]:
    url, _state = create_oauth_login_url()
    return {"authorize_url": url}


@router.get("/google/callback")
async def google_callback(
    code: str = Query(...),
    state: str = Query(...),
    session: Session = Depends(get_session),
):
    if not validate_oauth_state(state):
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    settings = get_settings()
    registry.set_mode("live")
    await complete_google_oauth_callback(session, code, registry.live_control)
    try:
        await sync_runtimes_from_provider(session)
    except Exception:
        pass
    return RedirectResponse(url=f"{settings.frontend_url.rstrip('/')}/?auth=ok")


@router.post("/logout")
async def logout(
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    if registry.mode == "live":
        acc = get_active_account(session, "live")
        if acc:
            session.delete(acc)
            session.commit()
    return {"status": "logged_out"}
