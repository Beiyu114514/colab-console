from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import re
import time
from typing import Any, Optional, TypeVar
from urllib.parse import urlsplit

from sqlmodel import Session, delete, select

from app.core.config import get_settings
from app.core.crypto import get_vault
from app.core.db import get_engine
from app.core.events import event_bus
from app.models.entities import AlertRule, Deployment, MetricSample, Project, RuntimeRecord, utcnow
from app.providers.base import ColabAPIError, JupyterProxyProvider, RuntimeConnection
from app.providers.mock_colab import lookup_spec_meta
from app.providers.registry import registry
from app.services.alert_service import trigger_alert
from app.services.token_refresher import mark_runtime_deployments_lost, refresh_single_runtime_token

logger = logging.getLogger(__name__)

T = TypeVar("T")

_MONITOR_SESSION_NAME = "_colab_console_monitor.ipynb"
# In-memory runtime VM fingerprints: runtime_id -> (vm_marker, vm_boot_id, vm_hostname)
_RUNTIME_VM_FINGERPRINTS: dict[str, tuple[str, str, str]] = {}
# Consecutive probes where a previously launched deployment's status.json was missing
_MISSING_DEP_STREAKS: dict[str, int] = {}


def reset_monitor_caches() -> None:
    """Clears in-memory monitor fingerprints and missing-status streaks (used on reset/tests)."""
    _RUNTIME_VM_FINGERPRINTS.clear()
    _MISSING_DEP_STREAKS.clear()


def clear_runtime_monitor_cache(runtime_id: str) -> None:
    _RUNTIME_VM_FINGERPRINTS.pop(runtime_id, None)


# Pure-stdlib probe script executed inside a Colab runtime (safe for persistent kernel reuse)
RUNTIME_PROBE_SCRIPT = r"""
def _colab_console_probe():
    import glob, http.client, json, os, shutil, socket, subprocess, uuid

    root = os.environ.get("COLAB_MOCK_ROOT", "")
    status_dir = os.path.join(root, "tmp", "colab_console") if root else "/tmp/colab_console"
    status_dir_exists = os.path.isdir(status_dir)

    # 0. VM identity fingerprint to detect Colab container resets / silent VM swaps
    vm_boot_id = ""
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as bf:
            vm_boot_id = bf.read().strip()
    except Exception:
        vm_boot_id = ""
    try:
        vm_hostname = socket.gethostname()
    except Exception:
        vm_hostname = ""

    marker_path = os.path.join(status_dir, ".vm_marker")
    vm_marker = ""
    vm_marker_created = False
    try:
        if os.path.isfile(marker_path):
            with open(marker_path, "r", encoding="utf-8") as mf:
                vm_marker = mf.read().strip()
        if not vm_marker:
            os.makedirs(status_dir, exist_ok=True)
            vm_marker = uuid.uuid4().hex
            tmp_marker = f"{marker_path}.{os.getpid()}.tmp"
            with open(tmp_marker, "w", encoding="utf-8") as mf:
                mf.write(vm_marker)
            os.replace(tmp_marker, marker_path)
            vm_marker_created = True
    except Exception:
        pass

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
    if status_dir_exists:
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
        "probe_ok": True,
        "status_dir_exists": status_dir_exists,
        "vm_marker": vm_marker,
        "vm_marker_created": vm_marker_created,
        "vm_boot_id": vm_boot_id,
        "vm_hostname": vm_hostname,
        "gpu": gpu,
        "cpu_pct": cpu_pct,
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
        "disk_used_gb": disk_used_gb,
        "disk_total_gb": disk_total_gb,
        "deployments": deployments,
    }))

_colab_console_probe()
del _colab_console_probe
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


def _is_proxy_token_error(exc: ColabAPIError, *, allow_jupyter_404: bool = False) -> bool:
    if exc.status_code in (401, 403):
        return True
    if exc.status_code == 404:
        if exc.reason == "JUPYTER_NOT_FOUND":
            return allow_jupyter_404
        return True
    return False


async def run_with_runtime_proxy_retry(
    session: Session,
    runtime: RuntimeRecord,
    op: Callable[[RuntimeConnection], Awaitable[T]],
    *,
    allow_jupyter_404: bool = False,
) -> T:
    """Executes a Jupyter proxy operation, transparently refreshing the proxy token once on 401/403/404."""
    conn = build_runtime_connection(runtime)
    try:
        return await op(conn)
    except ColabAPIError as exc:
        if not _is_proxy_token_error(exc, allow_jupyter_404=allow_jupyter_404):
            raise
        control = registry.get_control(runtime.provider_mode)
        refreshed = await refresh_single_runtime_token(
            session,
            runtime,
            control,
            runtime.provider_mode,
            failed_proxy_token=conn.proxy_token,
        )
        if refreshed.status != "READY":
            clear_runtime_monitor_cache(refreshed.id)
            raise ColabAPIError(
                refreshed.last_error or "Associated Colab runtime is no longer reachable.",
                status_code=404,
                reason="RUNTIME_UNREACHABLE",
            ) from exc
        new_conn = build_runtime_connection(refreshed)
        # On 404, only retry if token or URL actually changed (avoids pointless retry on real missing paths)
        if (
            exc.status_code == 404
            and new_conn.proxy_token == conn.proxy_token
            and new_conn.proxy_url == conn.proxy_url
        ):
            raise
        return await op(new_conn)


async def _ensure_monitor_kernel(
    session: Session,
    runtime: RuntimeRecord,
    jupyter: JupyterProxyProvider,
    conn: RuntimeConnection,
    kernels: list[dict[str, Any]],
    *,
    force_recreate: bool = False,
) -> Optional[str]:
    """Maintains a single persistent Jupyter session per live runtime to keep Colab active without kernel churn."""
    if runtime.provider_mode != "live":
        return None
    try:
        sessions = await jupyter.list_sessions(conn)
    except ColabAPIError as exc:
        if exc.status_code in (401, 403, 404) and exc.reason != "JUPYTER_NOT_FOUND":
            raise
        return None

    live_kernel_ids = {str(k.get("id") or "") for k in kernels if isinstance(k, dict) and k.get("id")}
    matched_session: Optional[dict[str, Any]] = None
    if runtime.monitor_session_id:
        for s in sessions:
            if str(s.get("id") or "") == runtime.monitor_session_id:
                matched_session = s
                break
    if matched_session is None:
        for s in sessions:
            if s.get("name") == _MONITOR_SESSION_NAME or s.get("path") == _MONITOR_SESSION_NAME:
                matched_session = s
                break

    if matched_session is not None:
        sid = str(matched_session.get("id") or "")
        kid = str((matched_session.get("kernel") or {}).get("id") or "")
        if not force_recreate and sid and kid and kid in live_kernel_ids:
            if runtime.monitor_session_id != sid:
                runtime.monitor_session_id = sid
                session.add(runtime)
                session.commit()
            return kid
        if sid:
            try:
                await jupyter.delete_session(conn, sid)
            except Exception:
                pass

    try:
        created = await jupyter.create_session(
            conn,
            path=_MONITOR_SESSION_NAME,
            name=_MONITOR_SESSION_NAME,
            kernel_name="python3",
        )
    except ColabAPIError as exc:
        if exc.status_code in (401, 403, 404) and exc.reason != "JUPYTER_NOT_FOUND":
            raise
        return None

    sid = str(created.get("id") or "")
    kid = str((created.get("kernel") or {}).get("id") or "")
    if sid:
        runtime.monitor_session_id = sid
        session.add(runtime)
        session.commit()
    return kid or None


async def _execute_probe_on_runtime(
    session: Session,
    runtime: RuntimeRecord,
    jupyter: JupyterProxyProvider,
    conn: RuntimeConnection,
) -> tuple[list[dict[str, Any]], Any]:
    kernels = await jupyter.list_kernels(conn)
    if runtime.provider_mode == "mock" and not get_settings().allow_mock_local_exec:
        return kernels, None

    monitor_kid = await _ensure_monitor_kernel(session, runtime, jupyter, conn, kernels)
    if not monitor_kid:
        exec_res = await jupyter.execute_python(conn, RUNTIME_PROBE_SCRIPT, timeout_seconds=15.0)
        return kernels, exec_res

    try:
        exec_res = await jupyter.execute_python(
            conn,
            RUNTIME_PROBE_SCRIPT,
            kernel_id=monitor_kid,
            timeout_seconds=15.0,
        )
        return kernels, exec_res
    except (ColabAPIError, TimeoutError) as exc:
        # Distinguish a killed/restarted monitor kernel from an expired proxy token
        if isinstance(exc, ColabAPIError) and exc.status_code in (401, 403):
            raise
        kernels = await jupyter.list_kernels(conn)
        # list_kernels succeeded -> proxy token is still valid, only the monitor session/kernel died
        runtime.monitor_session_id = ""
        session.add(runtime)
        session.commit()
        monitor_kid = await _ensure_monitor_kernel(
            session, runtime, jupyter, conn, kernels, force_recreate=True
        )
        exec_res = await jupyter.execute_python(
            conn,
            RUNTIME_PROBE_SCRIPT,
            kernel_id=monitor_kid,
            timeout_seconds=15.0,
        )
        return kernels, exec_res


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def sample_runtime(session: Session, runtime: RuntimeRecord) -> Optional[MetricSample]:
    jupyter = registry.get_jupyter(runtime.provider_mode)
    control = registry.get_control(runtime.provider_mode)
    conn = build_runtime_connection(runtime)

    try:
        kernels, exec_res = await _execute_probe_on_runtime(session, runtime, jupyter, conn)
    except ColabAPIError as exc:
        if _is_proxy_token_error(exc):
            # Try one silent token refresh before declaring runtime lost or recording error
            runtime = await refresh_single_runtime_token(
                session,
                runtime,
                control,
                runtime.provider_mode,
                failed_proxy_token=conn.proxy_token,
            )
            if runtime.status == "UNREACHABLE":
                clear_runtime_monitor_cache(runtime.id)
                await _mark_deployments_lost(session, runtime)
                return None
            conn = build_runtime_connection(runtime)
            try:
                kernels, exec_res = await _execute_probe_on_runtime(session, runtime, jupyter, conn)
            except ColabAPIError as retry_exc:
                runtime.last_error = retry_exc.message
                runtime.updated_at = utcnow()
                session.add(runtime)
                session.commit()
                return None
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

    probe_ok = bool(payload.get("probe_ok")) or (
        "deployments" in payload and isinstance(payload.get("deployments"), dict)
    )
    status_dir_exists = bool(payload.get("status_dir_exists", True))

    # Detect silent Colab VM reset / container replacement while runtime stays READY
    vm_reset = False
    vm_reset_detail = ""
    if probe_ok:
        vm_marker = str(payload.get("vm_marker") or "").strip()
        vm_marker_created = bool(payload.get("vm_marker_created", False))
        vm_boot_id = str(payload.get("vm_boot_id") or "").strip()
        vm_hostname = str(payload.get("vm_hostname") or "").strip()
        prev_fp = _RUNTIME_VM_FINGERPRINTS.get(runtime.id)
        if prev_fp is not None:
            prev_marker, prev_boot_id, prev_host = prev_fp
            marker_wiped = bool(prev_marker) and (vm_marker_created or (bool(vm_marker) and vm_marker != prev_marker))
            boot_changed = bool(prev_boot_id and vm_boot_id and vm_boot_id != prev_boot_id)
            if marker_wiped or boot_changed:
                vm_reset = True
                reasons: list[str] = []
                if marker_wiped:
                    reasons.append("工作区标记文件 /tmp/colab_console/.vm_marker 丢失并重建")
                if boot_changed:
                    reasons.append(f"容器 boot_id 变更 ({prev_boot_id[:8]} -> {vm_boot_id[:8]})")
                if prev_host and vm_hostname and prev_host != vm_hostname:
                    reasons.append(f"主机名变更 ({prev_host} -> {vm_hostname})")
                vm_reset_detail = "；".join(reasons)
                logger.warning(
                    "Detected Colab VM reset on runtime %s (%s): %s",
                    runtime.id,
                    runtime.resource_name,
                    vm_reset_detail,
                )
        if vm_marker or vm_boot_id or vm_hostname:
            _RUNTIME_VM_FINGERPRINTS[runtime.id] = (vm_marker, vm_boot_id, vm_hostname)

    if vm_reset:
        runtime.monitor_session_id = ""
        runtime.last_error = f"检测到 Google Colab 运行时被重置，目录与运行中进程已清空（{vm_reset_detail}）"
        await trigger_alert(
            session,
            rule_type="RUNTIME_LOST",
            severity="critical",
            title=f"运行时容器被重置（目录与进程已清空）: {runtime.display_name or runtime.resource_name}",
            detail=vm_reset_detail,
            runtime_id=runtime.id,
        )
        await event_bus.publish_global(
            "runtime_reset",
            {
                "runtime_id": runtime.id,
                "resource_name": runtime.resource_name,
                "detail": vm_reset_detail,
            },
        )

    dep_states: dict[str, dict[str, Any]] = payload.get("deployments") or {}
    running_count = await _reconcile_deployments(
        session,
        runtime,
        dep_states,
        probe_ok=probe_ok,
        status_dir_exists=status_dir_exists,
        vm_reset=vm_reset,
    )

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
    if not vm_reset:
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
    *,
    probe_ok: bool = False,
    status_dir_exists: bool = True,
    vm_reset: bool = False,
) -> int:
    active_deps = session.exec(
        select(Deployment).where(
            Deployment.runtime_id == runtime.id,
            Deployment.status.in_(["SYNCING", "BUILDING", "RUNNING"]),  # type: ignore[attr-defined]
        )
    ).all()
    running_count = 0
    now = utcnow()
    for dep in active_deps:
        st = dep_states.get(dep.id)
        if not st:
            if probe_ok:
                started_utc = _as_utc(dep.started_at) or now
                age_sec = max(0.0, (now - started_utc).total_seconds())
                should_mark_lost = False
                lost_reason = ""
                if vm_reset:
                    should_mark_lost = True
                    lost_reason = (
                        "Associated Colab VM was reset (workspace directories and running processes were wiped)."
                    )
                elif dep.status in ("BUILDING", "RUNNING") and dep.pid is not None and age_sec >= 20.0:
                    streak = _MISSING_DEP_STREAKS.get(dep.id, 0) + 1
                    _MISSING_DEP_STREAKS[dep.id] = streak
                    if not status_dir_exists or streak >= 2:
                        should_mark_lost = True
                        lost_reason = (
                            "Deployment status file and process disappeared from runtime "
                            "(Colab VM may have been reset or /tmp/colab_console cleared)."
                        )
                if should_mark_lost:
                    _MISSING_DEP_STREAKS.pop(dep.id, None)
                    dep.status = "LOST"
                    dep.health_status = "unknown"
                    dep.error_message = lost_reason
                    dep.finished_at = dep.finished_at or now
                    dep.updated_at = now
                    session.add(dep)
                    session.commit()
                    proj = session.get(Project, dep.project_id)
                    await trigger_alert(
                        session,
                        rule_type="RUNTIME_LOST",
                        severity="critical",
                        title=f"部署进程与目录失联（运行时疑似重置）: {proj.name if proj else dep.project_id}",
                        detail=lost_reason,
                        runtime_id=runtime.id,
                        deployment_id=dep.id,
                    )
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
                    continue
            if dep.status == "RUNNING":
                running_count += 1
            continue

        _MISSING_DEP_STREAKS.pop(dep.id, None)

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
    mode = registry.mode
    sampled = 0
    with Session(get_engine()) as session:
        rt_ids = list(
            session.exec(
                select(RuntimeRecord.id).where(
                    RuntimeRecord.status == "READY",
                    RuntimeRecord.provider_mode == mode,
                )
            ).all()
        )
    for rt_id in rt_ids:
        try:
            with Session(get_engine()) as rt_session:
                rt = rt_session.get(RuntimeRecord, rt_id)
                if rt is None or rt.status != "READY" or rt.provider_mode != mode:
                    continue
                res = await sample_runtime(rt_session, rt)
                if res:
                    sampled += 1
        except Exception as exc:
            logger.warning("Runtime monitor pass failed for %s: %s", rt_id, exc)
            continue

    # Prune old metric samples beyond retention window
    with Session(get_engine()) as prune_session:
        cutoff = utcnow() - timedelta(days=settings.metric_retention_days)
        prune_session.exec(delete(MetricSample).where(MetricSample.ts < cutoff))
        prune_session.commit()
    return sampled
