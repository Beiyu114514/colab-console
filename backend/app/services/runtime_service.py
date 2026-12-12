import asyncio
from datetime import datetime, timezone
import logging
import re
from typing import Optional
import uuid

from sqlalchemy import func
from sqlmodel import Session, select

from app.core.crypto import get_vault
from app.core.db import get_engine
from app.core.events import event_bus, spawn_background_task
from app.models.entities import AlertRule, Deployment, MetricSample, Project, RuntimeRecord, utcnow
from app.models.schemas import LatestMetricOut, RuntimeCreateIn, RuntimeOut
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.alert_service import trigger_alert
from app.services.auth_service import ensure_mock_account, get_valid_access_token
from app.services.compute_units import (
    ensure_runtime_usage_ledger,
    get_runtime_usage_map,
    sample_compute_units,
    seed_mock_compute_units_if_empty,
    settle_runtime_usage_with_delta,
)
from app.services.monitor import clear_runtime_monitor_cache, sample_runtime
from app.services.token_refresher import compute_ttl_seconds, mark_runtime_deployments_lost, parse_iso_dt

logger = logging.getLogger(__name__)


_RUNTIME_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$")


def validate_runtime_id(runtime_id: Optional[str]) -> Optional[str]:
    if runtime_id is None:
        return None
    clean = runtime_id.strip()
    if not clean:
        return None
    if ".." in clean or not _RUNTIME_ID_RE.match(clean):
        raise ColabAPIError(
            "Invalid runtime_id: must be 1-63 chars starting with alphanumeric [a-zA-Z0-9._-] without '..'.",
            status_code=400,
            reason="INVALID_RUNTIME_ID",
        )
    return clean


def slugify(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", name.strip().lower()).strip("-")
    return s or f"proj-{uuid.uuid4().hex[:6]}"


def _metric_to_out(latest: Optional[MetricSample]) -> Optional[LatestMetricOut]:
    if not latest:
        return None
    return LatestMetricOut(
        ts=latest.ts,
        gpu_name=latest.gpu_name,
        gpu_util_pct=latest.gpu_util_pct,
        gpu_mem_used_mb=latest.gpu_mem_used_mb,
        gpu_mem_total_mb=latest.gpu_mem_total_mb,
        gpu_temp_c=latest.gpu_temp_c,
        cpu_pct=latest.cpu_pct,
        ram_used_mb=latest.ram_used_mb,
        ram_total_mb=latest.ram_total_mb,
        disk_used_gb=latest.disk_used_gb,
        disk_total_gb=latest.disk_total_gb,
        active_kernels=latest.active_kernels,
    )


def _build_runtime_out(
    rt: RuntimeRecord,
    latest: Optional[MetricSample],
    active_deployments: int,
    estimated_cu_per_hour: float = 0.0,
    consumed_cu: float = 0.0,
) -> RuntimeOut:
    return RuntimeOut(
        id=rt.id,
        resource_name=rt.resource_name,
        display_name=rt.display_name or rt.resource_name,
        provider_mode=rt.provider_mode,
        variant=rt.variant,
        accelerator=rt.accelerator,
        shape=rt.shape,
        runtime_version=rt.runtime_version,
        status=rt.status,
        token_expire_at=rt.token_expire_at,
        token_ttl_seconds=compute_ttl_seconds(rt.token_expire_at),
        last_error=rt.last_error,
        last_seen_at=rt.last_seen_at,
        created_at=rt.created_at,
        latest_metric=_metric_to_out(latest),
        active_deployments=active_deployments,
        estimated_cu_per_hour=estimated_cu_per_hour,
        consumed_cu=consumed_cu,
    )


def runtime_to_out(session: Session, rt: RuntimeRecord) -> RuntimeOut:
    latest = session.exec(
        select(MetricSample)
        .where(MetricSample.runtime_id == rt.id)
        .order_by(MetricSample.ts.desc(), MetricSample.id.desc())
    ).first()
    active_count = session.exec(
        select(func.count(Deployment.id)).where(
            Deployment.runtime_id == rt.id,
            Deployment.status.in_(["PENDING", "SYNCING", "BUILDING", "RUNNING"]),  # type: ignore[attr-defined]
        )
    ).one()
    cu_rate, consumed_cu = get_runtime_usage_map(session, [rt]).get(rt.id, (0.0, 0.0))
    return _build_runtime_out(
        rt,
        latest,
        int(active_count or 0),
        estimated_cu_per_hour=cu_rate,
        consumed_cu=consumed_cu,
    )


def runtimes_to_out(session: Session, runtimes: list[RuntimeRecord]) -> list[RuntimeOut]:
    """Batch-serializes runtimes using 2 aggregate queries instead of 2N N+1 queries."""
    if not runtimes:
        return []
    rt_ids = [rt.id for rt in runtimes]

    latest_subq = (
        select(
            MetricSample.runtime_id,
            func.max(MetricSample.id).label("max_id"),
        )
        .where(MetricSample.runtime_id.in_(rt_ids))  # type: ignore[attr-defined]
        .group_by(MetricSample.runtime_id)
        .subquery()
    )
    latest_rows = session.exec(
        select(MetricSample).join(latest_subq, MetricSample.id == latest_subq.c.max_id)
    ).all()
    latest_by_rt = {m.runtime_id: m for m in latest_rows}

    dep_counts_rows = session.exec(
        select(Deployment.runtime_id, func.count(Deployment.id))
        .where(
            Deployment.runtime_id.in_(rt_ids),  # type: ignore[attr-defined]
            Deployment.status.in_(["PENDING", "SYNCING", "BUILDING", "RUNNING"]),  # type: ignore[attr-defined]
        )
        .group_by(Deployment.runtime_id)
    ).all()
    dep_counts = {str(rid): int(cnt) for rid, cnt in dep_counts_rows}
    usage_map = get_runtime_usage_map(session, runtimes)

    return [
        _build_runtime_out(
            rt,
            latest_by_rt.get(rt.id),
            dep_counts.get(rt.id, 0),
            estimated_cu_per_hour=usage_map.get(rt.id, (0.0, 0.0))[0],
            consumed_cu=usage_map.get(rt.id, (0.0, 0.0))[1],
        )
        for rt in runtimes
    ]


async def sync_runtimes_from_provider(session: Session) -> list[RuntimeRecord]:
    mode = registry.mode
    control = registry.get_control(mode)
    vault = get_vault()

    # In mock mode, rehydrate any existing READY DB runtimes into mock provider memory
    if mode == "mock":
        existing = session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.provider_mode == "mock",
                RuntimeRecord.status != "DELETED",
            )
        ).all()
        for rt in existing:
            registry.mock_control.register_existing_runtime(
                rt.resource_name, rt.variant, rt.accelerator, rt.shape
            )

    try:
        access_token = await get_valid_access_token(session, mode)
        remote_list = await control.list_runtimes(access_token)
    except ColabAPIError:
        return list(
            session.exec(
                select(RuntimeRecord)
                .where(RuntimeRecord.provider_mode == mode, RuntimeRecord.status != "DELETED")
                .order_by(RuntimeRecord.created_at.desc())
            ).all()
        )

    seen_names: set[str] = set()
    for item in remote_list:
        rname = item.get("name", "")
        if not rname:
            continue
        seen_names.add(rname)
        spec = item.get("runtimeSpec") or {}
        conn = item.get("connectionInfo") or {}
        rt = session.exec(select(RuntimeRecord).where(RuntimeRecord.resource_name == rname)).first()
        if rt is None:
            rt = RuntimeRecord(
                resource_name=rname,
                display_name=f"{spec.get('accelerator') or 'CPU'}-{rname.split('/')[-1][:6]}",
                provider_mode=mode,
                variant=spec.get("variant", "VARIANT_CPU"),
                accelerator=spec.get("accelerator", ""),
                shape=spec.get("shape", "SHAPE_STANDARD"),
                runtime_version=item.get("version", ""),
                status="READY",
            )
        if conn.get("url"):
            new_url = str(conn["url"]).strip()
            old_url = ""
            if rt.enc_proxy_url:
                try:
                    old_url = vault.decrypt_str(rt.enc_proxy_url)
                except Exception:
                    old_url = ""
            if old_url and new_url and old_url.rstrip("/") != new_url.rstrip("/"):
                rt.monitor_session_id = ""
            rt.enc_proxy_url = vault.encrypt_str(new_url)
        if conn.get("token"):
            rt.enc_proxy_token = vault.encrypt_str(conn["token"])
        exp = parse_iso_dt(conn.get("expireTime"))
        if exp:
            rt.token_expire_at = exp
        rt.status = "READY"
        rt.last_seen_at = utcnow()
        rt.updated_at = utcnow()
        session.add(rt)

    # Mark locally tracked READY runtimes not present remotely as UNREACHABLE (only in live mode)
    lost_runtimes: list[RuntimeRecord] = []
    if mode == "live":
        local_ready = session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.provider_mode == "live",
                RuntimeRecord.status == "READY",
            )
        ).all()
        for rt in local_ready:
            if rt.resource_name not in seen_names:
                rt.status = "UNREACHABLE"
                rt.monitor_session_id = ""
                rt.last_error = "No longer returned by Colab list_runtimes"
                rt.updated_at = utcnow()
                session.add(rt)
                lost_runtimes.append(rt)
                clear_runtime_monitor_cache(rt.id)

    session.commit()
    total_settled_cu = 0.0
    for rt in lost_runtimes:
        try:
            _, settled_cu = settle_runtime_usage_with_delta(session, rt, final_status="UNREACHABLE")
            total_settled_cu += settled_cu
        except Exception as exc:
            logger.warning("Failed to settle usage for lost runtime %s: %s", rt.id, exc)
            session.rollback()
        await mark_runtime_deployments_lost(session, rt)
        await trigger_alert(
            session,
            rule_type="RUNTIME_LOST",
            severity="critical",
            title=f"运行时失联或已被回收: {rt.display_name or rt.resource_name}",
            detail=rt.last_error,
            runtime_id=rt.id,
        )
    if lost_runtimes:
        try:
            with Session(get_engine()) as sample_session:
                await sample_compute_units(
                    sample_session,
                    mode=mode,
                    publish_event=True,
                    already_settled_cu=total_settled_cu,
                )
        except Exception as exc:
            logger.warning("Post-sync compute units sample failed (mode=%s): %s", mode, exc)
    all_rows = list(
        session.exec(
            select(RuntimeRecord)
            .where(RuntimeRecord.provider_mode == mode, RuntimeRecord.status != "DELETED")
            .order_by(RuntimeRecord.created_at.desc())
        ).all()
    )
    for rt in all_rows:
        if rt.status == "READY":
            try:
                ensure_runtime_usage_ledger(session, rt)
            except Exception as exc:
                logger.warning("Failed to ensure usage ledger for runtime %s: %s", rt.id, exc)
                session.rollback()
    return all_rows


async def create_runtime_and_wait(
    session: Session,
    req: RuntimeCreateIn,
    wait_ready: bool = True,
    sample_ccu: bool = True,
) -> RuntimeRecord:
    mode = registry.mode
    control = registry.get_control(mode)
    clean_runtime_id = validate_runtime_id(req.runtime_id)
    if clean_runtime_id:
        candidate_resource = f"runtimes/{clean_runtime_id}"
        existing = session.exec(
            select(RuntimeRecord).where(RuntimeRecord.resource_name == candidate_resource)
        ).first()
        if existing is not None:
            raise ColabAPIError(
                f"Runtime '{candidate_resource}' already exists.",
                status_code=409,
                reason="RUNTIME_ALREADY_EXISTS",
            )
    access_token = await get_valid_access_token(session, mode)

    op = await control.create_runtime(
        access_token=access_token,
        variant=req.variant,
        accelerator=req.accelerator if req.variant != "VARIANT_CPU" else "",
        shape=req.shape,
        runtime_id=clean_runtime_id,
        request_id=str(uuid.uuid4()),
    )
    op_name = op.get("name", "")
    provisional_name = (
        (op.get("metadata") or {}).get("runtime")
        or (op.get("response") or {}).get("name")
        or f"runtimes/pending-{uuid.uuid4().hex[:8]}"
    )

    label = req.display_name.strip() or f"{req.accelerator or 'CPU'}-{provisional_name.split('/')[-1][:6]}"
    rt = RuntimeRecord(
        resource_name=provisional_name,
        display_name=label,
        provider_mode=mode,
        variant=req.variant,
        accelerator=req.accelerator if req.variant != "VARIANT_CPU" else "",
        shape=req.shape,
        status="PROVISIONING",
        operation_name=op_name,
    )
    session.add(rt)
    session.commit()
    session.refresh(rt)

    await event_bus.publish_global(
        "runtime_updated",
        {"runtime_id": rt.id, "status": rt.status, "display_name": rt.display_name},
    )

    if wait_ready:
        rt = await _finalize_runtime_operation(rt.id, op_name, mode, sample_ccu=sample_ccu)
    else:
        spawn_background_task(
            _finalize_runtime_operation(rt.id, op_name, mode, sample_ccu=sample_ccu),
            name=f"finalize-runtime-{rt.id}",
        )
    return rt


async def _finalize_runtime_operation(
    runtime_id: str,
    op_name: str,
    mode: str,
    sample_ccu: bool = True,
) -> RuntimeRecord:
    control = registry.get_control(mode)
    vault = get_vault()

    with Session(get_engine()) as session:
        rt = session.get(RuntimeRecord, runtime_id)
        if rt is None:
            raise ColabAPIError("Runtime record disappeared", status_code=404)
        try:
            access_token = await get_valid_access_token(session, mode)
            op = await control.wait_operation(access_token, op_name, timeout="60s")
            for _ in range(15):
                if op.get("done"):
                    break
                await asyncio.sleep(2.0)
                op = await control.get_operation(access_token, op_name)

            if not op.get("done"):
                rt.status = "UNREACHABLE"
                rt.last_error = f"Provisioning operation timed out before completion (operation={op_name})"
                rt.updated_at = utcnow()
                session.add(rt)
                session.commit()
                session.refresh(rt)
                await event_bus.publish_global(
                    "runtime_updated",
                    {"runtime_id": rt.id, "status": rt.status, "error": rt.last_error},
                )
                session.expunge(rt)
                return rt

            if op.get("error"):
                err = op["error"]
                rt.status = "UNREACHABLE"
                rt.last_error = f"{err.get('message', 'Provisioning failed')} (code={err.get('code')})"
                rt.updated_at = utcnow()
                session.add(rt)
                session.commit()
                session.refresh(rt)
                await event_bus.publish_global(
                    "runtime_updated",
                    {"runtime_id": rt.id, "status": rt.status, "error": rt.last_error},
                )
                session.expunge(rt)
                return rt

            resp_rt = op.get("response") or {}
            if resp_rt.get("name"):
                rt.resource_name = resp_rt["name"]
            if resp_rt.get("version"):
                rt.runtime_version = resp_rt["version"]
            conn = resp_rt.get("connectionInfo") or {}
            if (not conn.get("token") or not conn.get("url")) and not rt.resource_name.startswith("runtimes/pending-"):
                # Fetch explicitly if operation response omits connectionInfo
                resp_rt = await control.get_runtime(access_token, rt.resource_name)
                conn = resp_rt.get("connectionInfo") or {}

            proxy_url = str(conn.get("url") or "").strip()
            proxy_token = str(conn.get("token") or "").strip()
            if not proxy_url or not proxy_token:
                rt.status = "UNREACHABLE"
                rt.last_error = "Provisioning completed without valid proxy connectionInfo (missing url or token)"
                rt.updated_at = utcnow()
                session.add(rt)
                session.commit()
                session.refresh(rt)
                await event_bus.publish_global(
                    "runtime_updated",
                    {"runtime_id": rt.id, "status": rt.status, "error": rt.last_error},
                )
                session.expunge(rt)
                return rt

            # Settle existing READY runtimes BEFORE flipping this runtime to READY so its
            # new burn rate is never retroactively averaged over the previous interval.
            if sample_ccu:
                try:
                    with Session(get_engine()) as pre_session:
                        await sample_compute_units(pre_session, mode=mode, publish_event=False)
                except Exception as exc:
                    logger.warning("Pre-ready compute units sample failed (mode=%s): %s", mode, exc)

            rt.enc_proxy_url = vault.encrypt_str(proxy_url)
            rt.enc_proxy_token = vault.encrypt_str(proxy_token)
            rt.token_expire_at = parse_iso_dt(conn.get("expireTime"))
            rt.status = "READY"
            rt.last_error = ""
            rt.last_seen_at = utcnow()
            rt.updated_at = utcnow()
            session.add(rt)
            session.commit()
            session.refresh(rt)

            await event_bus.publish_global(
                "runtime_updated",
                {"runtime_id": rt.id, "status": rt.status, "resource_name": rt.resource_name},
            )
            # Immediate initial telemetry & compute unit accounting
            try:
                ensure_runtime_usage_ledger(session, rt, start_from_now=True)
            except Exception as exc:
                logger.warning("Failed to initialize usage ledger for runtime %s: %s", rt.id, exc)
                session.rollback()
            try:
                await sample_runtime(session, rt)
            except Exception:
                pass
            if sample_ccu:
                try:
                    with Session(get_engine()) as post_session:
                        await sample_compute_units(post_session, mode=mode, publish_event=True)
                except Exception as exc:
                    logger.warning("Post-ready compute units sample failed (mode=%s): %s", mode, exc)
            session.refresh(rt)
            session.expunge(rt)
            return rt
        except Exception as exc:
            rt.status = "UNREACHABLE"
            rt.last_error = str(exc)
            rt.updated_at = utcnow()
            session.add(rt)
            session.commit()
            session.refresh(rt)
            await event_bus.publish_global(
                "runtime_updated",
                {"runtime_id": rt.id, "status": rt.status, "error": rt.last_error},
            )
            session.expunge(rt)
            return rt


async def delete_runtime_record(session: Session, runtime_id: str) -> None:
    rt = session.get(RuntimeRecord, runtime_id)
    if rt is None:
        raise ColabAPIError("Runtime not found", status_code=404)

    deps = session.exec(
        select(Deployment).where(
            Deployment.runtime_id == rt.id,
            Deployment.status.in_(["PENDING", "SYNCING", "BUILDING", "RUNNING"]),  # type: ignore[attr-defined]
        )
    ).all()
    if deps:
        from app.services.deployer import stop_deployment

        for dep in deps:
            try:
                await stop_deployment(session, dep)
            except Exception:
                dep.status = "STOPPED"
                dep.health_status = "unknown"
                dep.finished_at = dep.finished_at or utcnow()
                dep.updated_at = utcnow()
                session.add(dep)
        session.commit()

    # Settle current active runtime pool BEFORE deleting remote / changing status so
    # this runtime's final interval is accurately attributed to itself and never double-charged
    # onto surviving runtimes.
    if rt.status == "READY":
        try:
            with Session(get_engine()) as pre_session:
                await sample_compute_units(pre_session, mode=rt.provider_mode, publish_event=False)
        except Exception as exc:
            logger.warning("Pre-delete compute units sample failed (runtime=%s): %s", rt.id, exc)

    control = registry.get_control(rt.provider_mode)
    try:
        access_token = await get_valid_access_token(session, rt.provider_mode)
        await control.delete_runtime(access_token, rt.resource_name, allow_missing=True)
    except Exception:
        pass

    rt.status = "DELETED"
    rt.monitor_session_id = ""
    rt.updated_at = utcnow()
    session.add(rt)
    session.commit()
    clear_runtime_monitor_cache(rt.id)

    settled_cu = 0.0
    try:
        _, settled_cu = settle_runtime_usage_with_delta(session, rt, final_status="DELETED")
    except Exception as exc:
        logger.warning("Failed to finalize usage ledger for deleted runtime %s: %s", rt.id, exc)
        session.rollback()

    await event_bus.publish_global("runtime_deleted", {"runtime_id": rt.id})
    try:
        with Session(get_engine()) as post_session:
            await sample_compute_units(
                post_session,
                mode=rt.provider_mode,
                publish_event=True,
                already_settled_cu=settled_cu,
            )
    except Exception as exc:
        logger.warning("Post-delete compute units sample failed (runtime=%s): %s", rt.id, exc)


async def seed_demo_data_if_empty() -> None:
    """Seeds an out-of-the-box sandbox runtime, two starter projects, and alert rules in mock mode."""
    if registry.mode != "mock":
        return

    with Session(get_engine()) as session:
        ensure_mock_account(session)

        # Default alert rules
        if not session.exec(select(AlertRule)).first():
            session.add(
                AlertRule(
                    name="运行时被回收 / 404 失联告警",
                    rule_type="RUNTIME_LOST",
                    threshold=1.0,
                    enabled=True,
                )
            )
            session.add(
                AlertRule(
                    name="GPU 显存高水位预警 (>90%)",
                    rule_type="GPU_MEM_HIGH",
                    threshold=90.0,
                    enabled=True,
                )
            )
            session.add(
                AlertRule(
                    name="训练/部署任务异常退出告警",
                    rule_type="JOB_FAILED",
                    threshold=1.0,
                    enabled=True,
                )
            )
            session.add(
                AlertRule(
                    name="计算点数余额低水位预警 (≤ 20 CU)",
                    rule_type="CCU_BALANCE_LOW",
                    threshold=20.0,
                    enabled=True,
                )
            )
            session.commit()

        # Default starter projects (1 training JOB + 1 inference SERVICE)
        if not session.exec(select(Project)).first():
            vault = get_vault()
            p_train = Project(
                name="Qwen LoRA 微调实验",
                slug="qwen-lora-finetune",
                description="模拟多 Epoch 模型微调任务，周期输出 loss/step 日志并写出 checkpoint 文件。",
                kind="JOB",
                source_type="INLINE",
                inline_script=(
                    "import os, time, json\n"
                    "os.makedirs('checkpoints', exist_ok=True)\n"
                    "print('[TRAIN] Initializing Qwen-LoRA trainer on', os.environ.get('COLAB_ACCELERATOR', 'GPU'), flush=True)\n"
                    "for step in range(1, 21):\n"
                    "    loss = round(2.4 / (1 + step * 0.28), 4)\n"
                    "    print(f'[TRAIN] epoch={(step-1)//5 + 1}/4 step={step}/20 loss={loss} lr=2e-4', flush=True)\n"
                    "    if step % 5 == 0:\n"
                    "        ckpt = f'checkpoints/step_{step}.json'\n"
                    "        with open(ckpt, 'w') as f:\n"
                    "            json.dump({'step': step, 'loss': loss, 'ts': time.time()}, f)\n"
                    "        print(f'[CKPT] Saved checkpoint -> {ckpt}', flush=True)\n"
                    "    time.sleep(1.5)\n"
                    "print('[TRAIN] Fine-tuning completed successfully!', flush=True)\n"
                ),
                install_cmd="python3 --version",
                start_cmd="python3 -u main.py",
                preferred_variant="VARIANT_GPU",
                preferred_accelerator="T4",
                preferred_shape="SHAPE_STANDARD",
                min_free_vram_mb=4096,
                checkpoint_dir="checkpoints",
                checkpoint_target_uri="/content/drive/MyDrive/colab-checkpoints/qwen-lora",
                enc_env_json=vault.encrypt_json({"WANDB_MODE": "offline", "EPOCHS": "4"}),
            )
            p_srv = Project(
                name="轻量推理 API 服务",
                slug="mini-inference-api",
                description="启动内置 HTTP 推理服务并暴露 /health 与 /predict 端点，展示 Service 健康探活与公网隧道回填。",
                kind="SERVICE",
                source_type="INLINE",
                inline_script=(
                    "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                    "import json, os, time\n"
                    "PORT = int(os.environ.get('PORT', '18080'))\n"
                    "class Handler(BaseHTTPRequestHandler):\n"
                    "    def do_GET(self):\n"
                    "        if self.path == '/health':\n"
                    "            body = json.dumps({'status': 'ok', 'uptime': round(time.time(), 1)}).encode()\n"
                    "            self.send_response(200)\n"
                    "            self.send_header('Content-Type', 'application/json')\n"
                    "            self.end_headers()\n"
                    "            self.wfile.write(body)\n"
                    "        else:\n"
                    "            body = json.dumps({'service': 'mini-inference-api', 'model': 'demo-v1', 'device': os.environ.get('COLAB_ACCELERATOR', 'T4')}).encode()\n"
                    "            self.send_response(200)\n"
                    "            self.send_header('Content-Type', 'application/json')\n"
                    "            self.end_headers()\n"
                    "            self.wfile.write(body)\n"
                    "    def log_message(self, fmt, *args):\n"
                    "        print('[HTTP]', fmt % args, flush=True)\n"
                    "print(f'[SERVICE] Inference server listening on 0.0.0.0:{PORT}', flush=True)\n"
                    "HTTPServer(('0.0.0.0', PORT), Handler).serve_forever()\n"
                ),
                install_cmd="",
                start_cmd="python3 -u main.py",
                preferred_variant="VARIANT_GPU",
                preferred_accelerator="T4",
                preferred_shape="SHAPE_STANDARD",
                min_free_vram_mb=2048,
                health_port=18080,
                health_path="/health",
                enable_tunnel=True,
                enc_env_json=vault.encrypt_json({"PORT": "18080", "MODEL_ID": "demo-instruct-7b"}),
            )
            session.add(p_train)
            session.add(p_srv)
            session.commit()

        # Ensure at least one mock runtime is present on fresh boot
        existing_rt = session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.provider_mode == "mock",
                RuntimeRecord.status != "DELETED",
            )
        ).first()
        if existing_rt is None:
            await create_runtime_and_wait(
                session,
                RuntimeCreateIn(
                    display_name="gpu-t4-sandbox-01",
                    variant="VARIANT_GPU",
                    accelerator="T4",
                    shape="SHAPE_STANDARD",
                ),
                wait_ready=True,
                sample_ccu=False,
            )
        else:
            await sync_runtimes_from_provider(session)

        seed_mock_compute_units_if_empty(session)
