import asyncio
from datetime import timedelta
import json
import math

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, field_validator
from sqlalchemy import and_, func, not_, or_, update
from sqlmodel import Session, select
from sse_starlette.sse import EventSourceResponse

from app.core.db import get_session
from app.core.events import event_bus
from app.core.security import require_admin, require_stream_viewer, require_viewer
from app.models.entities import AlertEvent, AlertRule, Deployment, MetricSample, Project, RuntimeRecord, User, utcnow
from app.models.schemas import AlertEventOut, AlertRuleCreateIn, AlertRuleOut, DashboardSummaryOut
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.alert_service import validate_webhook_url
from app.services.compute_units import get_dashboard_compute_units_snapshot

router = APIRouter(prefix="/api/v1", tags=["observability"])


class AlertRuleToggleIn(BaseModel):
    enabled: bool
    threshold: float | None = None
    webhook_url: str | None = None

    @field_validator("threshold")
    @classmethod
    def _validate_threshold(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError("threshold must be a finite non-negative number.")
        return value


@router.get("/dashboard/summary", response_model=DashboardSummaryOut)
def get_dashboard_summary(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> DashboardSummaryOut:
    mode = registry.mode
    runtimes = list(
        session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.provider_mode == mode,
                RuntimeRecord.status != "DELETED",
            )
        ).all()
    )
    ready_runtimes = [r for r in runtimes if r.status == "READY"]
    mode_rt_ids = [r.id for r in runtimes]
    ready_rt_ids = [r.id for r in ready_runtimes]

    total_projects = int(session.exec(select(func.count(Project.id))).one() or 0)

    mode_all_rt_ids_subq = select(RuntimeRecord.id).where(RuntimeRecord.provider_mode == mode)
    if mode == "live":
        global_alert_cond = and_(
            AlertEvent.runtime_id.is_(None),  # type: ignore[union-attr]
            not_(AlertEvent.title.startswith("[Sandbox] ")),  # type: ignore[attr-defined]
        )
    else:
        global_alert_cond = and_(
            AlertEvent.runtime_id.is_(None),  # type: ignore[union-attr]
            or_(
                not_(AlertEvent.rule_type.startswith("CCU_")),  # type: ignore[attr-defined]
                AlertEvent.title.startswith("[Sandbox] "),  # type: ignore[attr-defined]
            ),
        )
    active_alerts_24h = int(
        session.exec(
            select(func.count(AlertEvent.id)).where(
                AlertEvent.created_at >= utcnow() - timedelta(hours=24),
                or_(
                    global_alert_cond,
                    AlertEvent.runtime_id.in_(mode_all_rt_ids_subq),  # type: ignore[attr-defined]
                ),
            )
        ).one()
        or 0
    )

    if mode_rt_ids:
        running_deployments = int(
            session.exec(
                select(func.count(Deployment.id)).where(
                    Deployment.runtime_id.in_(mode_rt_ids),  # type: ignore[attr-defined]
                    Deployment.status.in_(["SYNCING", "BUILDING", "RUNNING"]),  # type: ignore[attr-defined]
                )
            ).one()
            or 0
        )
    else:
        running_deployments = 0

    utils: list[float] = []
    vram_used = 0.0
    vram_total = 0.0
    if ready_rt_ids:
        latest_subq = (
            select(
                MetricSample.runtime_id,
                func.max(MetricSample.id).label("max_id"),
            )
            .where(MetricSample.runtime_id.in_(ready_rt_ids))  # type: ignore[attr-defined]
            .group_by(MetricSample.runtime_id)
            .subquery()
        )
        latest_metrics = session.exec(
            select(MetricSample).join(latest_subq, MetricSample.id == latest_subq.c.max_id)
        ).all()
        for m in latest_metrics:
            if m.gpu_mem_total_mb > 0:
                utils.append(m.gpu_util_pct)
                vram_used += m.gpu_mem_used_mb
                vram_total += m.gpu_mem_total_mb

    avg_gpu = round(sum(utils) / len(utils), 1) if utils else 0.0
    ccu_snap = get_dashboard_compute_units_snapshot(session, mode)
    return DashboardSummaryOut(
        total_runtimes=len(runtimes),
        ready_runtimes=len(ready_runtimes),
        total_projects=total_projects,
        running_deployments=running_deployments,
        active_alerts_24h=active_alerts_24h,
        avg_gpu_util_pct=avg_gpu,
        total_vram_used_mb=round(vram_used, 1),
        total_vram_total_mb=round(vram_total, 1),
        **ccu_snap,
    )


@router.get("/alerts/rules", response_model=list[AlertRuleOut])
def list_alert_rules(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[AlertRuleOut]:
    rows = session.exec(select(AlertRule).order_by(AlertRule.created_at.desc())).all()
    return [AlertRuleOut(**r.model_dump()) for r in rows]


@router.post("/alerts/rules", response_model=AlertRuleOut)
def create_alert_rule(
    body: AlertRuleCreateIn,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> AlertRuleOut:
    webhook_url = validate_webhook_url(body.webhook_url)
    rule = AlertRule(
        name=body.name.strip(),
        rule_type=body.rule_type,
        threshold=body.threshold,
        webhook_url=webhook_url,
        enabled=body.enabled,
    )
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return AlertRuleOut(**rule.model_dump())


@router.patch("/alerts/rules/{rule_id}", response_model=AlertRuleOut)
def update_alert_rule(
    rule_id: str,
    body: AlertRuleToggleIn,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> AlertRuleOut:
    rule = session.get(AlertRule, rule_id)
    if not rule:
        raise ColabAPIError("Alert rule not found", status_code=404)
    rule.enabled = body.enabled
    if body.threshold is not None:
        rule.threshold = body.threshold
    if body.webhook_url is not None:
        rule.webhook_url = validate_webhook_url(body.webhook_url)
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return AlertRuleOut(**rule.model_dump())


@router.delete("/alerts/rules/{rule_id}")
def delete_alert_rule(
    rule_id: str,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    rule = session.get(AlertRule, rule_id)
    if not rule:
        raise ColabAPIError("Alert rule not found", status_code=404)
    # Detach referencing AlertEvents explicitly so existing SQLite DBs with FK enforcement never 500
    session.exec(
        update(AlertEvent)
        .where(AlertEvent.rule_id == rule_id)
        .values(rule_id=None)
    )
    session.delete(rule)
    session.commit()
    return {"status": "deleted", "rule_id": rule_id}


@router.get("/alerts/events", response_model=list[AlertEventOut])
def list_alert_events(
    limit: int = Query(default=50, ge=1, le=200),
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[AlertEventOut]:
    rows = session.exec(select(AlertEvent).order_by(AlertEvent.created_at.desc()).limit(limit)).all()
    return [AlertEventOut(**e.model_dump()) for e in rows]


@router.get("/events/stream")
async def stream_global_events(
    request: Request,
    _user: User = Depends(require_stream_viewer),
):
    async def _gen():
        q = event_bus.subscribe_global()
        try:
            yield {"event": "connected", "data": json.dumps({"status": "ok"})}
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield {"event": msg["type"], "data": json.dumps(msg)}
                except TimeoutError:
                    yield {"event": "ping", "data": "{}"}
        finally:
            event_bus.unsubscribe_global(q)

    return EventSourceResponse(_gen())
