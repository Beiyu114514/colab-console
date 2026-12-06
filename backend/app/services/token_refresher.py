from datetime import datetime, timezone
import logging
from typing import Optional

from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.crypto import get_vault
from app.core.db import get_engine
from app.core.events import event_bus
from app.models.entities import Deployment, RuntimeRecord, utcnow
from app.providers.base import ColabAPIError, ColabControlProvider
from app.services.alert_service import trigger_alert
from app.services.auth_service import get_valid_access_token
from app.services.compute_units import sample_compute_units, settle_runtime_usage_with_delta

logger = logging.getLogger(__name__)


def parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def compute_ttl_seconds(dt: Optional[datetime]) -> Optional[int]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int((dt - utcnow()).total_seconds())


async def mark_runtime_deployments_lost(
    session: Session,
    runtime: RuntimeRecord,
    reason: str = "Associated Colab runtime became unreachable or was reclaimed.",
) -> list[Deployment]:
    deps = list(
        session.exec(
            select(Deployment).where(
                Deployment.runtime_id == runtime.id,
                Deployment.status.in_(["PENDING", "SYNCING", "BUILDING", "RUNNING"]),  # type: ignore[attr-defined]
            )
        ).all()
    )
    if not deps:
        return []
    now = utcnow()
    for dep in deps:
        dep.status = "LOST"
        dep.health_status = "unknown"
        dep.error_message = reason
        dep.finished_at = dep.finished_at or now
        dep.updated_at = now
        session.add(dep)
    session.commit()
    for dep in deps:
        await event_bus.publish_global(
            "deployment_updated",
            {
                "deployment_id": dep.id,
                "project_id": dep.project_id,
                "runtime_id": dep.runtime_id,
                "status": dep.status,
                "health_status": dep.health_status,
                "public_url": dep.public_url,
            },
        )
    return deps


async def refresh_single_runtime_token(
    session: Session,
    runtime: RuntimeRecord,
    control_provider: ColabControlProvider,
    mode: str,
) -> RuntimeRecord:
    """Calls GET /v1beta/runtimes/{id} to obtain a fresh ~1h X-Colab-Runtime-Proxy-Token."""
    vault = get_vault()
    access_token = await get_valid_access_token(session, mode)
    try:
        remote = await control_provider.get_runtime(access_token, runtime.resource_name)
    except ColabAPIError as exc:
        if exc.status_code == 404:
            runtime.status = "UNREACHABLE"
            runtime.last_error = "Runtime no longer exists on Google Colab (404 NOT_FOUND)"
            runtime.updated_at = utcnow()
            session.add(runtime)
            session.commit()
            settled_cu = 0.0
            try:
                _, settled_cu = settle_runtime_usage_with_delta(session, runtime, final_status="UNREACHABLE")
            except Exception as exc:
                logger.warning("Failed to settle usage for unreachable runtime %s: %s", runtime.id, exc)
                session.rollback()
            await mark_runtime_deployments_lost(session, runtime)
            await trigger_alert(
                session,
                rule_type="RUNTIME_LOST",
                severity="critical",
                title=f"运行时失联或已被回收: {runtime.display_name or runtime.resource_name}",
                detail=runtime.last_error,
                runtime_id=runtime.id,
            )
            await event_bus.publish_global(
                "runtime_lost",
                {"runtime_id": runtime.id, "resource_name": runtime.resource_name},
            )
            try:
                with Session(get_engine()) as sample_session:
                    await sample_compute_units(
                        sample_session,
                        mode=mode,
                        publish_event=True,
                        already_settled_cu=settled_cu,
                    )
            except Exception as exc:
                logger.warning("Post-404 compute units sample failed (runtime=%s): %s", runtime.id, exc)
            return runtime
        raise

    conn_info = remote.get("connectionInfo") or {}
    proxy_url = conn_info.get("url", "")
    proxy_token = conn_info.get("token", "")
    expire_at = parse_iso_dt(conn_info.get("expireTime"))

    if proxy_url:
        runtime.enc_proxy_url = vault.encrypt_str(proxy_url)
    if proxy_token:
        runtime.enc_proxy_token = vault.encrypt_str(proxy_token)
    if expire_at:
        runtime.token_expire_at = expire_at
    if remote.get("version"):
        runtime.runtime_version = remote["version"]
    runtime.status = "READY"
    runtime.last_error = ""
    runtime.last_seen_at = utcnow()
    runtime.updated_at = utcnow()
    session.add(runtime)
    session.commit()
    session.refresh(runtime)

    await event_bus.publish_global(
        "runtime_token_refreshed",
        {
            "runtime_id": runtime.id,
            "token_expire_at": runtime.token_expire_at.isoformat() if runtime.token_expire_at else None,
        },
    )
    return runtime


async def run_token_refresh_pass(
    control_provider: ColabControlProvider,
    mode: str,
    lead_seconds: Optional[int] = None,
) -> int:
    """Scans all READY runtimes and refreshes tokens expiring within lead_seconds."""
    settings = get_settings()
    lead = lead_seconds if lead_seconds is not None else settings.token_refresh_lead_seconds
    refreshed_count = 0

    with Session(get_engine()) as session:
        runtimes = session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.status == "READY",
                RuntimeRecord.provider_mode == mode,
            )
        ).all()
        for rt in runtimes:
            ttl = compute_ttl_seconds(rt.token_expire_at)
            if ttl is None or ttl <= lead:
                try:
                    await refresh_single_runtime_token(session, rt, control_provider, mode)
                    refreshed_count += 1
                except Exception:
                    continue
    return refreshed_count
