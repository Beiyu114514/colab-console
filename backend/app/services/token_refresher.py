import asyncio
from datetime import datetime, timezone
import logging
from typing import Optional
import weakref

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

_RUNTIME_REFRESH_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _get_runtime_refresh_lock(runtime_id: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _RUNTIME_REFRESH_LOCKS.get(loop)
    if per_loop is None:
        per_loop = {}
        _RUNTIME_REFRESH_LOCKS[loop] = per_loop
    lock = per_loop.get(runtime_id)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[runtime_id] = lock
    return lock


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
    *,
    failed_proxy_token: Optional[str] = None,
) -> RuntimeRecord:
    """Calls GET /v1beta/runtimes/{id} to obtain a fresh ~1h X-Colab-Runtime-Proxy-Token."""
    vault = get_vault()
    runtime_id = runtime.id

    async with _get_runtime_refresh_lock(runtime_id):
        db_rt = session.get(RuntimeRecord, runtime_id)
        if db_rt is not None:
            session.refresh(db_rt)
            runtime = db_rt
        if runtime.status == "DELETED":
            return runtime

        prev_proxy_url = ""
        prev_proxy_token = ""
        try:
            prev_proxy_url = vault.decrypt_str(runtime.enc_proxy_url) if runtime.enc_proxy_url else ""
            prev_proxy_token = vault.decrypt_str(runtime.enc_proxy_token) if runtime.enc_proxy_token else ""
        except Exception:
            prev_proxy_url = ""
            prev_proxy_token = ""
        prev_expire_at = runtime.token_expire_at

        # If another coroutine already rotated the token away from the failing one, reuse it directly
        if (
            failed_proxy_token
            and prev_proxy_token
            and prev_proxy_token != failed_proxy_token
            and runtime.status == "READY"
        ):
            return runtime

        access_token = await get_valid_access_token(session, mode)
        try:
            remote = await control_provider.get_runtime(access_token, runtime.resource_name)
        except ColabAPIError as exc:
            if exc.status_code == 401 and mode == "live":
                # Force-refresh OAuth access token once in case Google invalidated it ahead of expires_at
                access_token = await get_valid_access_token(session, mode, force_refresh=True)
                try:
                    remote = await control_provider.get_runtime(access_token, runtime.resource_name)
                except ColabAPIError as retry_exc:
                    exc = retry_exc
                    remote = None
            else:
                remote = None

            if remote is None:
                if exc.status_code == 404:
                    runtime.status = "UNREACHABLE"
                    runtime.monitor_session_id = ""
                    runtime.last_error = "Runtime no longer exists on Google Colab (404 NOT_FOUND)"
                    runtime.updated_at = utcnow()
                    session.add(runtime)
                    session.commit()
                    settled_cu = 0.0
                    try:
                        _, settled_cu = settle_runtime_usage_with_delta(session, runtime, final_status="UNREACHABLE")
                    except Exception as settle_exc:
                        logger.warning("Failed to settle usage for unreachable runtime %s: %s", runtime.id, settle_exc)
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
                    except Exception as sample_exc:
                        logger.warning("Post-404 compute units sample failed (runtime=%s): %s", runtime.id, sample_exc)
                    return runtime
                raise exc

        conn_info = remote.get("connectionInfo") or {}
        proxy_url = str(conn_info.get("url") or "").strip()
        proxy_token = str(conn_info.get("token") or "").strip()
        expire_at = parse_iso_dt(conn_info.get("expireTime"))

        proxy_url_changed = bool(
            prev_proxy_url
            and proxy_url
            and prev_proxy_url.rstrip("/") != proxy_url.rstrip("/")
        )
        if proxy_url_changed:
            logger.warning(
                "Runtime %s (%s) proxy URL changed during token refresh (%s -> %s); "
                "clearing cached monitor_session_id so next probe verifies VM state.",
                runtime.id,
                runtime.resource_name,
                prev_proxy_url,
                proxy_url,
            )
            runtime.monitor_session_id = ""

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

        credentials_changed = (
            proxy_url_changed
            or (bool(proxy_token) and proxy_token != prev_proxy_token)
            or (expire_at is not None and expire_at != prev_expire_at)
            or prev_expire_at is None
        )
        if credentials_changed:
            await event_bus.publish_global(
                "runtime_token_refreshed",
                {
                    "runtime_id": runtime.id,
                    "token_expire_at": runtime.token_expire_at.isoformat() if runtime.token_expire_at else None,
                    "proxy_url_changed": proxy_url_changed,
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
        rows = session.exec(
            select(RuntimeRecord.id, RuntimeRecord.resource_name, RuntimeRecord.token_expire_at).where(
                RuntimeRecord.status == "READY",
                RuntimeRecord.provider_mode == mode,
            )
        ).all()

    due_runtimes = [
        (rt_id, res_name)
        for rt_id, res_name, exp in rows
        if (ttl := compute_ttl_seconds(exp)) is None or ttl <= lead
    ]
    for rt_id, res_name in due_runtimes:
        try:
            with Session(get_engine()) as rt_session:
                rt = rt_session.get(RuntimeRecord, rt_id)
                if rt is None or rt.status != "READY" or rt.provider_mode != mode:
                    continue
                await refresh_single_runtime_token(rt_session, rt, control_provider, mode)
                refreshed_count += 1
        except Exception as exc:
            logger.warning(
                "Scheduled token refresh failed for runtime %s (%s): %s",
                rt_id,
                res_name,
                exc,
            )
            continue
    return refreshed_count
