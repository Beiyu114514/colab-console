import asyncio
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func
from sqlmodel import Session, select
from sse_starlette.sse import EventSourceResponse

from app.core.crypto import get_vault, mask_secret_dict
from app.core.db import get_engine, get_session
from app.core.events import event_bus
from app.core.security import require_operator, require_stream_viewer, require_viewer
from app.models.entities import Deployment, Project, RuntimeRecord, User, utcnow
from app.models.schemas import (
    DeploymentOut,
    DeployRequestIn,
    ProjectCreateIn,
    ProjectOut,
    ProjectUpdateIn,
)
from app.providers.base import ColabAPIError
from app.services.deployer import (
    deploy_project,
    deployment_to_out,
    ensure_log_tailer,
    read_deployment_log_chunk,
    read_deployment_log_chunk_from_connection,
    stop_deployment,
    sync_deployment_checkpoint,
    validate_checkpoint_dir,
    validate_checkpoint_target_uri,
    validate_git_branch,
    validate_git_repo_url,
    validate_health_path,
    validate_health_port,
)
from app.services.monitor import build_runtime_connection, sanitize_public_url
from app.services.runtime_service import slugify

router = APIRouter(prefix="/api/v1", tags=["projects"])


def _build_deployment_out(
    dep: Deployment,
    project: Optional[Project],
    rt: Optional[RuntimeRecord],
) -> DeploymentOut:
    return DeploymentOut(
        id=dep.id,
        project_id=dep.project_id,
        project_name=project.name if project else dep.project_id,
        project_kind=project.kind if project else "JOB",
        runtime_id=dep.runtime_id,
        runtime_label=(rt.display_name or rt.resource_name) if rt else dep.runtime_id,
        status=dep.status,
        trigger_reason=dep.trigger_reason,
        pid=dep.pid,
        workdir=dep.workdir,
        log_path=dep.log_path,
        public_url=sanitize_public_url(dep.public_url, rt.provider_mode if rt else "live"),
        health_status=dep.health_status,
        exit_code=dep.exit_code,
        error_message=dep.error_message,
        checkpoint_synced_at=dep.checkpoint_synced_at,
        started_at=dep.started_at,
        finished_at=dep.finished_at,
        updated_at=dep.updated_at,
    )


def _build_project_out(project: Project, latest_dep_out: Optional[DeploymentOut]) -> ProjectOut:
    vault = get_vault()
    env_dict = vault.decrypt_json(project.enc_env_json) if project.enc_env_json else {}
    return ProjectOut(
        id=project.id,
        name=project.name,
        slug=project.slug,
        description=project.description,
        kind=project.kind,
        source_type=project.source_type,
        repo_url=project.repo_url,
        branch=project.branch,
        inline_script=project.inline_script,
        install_cmd=project.install_cmd,
        start_cmd=project.start_cmd,
        preferred_variant=project.preferred_variant,
        preferred_accelerator=project.preferred_accelerator,
        preferred_shape=project.preferred_shape,
        exclusive_runtime=project.exclusive_runtime,
        min_free_vram_mb=project.min_free_vram_mb,
        health_port=project.health_port,
        health_path=project.health_path,
        enable_tunnel=project.enable_tunnel,
        checkpoint_dir=project.checkpoint_dir,
        checkpoint_target_uri=project.checkpoint_target_uri,
        env_keys=sorted(env_dict.keys()),
        env_masked=mask_secret_dict(env_dict),
        created_at=project.created_at,
        updated_at=project.updated_at,
        latest_deployment=latest_dep_out,
    )


def project_to_out(session: Session, project: Project) -> ProjectOut:
    latest_dep = session.exec(
        select(Deployment)
        .where(Deployment.project_id == project.id)
        .order_by(Deployment.started_at.desc())
    ).first()
    return _build_project_out(
        project,
        deployment_to_out(session, latest_dep) if latest_dep else None,
    )


@router.get("/projects", response_model=list[ProjectOut])
def list_projects(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[ProjectOut]:
    rows = list(session.exec(select(Project).order_by(Project.updated_at.desc())).all())
    if not rows:
        return []
    proj_ids = [p.id for p in rows]
    proj_by_id = {p.id: p for p in rows}

    # Batch-fetch latest deployment per project (by started_at) and associated runtimes
    latest_subq = (
        select(
            Deployment.project_id,
            func.max(Deployment.started_at).label("max_started"),
        )
        .where(Deployment.project_id.in_(proj_ids))  # type: ignore[attr-defined]
        .group_by(Deployment.project_id)
        .subquery()
    )
    dep_rows = session.exec(
        select(Deployment).join(
            latest_subq,
            (Deployment.project_id == latest_subq.c.project_id)
            & (Deployment.started_at == latest_subq.c.max_started),
        )
    ).all()
    latest_dep_by_proj: dict[str, Deployment] = {}
    for d in dep_rows:
        latest_dep_by_proj[d.project_id] = d

    rt_ids = list({d.runtime_id for d in latest_dep_by_proj.values()})
    rt_by_id: dict[str, RuntimeRecord] = {}
    if rt_ids:
        rt_rows = session.exec(
            select(RuntimeRecord).where(RuntimeRecord.id.in_(rt_ids))  # type: ignore[attr-defined]
        ).all()
        rt_by_id = {r.id: r for r in rt_rows}

    out: list[ProjectOut] = []
    for p in rows:
        dep = latest_dep_by_proj.get(p.id)
        dep_out = _build_deployment_out(dep, proj_by_id.get(dep.project_id), rt_by_id.get(dep.runtime_id)) if dep else None
        out.append(_build_project_out(p, dep_out))
    return out


@router.post("/projects", response_model=ProjectOut)
def create_project(
    body: ProjectCreateIn,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> ProjectOut:
    base_slug = slugify(body.slug or body.name)
    slug = base_slug
    idx = 1
    while session.exec(select(Project).where(Project.slug == slug)).first():
        idx += 1
        slug = f"{base_slug}-{idx}"

    repo_url = body.repo_url.strip()
    branch = body.branch.strip() or "main"
    if body.source_type == "GIT" and repo_url:
        repo_url = validate_git_repo_url(repo_url)
        branch = validate_git_branch(branch)
    checkpoint_dir = validate_checkpoint_dir(body.checkpoint_dir)
    checkpoint_target_uri = validate_checkpoint_target_uri(body.checkpoint_target_uri)
    health_port = validate_health_port(body.health_port)
    health_path = validate_health_path(body.health_path)

    vault = get_vault()
    project = Project(
        name=body.name.strip(),
        slug=slug,
        description=body.description.strip(),
        kind=body.kind,
        source_type=body.source_type,
        repo_url=repo_url,
        branch=branch,
        inline_script=body.inline_script,
        install_cmd=body.install_cmd.strip(),
        start_cmd=body.start_cmd.strip(),
        preferred_variant=body.preferred_variant,
        preferred_accelerator=body.preferred_accelerator if body.preferred_variant != "VARIANT_CPU" else "",
        preferred_shape=body.preferred_shape,
        exclusive_runtime=body.exclusive_runtime,
        min_free_vram_mb=body.min_free_vram_mb,
        health_port=health_port,
        health_path=health_path,
        enable_tunnel=body.enable_tunnel,
        checkpoint_dir=checkpoint_dir,
        checkpoint_target_uri=checkpoint_target_uri,
        enc_env_json=vault.encrypt_json(body.env_vars) if body.env_vars else "",
    )
    session.add(project)
    session.commit()
    session.refresh(project)
    return project_to_out(session, project)


@router.get("/projects/{project_id}", response_model=ProjectOut)
def get_project(
    project_id: str,
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> ProjectOut:
    project = session.get(Project, project_id)
    if not project:
        raise ColabAPIError("Project not found", status_code=404)
    return project_to_out(session, project)


@router.patch("/projects/{project_id}", response_model=ProjectOut)
def update_project(
    project_id: str,
    body: ProjectUpdateIn,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> ProjectOut:
    project = session.get(Project, project_id)
    if not project:
        raise ColabAPIError("Project not found", status_code=404)

    data = body.model_dump(exclude_unset=True)
    env_vars = data.pop("env_vars", None)
    for k, v in data.items():
        if v is None and k != "health_port":
            raise HTTPException(status_code=422, detail=f"Field '{k}' must not be null.")
        setattr(project, k, v)
    if project.preferred_variant == "VARIANT_CPU":
        project.preferred_accelerator = ""
    if project.source_type == "GIT" and (project.repo_url or "").strip():
        project.repo_url = validate_git_repo_url(project.repo_url)
        project.branch = validate_git_branch(project.branch or "main")
    project.checkpoint_dir = validate_checkpoint_dir(project.checkpoint_dir)
    project.checkpoint_target_uri = validate_checkpoint_target_uri(project.checkpoint_target_uri)
    project.health_port = validate_health_port(project.health_port)
    project.health_path = validate_health_path(project.health_path)
    if env_vars is not None:
        vault = get_vault()
        existing = vault.decrypt_json(project.enc_env_json) if project.enc_env_json else {}
        for k, v in env_vars.items():
            # Preserve unchanged masked values
            if v.startswith("••") or "••••" in v:
                continue
            if v == "":
                existing.pop(k, None)
            else:
                existing[k] = v
        project.enc_env_json = vault.encrypt_json(existing) if existing else ""

    project.updated_at = utcnow()
    session.add(project)
    session.commit()
    session.refresh(project)
    return project_to_out(session, project)


@router.delete("/projects/{project_id}")
async def delete_project(
    project_id: str,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    project = session.get(Project, project_id)
    if not project:
        raise ColabAPIError("Project not found", status_code=404)
    deps = session.exec(select(Deployment).where(Deployment.project_id == project_id)).all()
    for d in deps:
        if d.status in ("PENDING", "SYNCING", "BUILDING", "RUNNING"):
            await stop_deployment(session, d)
        session.delete(d)
    session.delete(project)
    session.commit()
    return {"status": "deleted", "project_id": project_id}


@router.post("/projects/{project_id}/deploy", response_model=DeploymentOut)
async def trigger_deploy(
    project_id: str,
    body: DeployRequestIn = DeployRequestIn(),
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> DeploymentOut:
    project = session.get(Project, project_id)
    if not project:
        raise ColabAPIError("Project not found", status_code=404)
    dep = await deploy_project(session, project, body)
    return deployment_to_out(session, dep)


@router.get("/deployments", response_model=list[DeploymentOut])
def list_deployments(
    project_id: Optional[str] = Query(default=None),
    runtime_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[DeploymentOut]:
    stmt = select(Deployment)
    if project_id:
        stmt = stmt.where(Deployment.project_id == project_id)
    if runtime_id:
        stmt = stmt.where(Deployment.runtime_id == runtime_id)
    rows = list(session.exec(stmt.order_by(Deployment.started_at.desc()).limit(limit)).all())
    if not rows:
        return []
    proj_ids = list({d.project_id for d in rows})
    rt_ids = list({d.runtime_id for d in rows})
    proj_by_id = {
        p.id: p
        for p in session.exec(select(Project).where(Project.id.in_(proj_ids))).all()  # type: ignore[attr-defined]
    }
    rt_by_id = {
        r.id: r
        for r in session.exec(select(RuntimeRecord).where(RuntimeRecord.id.in_(rt_ids))).all()  # type: ignore[attr-defined]
    }
    return [_build_deployment_out(d, proj_by_id.get(d.project_id), rt_by_id.get(d.runtime_id)) for d in rows]


@router.get("/deployments/{deployment_id}", response_model=DeploymentOut)
def get_deployment(
    deployment_id: str,
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> DeploymentOut:
    dep = session.get(Deployment, deployment_id)
    if not dep:
        raise ColabAPIError("Deployment not found", status_code=404)
    return deployment_to_out(session, dep)


@router.post("/deployments/{deployment_id}/stop", response_model=DeploymentOut)
async def stop_deployment_api(
    deployment_id: str,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> DeploymentOut:
    dep = session.get(Deployment, deployment_id)
    if not dep:
        raise ColabAPIError("Deployment not found", status_code=404)
    dep = await stop_deployment(session, dep)
    return deployment_to_out(session, dep)


@router.post("/deployments/{deployment_id}/redeploy", response_model=DeploymentOut)
async def redeploy_with_recovery(
    deployment_id: str,
    force_new_runtime: bool = Query(default=True),
    restore_checkpoint: bool = Query(default=True),
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> DeploymentOut:
    old = session.get(Deployment, deployment_id)
    if not old:
        raise ColabAPIError("Deployment not found", status_code=404)
    project = session.get(Project, old.project_id)
    if not project:
        raise ColabAPIError("Project not found", status_code=404)
    if old.status in ("SYNCING", "BUILDING", "RUNNING"):
        await stop_deployment(session, old)
    new_dep = await deploy_project(
        session,
        project,
        DeployRequestIn(
            force_new_runtime=force_new_runtime,
            restore_checkpoint=restore_checkpoint,
            trigger_reason="recovery_redeploy",
        ),
    )
    return deployment_to_out(session, new_dep)


@router.post("/deployments/{deployment_id}/checkpoint")
async def trigger_checkpoint_sync(
    deployment_id: str,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    dep = session.get(Deployment, deployment_id)
    if not dep:
        raise ColabAPIError("Deployment not found", status_code=404)
    return await sync_deployment_checkpoint(session, dep)


@router.get("/deployments/{deployment_id}/logs")
async def get_deployment_logs(
    deployment_id: str,
    offset: int = Query(default=0, ge=0),
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    dep = session.get(Deployment, deployment_id)
    if not dep:
        raise ColabAPIError("Deployment not found", status_code=404)
    content, next_offset = await read_deployment_log_chunk(session, dep, offset=offset)
    return {"deployment_id": dep.id, "content": content, "next_offset": next_offset, "status": dep.status}


@router.get("/deployments/{deployment_id}/logs/stream")
async def stream_deployment_logs(
    deployment_id: str,
    request: Request,
    _user: User = Depends(require_stream_viewer),
):
    with Session(get_engine()) as session:
        dep = session.get(Deployment, deployment_id)
        if not dep:
            raise ColabAPIError("Deployment not found", status_code=404)

    async def _gen():
        # Subscribe BEFORE reading the initial log snapshot so no lines emitted in between are lost
        queue = event_bus.subscribe_logs(deployment_id)
        try:
            dep_status: Optional[str] = None
            log_path = ""
            conn_info = None
            with Session(get_engine()) as session:
                dep_now = session.get(Deployment, deployment_id)
                if dep_now:
                    dep_status = dep_now.status
                    log_path = dep_now.log_path
                    rt = session.get(RuntimeRecord, dep_now.runtime_id)
                    if rt and rt.status != "DELETED":
                        conn_info = (rt.provider_mode, build_runtime_connection(rt))

            if conn_info is not None:
                initial_text, next_offset = await read_deployment_log_chunk_from_connection(
                    conn_info[0], conn_info[1], log_path, offset=0
                )
            else:
                initial_text, next_offset = "", 0

            if dep_status is not None and dep_status not in ("SUCCEEDED", "FAILED", "STOPPED", "LOST"):
                ensure_log_tailer(deployment_id, start_offset=next_offset)
            yield {"event": "log", "data": json.dumps({"text": initial_text, "reset": True})}
            while True:
                if await request.is_disconnected():
                    break
                try:
                    line = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield {"event": "log", "data": json.dumps({"text": line})}
                except TimeoutError:
                    yield {"event": "ping", "data": "{}"}
        finally:
            event_bus.unsubscribe_logs(deployment_id, queue)

    return EventSourceResponse(_gen())
