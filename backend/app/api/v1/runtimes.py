from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.core.db import get_session
from app.core.security import require_operator, require_viewer
from app.models.entities import MetricSample, RuntimeRecord, User, utcnow
from app.models.schemas import KernelOut, LatestMetricOut, RuntimeCreateIn, RuntimeOut, RuntimeSpecOut
from app.providers.base import ColabAPIError
from app.providers.mock_colab import lookup_spec_cu_rate, lookup_spec_meta
from app.providers.registry import registry
from app.services.auth_service import get_valid_access_token
from app.services.compute_units import get_or_create_compute_unit_config, parse_custom_rates
from app.services.monitor import run_with_runtime_proxy_retry, sample_runtime
from app.services.runtime_service import (
    create_runtime_and_wait,
    delete_runtime_record,
    runtime_to_out,
    runtimes_to_out,
    sync_runtimes_from_provider,
)
from app.services.token_refresher import refresh_single_runtime_token

router = APIRouter(prefix="/api/v1", tags=["runtimes"])


class QuickExecIn(BaseModel):
    code: str
    timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)


@router.get("/specs", response_model=list[RuntimeSpecOut])
async def list_specs(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[RuntimeSpecOut]:
    mode = registry.mode
    control = registry.get_control(mode)
    access_token = await get_valid_access_token(session, mode)
    raw_specs = await control.list_runtime_specs(access_token)
    cfg = get_or_create_compute_unit_config(session, mode)
    custom_rates = parse_custom_rates(cfg.custom_rates_json)
    out: list[RuntimeSpecOut] = []
    for item in raw_specs:
        key = item.get("key") or {}
        variant = key.get("variant", "VARIANT_CPU")
        accel = key.get("accelerator", "")
        shape = key.get("shape", "SHAPE_STANDARD")
        meta = lookup_spec_meta(variant, accel, shape)
        cu_rate = lookup_spec_cu_rate(variant, accel, shape, custom_rates)
        out.append(
            RuntimeSpecOut(
                variant=variant,
                accelerator=accel,
                shape=shape,
                eligible=bool(item.get("eligible", False)),
                vram_gb=meta.get("vram_gb"),
                ram_gb=meta.get("ram_gb"),
                estimated_cu_per_hour=round(cu_rate, 2),
                label=meta.get("label", f"{variant} {accel}"),
            )
        )
    return out


@router.get("/runtimes", response_model=list[RuntimeOut])
def list_runtimes(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[RuntimeOut]:
    rows = list(
        session.exec(
            select(RuntimeRecord)
            .where(
                RuntimeRecord.provider_mode == registry.mode,
                RuntimeRecord.status != "DELETED",
            )
            .order_by(RuntimeRecord.created_at.desc())
        ).all()
    )
    return runtimes_to_out(session, rows)


@router.post("/runtimes/sync", response_model=list[RuntimeOut])
async def sync_runtimes(
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> list[RuntimeOut]:
    rows = await sync_runtimes_from_provider(session)
    return runtimes_to_out(session, rows)


@router.post("/runtimes", response_model=RuntimeOut)
async def create_runtime(
    body: RuntimeCreateIn,
    wait: bool = Query(default=True),
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> RuntimeOut:
    rt = await create_runtime_and_wait(session, body, wait_ready=wait)
    return runtime_to_out(session, rt)


@router.get("/runtimes/{runtime_id}", response_model=RuntimeOut)
def get_runtime(
    runtime_id: str,
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> RuntimeOut:
    rt = session.get(RuntimeRecord, runtime_id)
    if not rt or rt.status == "DELETED":
        raise ColabAPIError("Runtime not found", status_code=404)
    return runtime_to_out(session, rt)


@router.delete("/runtimes/{runtime_id}")
async def delete_runtime(
    runtime_id: str,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    await delete_runtime_record(session, runtime_id)
    return {"status": "deleted", "runtime_id": runtime_id}


@router.post("/runtimes/{runtime_id}/refresh-token", response_model=RuntimeOut)
async def refresh_runtime_token(
    runtime_id: str,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> RuntimeOut:
    rt = session.get(RuntimeRecord, runtime_id)
    if not rt or rt.status == "DELETED":
        raise ColabAPIError("Runtime not found", status_code=404)
    control = registry.get_control(rt.provider_mode)
    rt = await refresh_single_runtime_token(session, rt, control, rt.provider_mode)
    return runtime_to_out(session, rt)


@router.post("/runtimes/{runtime_id}/sample", response_model=Optional[LatestMetricOut])
async def trigger_runtime_sample(
    runtime_id: str,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> Optional[LatestMetricOut]:
    rt = session.get(RuntimeRecord, runtime_id)
    if not rt or rt.status != "READY":
        raise ColabAPIError("Runtime not READY", status_code=400)
    sample = await sample_runtime(session, rt)
    if not sample:
        return None
    return LatestMetricOut(
        ts=sample.ts,
        gpu_name=sample.gpu_name,
        gpu_util_pct=sample.gpu_util_pct,
        gpu_mem_used_mb=sample.gpu_mem_used_mb,
        gpu_mem_total_mb=sample.gpu_mem_total_mb,
        gpu_temp_c=sample.gpu_temp_c,
        cpu_pct=sample.cpu_pct,
        ram_used_mb=sample.ram_used_mb,
        ram_total_mb=sample.ram_total_mb,
        disk_used_gb=sample.disk_used_gb,
        disk_total_gb=sample.disk_total_gb,
        active_kernels=sample.active_kernels,
    )


@router.get("/runtimes/{runtime_id}/metrics", response_model=list[LatestMetricOut])
def get_runtime_metrics(
    runtime_id: str,
    minutes: int = Query(default=60, ge=1, le=10080),
    limit: int = Query(default=180, ge=1, le=1000),
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[LatestMetricOut]:
    since = utcnow() - timedelta(minutes=minutes)
    rows = session.exec(
        select(MetricSample)
        .where(MetricSample.runtime_id == runtime_id, MetricSample.ts >= since)
        .order_by(MetricSample.ts.desc())
        .limit(limit)
    ).all()
    rows.reverse()
    return [
        LatestMetricOut(
            ts=m.ts,
            gpu_name=m.gpu_name,
            gpu_util_pct=m.gpu_util_pct,
            gpu_mem_used_mb=m.gpu_mem_used_mb,
            gpu_mem_total_mb=m.gpu_mem_total_mb,
            gpu_temp_c=m.gpu_temp_c,
            cpu_pct=m.cpu_pct,
            ram_used_mb=m.ram_used_mb,
            ram_total_mb=m.ram_total_mb,
            disk_used_gb=m.disk_used_gb,
            disk_total_gb=m.disk_total_gb,
            active_kernels=m.active_kernels,
        )
        for m in rows
    ]


@router.get("/runtimes/{runtime_id}/kernels", response_model=list[KernelOut])
async def list_runtime_kernels(
    runtime_id: str,
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[KernelOut]:
    rt = session.get(RuntimeRecord, runtime_id)
    if not rt or rt.status != "READY":
        raise ColabAPIError("Runtime is not READY", status_code=400)
    jupyter = registry.get_jupyter(rt.provider_mode)
    kernels = await run_with_runtime_proxy_retry(session, rt, lambda c: jupyter.list_kernels(c))
    return [
        KernelOut(
            id=str(k.get("id", "")),
            name=str(k.get("name", "python3")),
            execution_state=str(k.get("execution_state", "idle")),
            last_activity=k.get("last_activity"),
            connections=int(k.get("connections", 0)),
        )
        for k in kernels
    ]


@router.delete("/runtimes/{runtime_id}/kernels/{kernel_id}")
async def kill_runtime_kernel(
    runtime_id: str,
    kernel_id: str,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    rt = session.get(RuntimeRecord, runtime_id)
    if not rt or rt.status != "READY":
        raise ColabAPIError("Runtime is not READY", status_code=400)
    jupyter = registry.get_jupyter(rt.provider_mode)
    await run_with_runtime_proxy_retry(session, rt, lambda c: jupyter.delete_kernel(c, kernel_id))
    return {"status": "killed", "kernel_id": kernel_id}


@router.post("/runtimes/{runtime_id}/execute")
async def execute_on_runtime(
    runtime_id: str,
    body: QuickExecIn,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    rt = session.get(RuntimeRecord, runtime_id)
    if not rt or rt.status != "READY":
        raise ColabAPIError("Runtime is not READY", status_code=400)
    jupyter = registry.get_jupyter(rt.provider_mode)
    res = await run_with_runtime_proxy_retry(
        session,
        rt,
        lambda c: jupyter.execute_python(c, body.code, timeout_seconds=body.timeout_seconds),
    )
    return {
        "stdout": res.stdout,
        "stderr": res.stderr,
        "result": res.result,
        "error_name": res.error_name,
        "error_value": res.error_value,
        "exit_code": res.exit_code,
    }
