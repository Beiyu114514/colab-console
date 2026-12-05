from typing import Optional

from sqlmodel import Session, select

from app.models.entities import Deployment, MetricSample, Project, RuntimeRecord
from app.models.schemas import RuntimeCreateIn
from app.providers.base import ColabAPIError
from app.providers.mock_colab import lookup_spec_meta
from app.providers.registry import registry
from app.services.runtime_service import create_runtime_and_wait


async def select_or_provision_runtime(
    session: Session,
    project: Project,
    explicit_runtime_id: Optional[str] = None,
    force_new: bool = False,
) -> tuple[RuntimeRecord, str]:
    """
    Multi-project compute scheduler:
    1. Honor explicit runtime_id if requested and READY.
    2. If not exclusive / force_new, score existing READY runtimes matching spec & free VRAM.
    3. Otherwise provision a new Colab runtime matching project preferred spec.
    Returns (RuntimeRecord, scheduling_reason).
    """
    mode = registry.mode

    if explicit_runtime_id:
        rt = session.get(RuntimeRecord, explicit_runtime_id)
        if rt is None or rt.status != "READY":
            raise ColabAPIError(
                f"Specified runtime {explicit_runtime_id} is not available or not READY.",
                status_code=400,
                reason="RUNTIME_UNAVAILABLE",
            )
        if rt.provider_mode != mode:
            raise ColabAPIError(
                f"Specified runtime {explicit_runtime_id} belongs to '{rt.provider_mode}' mode, "
                f"which does not match active mode '{mode}'.",
                status_code=400,
                reason="RUNTIME_MODE_MISMATCH",
            )
        return rt, "explicit_runtime"

    if not force_new and not project.exclusive_runtime:
        candidates = session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.provider_mode == mode,
                RuntimeRecord.status == "READY",
                RuntimeRecord.variant == project.preferred_variant,
            )
        ).all()

        scored: list[tuple[tuple[int, float], RuntimeRecord]] = []
        for rt in candidates:
            if project.preferred_variant != "VARIANT_CPU" and project.preferred_accelerator:
                if rt.accelerator != project.preferred_accelerator:
                    continue
            if project.preferred_shape and rt.shape != project.preferred_shape:
                continue

            # Exclude runtimes currently hosting an exclusive project
            active_deps = session.exec(
                select(Deployment).where(
                    Deployment.runtime_id == rt.id,
                    Deployment.status.in_(["PENDING", "SYNCING", "BUILDING", "RUNNING"]),  # type: ignore[attr-defined]
                )
            ).all()
            is_occupied_exclusively = False
            for dep in active_deps:
                p = session.get(Project, dep.project_id)
                if p and p.exclusive_runtime:
                    is_occupied_exclusively = True
                    break
            if is_occupied_exclusively:
                continue

            # Check free VRAM from latest metric (or spec fallback)
            latest = session.exec(
                select(MetricSample)
                .where(MetricSample.runtime_id == rt.id)
                .order_by(MetricSample.ts.desc())
            ).first()

            if project.preferred_variant != "VARIANT_CPU":
                if latest and latest.gpu_mem_total_mb > 0:
                    free_vram = latest.gpu_mem_total_mb - latest.gpu_mem_used_mb
                else:
                    meta = lookup_spec_meta(rt.variant, rt.accelerator, rt.shape)
                    free_vram = float((meta.get("vram_gb") or 16) * 1024)
                if free_vram < project.min_free_vram_mb:
                    continue
            else:
                free_vram = 999999.0

            # Prefer fewest active deployments, then most free VRAM
            scored.append(((len(active_deps), -free_vram), rt))

        if scored:
            scored.sort(key=lambda item: item[0])
            best_rt = scored[0][1]
            return best_rt, "reused_matching_runtime"

    # Provision a fresh runtime
    new_rt = await create_runtime_and_wait(
        session,
        RuntimeCreateIn(
            display_name=f"{project.slug[:16]}-{(project.preferred_accelerator or 'cpu').lower()}",
            variant=project.preferred_variant,
            accelerator=project.preferred_accelerator,
            shape=project.preferred_shape,
        ),
        wait_ready=True,
    )
    if new_rt.status != "READY":
        raise ColabAPIError(
            f"Failed to provision new Colab runtime: {new_rt.last_error}",
            status_code=503,
            reason="PROVISION_FAILED",
        )
    return new_rt, "provisioned_new_runtime"
