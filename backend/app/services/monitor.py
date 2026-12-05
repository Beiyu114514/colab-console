from datetime import timedelta
import json
import math
import re
import time
from typing import Any, Optional
from urllib.parse import urlsplit

from sqlmodel import Session, delete, select

from app.core.config import get_settings
from app.core.crypto import get_vault
from app.core.db import get_engine
from app.core.events import event_bus
from app.models.entities import AlertRule, Deployment, MetricSample, Project, RuntimeRecord, utcnow
from app.providers.base import ColabAPIError, RuntimeConnection
from app.providers.mock_colab import lookup_spec_meta
from app.providers.registry import registry
from app.services.alert_service import trigger_alert
from app.services.token_refresher import mark_runtime_deployments_lost, refresh_single_runtime_token

# Pure-stdlib probe script executed inside a Colab runtime to fetch GPU/CPU/RAM/Disk & deployed process states
RUNTIME_PROBE_SCRIPT = r"""
import glob, http.client, json, os, shutil, subprocess

root = os.environ.get("COLAB_MOCK_ROOT", "")
status_dir = os.path.join(root, "tmp", "colab_console") if root else "/tmp/colab_console"

# 1. GPU metrics via nvidia-smi
gpu = {"name": "", "util": 0.0, "mem_used": 0.0, "mem_total": 0.0, "temp": 0.0}
try:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
         "--format=csv,noheader,nounits"],
        stderr=subprocess.DEVNULL, timeout=3
    ).decode().strip().splitlines()
    if out:
        parts = [p.strip() for p in out[0].split(",")]
        gpu = {
            "name": parts[0],
            "util": float(parts[1]),
            "mem_used": float(parts[2]),
            "mem_total": float(parts[3]),
            "temp": float(parts[4]),
        }
except Exception:
    pass

# 2. CPU & RAM from /proc
ram_total_mb, ram_used_mb = 0.0, 0.0
try:
    meminfo = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            meminfo[k.strip()] = int(v.strip().split()[0])
    total_kb = meminfo.get("MemTotal", 0)
    avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
    ram_total_mb = round(total_kb / 1024.0, 1)
    ram_used_mb = round((total_kb - avail_kb) / 1024.0, 1)
except Exception:
    pass

cpu_pct = 0.0
try:
    load1, _, _ = os.getloadavg()
    cpus = os.cpu_count() or 1
    cpu_pct = round(min(100.0, (load1 / cpus) * 100.0), 1)
except Exception:
    pass

# 3. Disk usage for /content
disk_path = os.path.join(root, "content") if root else "/content"
if not os.path.exists(disk_path):
    disk_path = "/"
du = shutil.disk_usage(disk_path)
disk_total_gb = round(du.total / (1024**3), 2)
disk_used_gb = round(du.used / (1024**3), 2)

# 4. Inspect deployed runner_daemon status files
def _safe_health_path(raw_path):
    if not isinstance(raw_path, str):
        return None
    p = raw_path.strip() or "/health"
    if not p.startswith("/") or p.startswith("//"):
        return None
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in p) or "\\" in p:
        return None
    return p

deployments = {}
if os.path.isdir(status_dir):
    for sf in glob.glob(os.path.join(status_dir, "*.status.json")):
        try:
            with open(sf) as f:
                st = json.load(f)
            dep_id = st.get("deployment_id")
            if not dep_id:
                continue
            pid = st.get("pid")
            alive = False
            if pid is not None and not isinstance(pid, bool):
                try:
                    pid_int = int(pid)
                    if pid_int > 0:
                        os.kill(pid_int, 0)
                        # Check if zombie
                        stat_path = f"/proc/{pid_int}/stat"
                        if os.path.exists(stat_path):
                            with open(stat_path) as pf:
                                if " Z " not in pf.read():
                                    alive = True
                        else:
                            alive = True
                except (OSError, ValueError, TypeError):
                    alive = False
            # Avoid race when runner exits cleanly between reading status.json and os.kill
            if not alive and st.get("status") not in ("SUCCEEDED", "FAILED", "STOPPED"):
                try:
                    with open(sf) as f2:
                        st = json.load(f2)
                except Exception:
                    pass
            st["alive"] = alive
            # Optional HTTP health probe strictly pinned to 127.0.0.1 (no redirects / no userinfo SSRF)
            port = st.get("health_port")
            hpath = _safe_health_path(st.get("health_path") or "/health")
            if alive and port is not None:
                try:
                    port_int = int(port)
                    if not (1 <= port_int <= 65535) or hpath is None:
                        st["health_status"] = "unhealthy"
                    else:
                        conn = http.client.HTTPConnection("127.0.0.1", port_int, timeout=2)
                        try:
                            conn.request("GET", hpath)
                            resp = conn.getresponse()
                            resp.read(1024)
                            st["health_status"] = "healthy" if 200 <= resp.status < 400 else "unhealthy"
                        finally:
                            conn.close()
                except Exception:
                    st["health_status"] = "unhealthy"
            elif alive:
                st["health_status"] = "healthy"
            else:
                st["health_status"] = "unknown"
            deployments[dep_id] = st
        except Exception:
            pass

print(json.dumps({
    "gpu": gpu,
    "cpu_pct": cpu_pct,
    "ram_used_mb": ram_used_mb,
    "ram_total_mb": ram_total_mb,
    "disk_used_gb": disk_used_gb,
    "disk_total_gb": disk_total_gb,
    "deployments": deployments,
}))
"""


_VALID_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def sanitize_public_url(raw_url: Any, provider_mode: str = "live") -> str:
    """Validates deployment public_url from untrusted runtime status.json before storing/rendering."""
    if not isinstance(raw_url, str):
        return ""
    clean = raw_url.strip()
    if not clean or len(clean) > 2048:
        return ""
    if "\\" in clean or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in clean):
        return ""
    parsed = urlsplit(clean)
    scheme = parsed.scheme.lower()
    if parsed.username is not None or parsed.password is not None:
        return ""
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname or len(hostname) > 253 or not _VALID_HOSTNAME_RE.match(hostname):
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port is not None and not (1 <= port <= 65535):
        return ""

    extra_hosts = get_settings().allowed_public_url_host_list

    def _host_allowed(host: str) -> bool:
        if host.endswith(".trycloudflare.com") and len(host) > len(".trycloudflare.com"):
            return True
        for rule in extra_hosts:
            if rule.startswith(".") and host.endswith(rule) and len(host) > len(rule):
                return True
            if host == rule:
                return True
        return False

    if scheme == "https" and _host_allowed(hostname):
        return clean
    if provider_mode == "mock" and scheme == "http" and hostname in ("127.0.0.1", "localhost"):
        return clean
    return ""


def build_runtime_connection(runtime: RuntimeRecord) -> RuntimeConnection:
    vault = get_vault()
    return RuntimeConnection(
        runtime_id=runtime.id,
        resource_name=runtime.resource_name,
        proxy_url=vault.decrypt_str(runtime.enc_proxy_url),
        proxy_token=vault.decrypt_str(runtime.enc_proxy_token),
        variant=runtime.variant,
        accelerator=runtime.accelerator,
        shape=runtime.shape,
    )


def _synthesize_mock_gpu(runtime: RuntimeRecord, active_deployments: int) -> dict[str, Any]:
    meta = lookup_spec_meta(runtime.variant, runtime.accelerator, runtime.shape)
    vram_total_mb = float((meta.get("vram_gb") or 0) * 1024)
    if vram_total_mb <= 0:
        return {"name": "CPU Only", "util": 0.0, "mem_used": 0.0, "mem_total": 0.0, "temp": 0.0}

    phase = time.time() / 12.0 + (hash(runtime.id) % 17)
    wave = 0.5 + 0.5 * math.sin(phase)
    if active_deployments > 0:
        util = round(min(99.0, 38.0 + active_deployments * 22.0 + wave * 18.0), 1)
        mem_ratio = min(0.92, 0.28 + active_deployments * 0.24 + wave * 0.08)
        temp = round(52.0 + active_deployments * 8.0 + wave * 6.0, 1)
    else:
        util = round(2.0 + wave * 4.0, 1)
        mem_ratio = 0.04 + wave * 0.02
        temp = round(34.0 + wave * 3.0, 1)

    return {
        "name": f"NVIDIA {runtime.accelerator}" if runtime.variant == "VARIANT_GPU" else f"Google TPU {runtime.accelerator}",
        "util": util,
        "mem_used": round(vram_total_mb * mem_ratio, 1),
        "mem_total": vram_total_mb,
        "temp": temp,
    }


async def sample_runtime(session: Session, runtime: RuntimeRecord) -> Optional[MetricSample]:
    jupyter = registry.get_jupyter(runtime.provider_mode)
    control = registry.get_control(runtime.provider_mode)
    conn = build_runtime_connection(runtime)

    try:
        kernels = await jupyter.list_kernels(conn)
        if runtime.provider_mode == "mock" and not get_settings().allow_mock_local_exec:
            exec_res = None
        else:
            exec_res = await jupyter.execute_python(conn, RUNTIME_PROBE_SCRIPT, timeout_seconds=15.0)
    except ColabAPIError as exc:
        if exc.status_code == 404:
            # Try one silent token refresh before declaring runtime lost
            runtime = await refresh_single_runtime_token(session, runtime, control, runtime.provider_mode)
            if runtime.status == "UNREACHABLE":
                await _mark_deployments_lost(session, runtime)
                return None
            conn = build_runtime_connection(runtime)
            kernels = await jupyter.list_kernels(conn)
            if runtime.provider_mode == "mock" and not get_settings().allow_mock_local_exec:
                exec_res = None
            else:
                exec_res = await jupyter.execute_python(conn, RUNTIME_PROBE_SCRIPT, timeout_seconds=15.0)
        else:
            runtime.last_error = exc.message
            runtime.updated_at = utcnow()
            session.add(runtime)
            session.commit()
            return None

    payload: dict[str, Any] = {}
    if exec_res and exec_res.stdout.strip():
        try:
            payload = json.loads(exec_res.stdout.strip().splitlines()[-1])
        except Exception:
            payload = {}

    dep_states: dict[str, dict[str, Any]] = payload.get("deployments") or {}
    running_count = await _reconcile_deployments(session, runtime, dep_states)

    gpu = payload.get("gpu") or {}
    if not gpu.get("mem_total") and runtime.provider_mode == "mock":
        gpu = _synthesize_mock_gpu(runtime, running_count)

    meta = lookup_spec_meta(runtime.variant, runtime.accelerator, runtime.shape)
    ram_total = float(payload.get("ram_total_mb") or (meta.get("ram_gb", 13) * 1024))
    ram_used = float(payload.get("ram_used_mb") or 0.0)
    if runtime.provider_mode == "mock":
        mock_ram_total = float(meta.get("ram_gb", 13) * 1024)
        ram_total = mock_ram_total
        ram_used = min(mock_ram_total * 0.88, round(1850.0 + running_count * 1400.0 + (ram_used % 500.0), 1))

    sample = MetricSample(
        runtime_id=runtime.id,
        gpu_name=str(gpu.get("name") or ""),
        gpu_util_pct=float(gpu.get("util") or 0.0),
        gpu_mem_used_mb=float(gpu.get("mem_used") or 0.0),
        gpu_mem_total_mb=float(gpu.get("mem_total") or 0.0),
        gpu_temp_c=float(gpu.get("temp") or 0.0),
        cpu_pct=float(payload.get("cpu_pct") or 0.0),
        ram_used_mb=ram_used,
        ram_total_mb=ram_total,
        disk_used_gb=float(payload.get("disk_used_gb") or 0.0),
        disk_total_gb=float(payload.get("disk_total_gb") or 100.0),
        active_kernels=len(kernels),
    )
    session.add(sample)
    runtime.last_seen_at = utcnow()
    runtime.last_error = ""
    runtime.updated_at = utcnow()
    session.add(runtime)
    session.commit()
    session.refresh(sample)

    # Evaluate GPU VRAM threshold alerts strictly against enabled rules
    if sample.gpu_mem_total_mb > 0:
        vram_pct = (sample.gpu_mem_used_mb / sample.gpu_mem_total_mb) * 100.0
        vram_rules = session.exec(
            select(AlertRule).where(AlertRule.rule_type == "GPU_MEM_HIGH", AlertRule.enabled == True)  # noqa: E712
        ).all()
        breached_rules = [r for r in vram_rules if vram_pct >= r.threshold]
        if breached_rules:
            threshold = min(r.threshold for r in breached_rules)
            await trigger_alert(
                session,
                rule_type="GPU_MEM_HIGH",
                severity="warn",
                title=f"GPU 显存使用率超过 {threshold:.0f}%: {runtime.display_name or runtime.resource_name}",
                detail=f"当前显存 {sample.gpu_mem_used_mb:.0f} / {sample.gpu_mem_total_mb:.0f} MB ({vram_pct:.1f}%)",
                runtime_id=runtime.id,
                matched_rules=breached_rules,
            )

    await event_bus.publish_global(
        "metric_sampled",
        {
            "runtime_id": runtime.id,
            "gpu_util_pct": sample.gpu_util_pct,
            "gpu_mem_used_mb": sample.gpu_mem_used_mb,
            "gpu_mem_total_mb": sample.gpu_mem_total_mb,
            "cpu_pct": sample.cpu_pct,
            "ram_used_mb": sample.ram_used_mb,
            "active_kernels": sample.active_kernels,
        },
    )
    return sample


async def _reconcile_deployments(
    session: Session,
    runtime: RuntimeRecord,
    dep_states: dict[str, dict[str, Any]],
) -> int:
    active_deps = session.exec(
        select(Deployment).where(
            Deployment.runtime_id == runtime.id,
            Deployment.status.in_(["SYNCING", "BUILDING", "RUNNING"]),  # type: ignore[attr-defined]
        )
    ).all()
    running_count = 0
    for dep in active_deps:
        st = dep_states.get(dep.id)
        if not st:
            if dep.status == "RUNNING":
                running_count += 1
            continue

        changed = False
        raw_pid = st.get("pid")
        if raw_pid is not None and not isinstance(raw_pid, bool):
            try:
                parsed_pid = int(raw_pid)
            except (TypeError, ValueError):
                parsed_pid = None
            if parsed_pid and parsed_pid > 0 and dep.pid != parsed_pid:
                dep.pid = parsed_pid
                changed = True
        safe_pub_url = sanitize_public_url(st.get("public_url"), runtime.provider_mode)
        if safe_pub_url and dep.public_url != safe_pub_url:
            dep.public_url = safe_pub_url
            changed = True

        new_health = str(st.get("health_status") or dep.health_status)
        if dep.health_status != new_health:
            dep.health_status = new_health
            changed = True

        remote_status = str(st.get("status") or "")
        alive = bool(st.get("alive"))
        if alive:
            if dep.status != "RUNNING" and remote_status == "RUNNING":
                dep.status = "RUNNING"
                changed = True
            running_count += 1
            if new_health == "unhealthy":
                proj = session.get(Project, dep.project_id)
                if proj and proj.kind == "SERVICE":
                    await trigger_alert(
                        session,
                        rule_type="HEALTH_FAILED",
                        severity="warn",
                        title=f"服务健康检查失败: {proj.name}",
                        detail=f"端口 {proj.health_port}{proj.health_path} 未返回 2xx/3xx 响应",
                        runtime_id=runtime.id,
                        deployment_id=dep.id,
                    )
        elif remote_status in ("SUCCEEDED", "FAILED", "STOPPED"):
            dep.status = remote_status
            dep.exit_code = st.get("exit_code")
            dep.finished_at = dep.finished_at or utcnow()
            changed = True
            if remote_status == "FAILED":
                proj = session.get(Project, dep.project_id)
                await trigger_alert(
                    session,
                    rule_type="JOB_FAILED",
                    severity="critical",
                    title=f"部署任务异常退出: {proj.name if proj else dep.project_id}",
                    detail=f"退出码 {dep.exit_code}, 日志路径 {dep.log_path}",
                    runtime_id=runtime.id,
                    deployment_id=dep.id,
                )
        else:
            # Runner process died unexpectedly (e.g. OOM killer / SIGKILL) before recording a terminal state
            dep.status = "FAILED"
            dep.health_status = "unknown"
            dep.exit_code = st.get("exit_code") if st.get("exit_code") is not None else -9
            if not dep.error_message:
                dep.error_message = (
                    f"Workload process (PID {dep.pid or st.get('pid') or '?'}) exited unexpectedly "
                    f"(last state: {remote_status or 'UNKNOWN'}, possibly OOM/SIGKILL)."
                )
            dep.finished_at = dep.finished_at or utcnow()
            changed = True
            proj = session.get(Project, dep.project_id)
            await trigger_alert(
                session,
                rule_type="JOB_FAILED",
                severity="critical",
                title=f"部署进程异常终止 (OOM/SIGKILL): {proj.name if proj else dep.project_id}",
                detail=dep.error_message,
                runtime_id=runtime.id,
                deployment_id=dep.id,
            )

        if changed:
            dep.updated_at = utcnow()
            session.add(dep)
            session.commit()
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
    return running_count


async def _mark_deployments_lost(session: Session, runtime: RuntimeRecord) -> None:
    await mark_runtime_deployments_lost(session, runtime)


async def run_monitor_pass() -> int:
    settings = get_settings()
    sampled = 0
    with Session(get_engine()) as session:
        runtimes = session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.status == "READY",
                RuntimeRecord.provider_mode == registry.mode,
            )
        ).all()
        for rt in runtimes:
            try:
                res = await sample_runtime(session, rt)
                if res:
                    sampled += 1
            except Exception:
                continue

        # Prune old metric samples beyond retention window
        cutoff = utcnow() - timedelta(days=settings.metric_retention_days)
        session.exec(delete(MetricSample).where(MetricSample.ts < cutoff))
        session.commit()
    return sampled
