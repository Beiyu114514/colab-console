import logging

from fastapi import APIRouter, Depends, Query
from sqlmodel import Session

from app.core.db import get_engine, get_session
from app.core.security import require_admin, require_operator, require_viewer
from app.models.entities import User
from app.models.schemas import (
    ComputeUnitConfigOut,
    ComputeUnitConfigUpdateIn,
    ComputeUnitsHistoryOut,
    ComputeUnitsOverviewOut,
)
from app.providers.registry import registry
from app.services.compute_units import (
    build_compute_units_history,
    build_compute_units_overview,
    config_to_out,
    get_or_create_compute_unit_config,
    sample_compute_units,
    update_compute_unit_config,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/compute-units", tags=["compute-units"])


@router.get("/overview", response_model=ComputeUnitsOverviewOut)
def get_compute_units_overview(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> ComputeUnitsOverviewOut:
    return build_compute_units_overview(session, mode=registry.mode)


@router.get("/history", response_model=ComputeUnitsHistoryOut)
def get_compute_units_history(
    hours: int = Query(default=24, ge=1, le=720),
    limit: int = Query(default=360, ge=1, le=2000),
    tz_offset_minutes: int = Query(default=0, ge=-840, le=840),
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> ComputeUnitsHistoryOut:
    return build_compute_units_history(
        session,
        hours=hours,
        limit=limit,
        mode=registry.mode,
        tz_offset_minutes=tz_offset_minutes,
    )


@router.post("/sample", response_model=ComputeUnitsOverviewOut)
async def trigger_compute_units_sample(
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> ComputeUnitsOverviewOut:
    mode = registry.mode
    await sample_compute_units(session, mode=mode, publish_event=True)
    return build_compute_units_overview(session, mode=mode)


@router.get("/config", response_model=ComputeUnitConfigOut)
def get_compute_units_config(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> ComputeUnitConfigOut:
    cfg = get_or_create_compute_unit_config(session, mode=registry.mode)
    return config_to_out(cfg)


@router.patch("/config", response_model=ComputeUnitConfigOut)
async def patch_compute_units_config(
    body: ComputeUnitConfigUpdateIn,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> ComputeUnitConfigOut:
    mode = registry.mode
    cfg = update_compute_unit_config(session, body, mode=mode)
    out = config_to_out(cfg)
    if "manual_balance_cu" in body.model_fields_set or "custom_rates" in body.model_fields_set:
        try:
            with Session(get_engine()) as sample_session:
                await sample_compute_units(sample_session, mode=mode, publish_event=True)
        except Exception as exc:
            logger.warning("Post-config compute units sample failed (mode=%s): %s", mode, exc)
    return out
