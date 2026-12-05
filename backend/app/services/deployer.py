import asyncio
import json
import shlex
from typing import Optional

from sqlmodel import Session, select

from app.core.crypto import get_vault
from app.core.db import get_engine
from app.core.events import event_bus
from app.models.entities import Deployment, Project, RuntimeRecord, utcnow
from app.models.schemas import DeploymentOut, DeployRequestIn
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.alert_service import trigger_alert
from app.services.monitor import build_runtime_connection, sample_runtime
from app.services.scheduler import select_or_provision_runtime

# Injected into the Colab runtime to run JOB / SERVICE workloads detached from the Jupyter kernel
RUNNER_DAEMON_SCRIPT = r"""#!/usr/bin/env python3
import datetime, json, os, re, shutil, signal, subprocess, sys, threading, time

cfg_path = sys.argv[1]
with open(cfg_path, "r", encoding="utf-8") as f:
    cfg = json.load(f)

dep_id = cfg["deployment_id"]
workdir = cfg["workdir"]
log_path = cfg["log_path"]
status_path = cfg["status_path"]
install_cmd = cfg.get("install_cmd", "").strip()
start_cmd = cfg["start_cmd"].strip()
kind = cfg.get("kind", "JOB")
health_port = cfg.get("health_port")
health_path = cfg.get("health_path", "/health")
enable_tunnel = bool(cfg.get("enable_tunnel", False))
env_vars = cfg.get("env_vars") or {}
is_mock = bool(os.environ.get("COLAB_MOCK_ROOT"))

os.makedirs(workdir, exist_ok=True)
os.makedirs(os.path.dirname(log_path), exist_ok=True)

env = os.environ.copy()
for k, v in env_vars.items():
    env[str(k)] = str(v)

# Clean up config file containing decrypted env secrets immediately after loading
try:
    os.remove(cfg_path)
except OSError:
    pass

state = {
    "deployment_id": dep_id,
    "status": "BUILDING",
    "pid": os.getpid(),
    "child_pid": None,
    "exit_code": None,
    "public_url": "",
    "health_port": health_port,
    "health_path": health_path,
}

def write_state():
    tmp = status_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as sf:
        json.dump(state, sf)
    os.replace(tmp, status_path)

log_fp = open(log_path, "a", encoding="utf-8", buffering=1)

def log_line(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
    log_fp.write(f"[{ts}] {msg}\n")
    log_fp.flush()

write_state()
child = None
tunnel_proc = None

def _handle_term(signum, frame):
    log_line(f"[RUNNER] Received signal {signum}, stopping workload...")
    if tunnel_proc and tunnel_proc.poll() is None:
        tunnel_proc.terminate()
    if child and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except Exception:
            child.kill()
    state["status"] = "STOPPED"
    state["exit_code"] = 0
    write_state()
    log_fp.close()
    sys.exit(0)

signal.signal(signal.SIGTERM, _handle_term)
signal.signal(signal.SIGINT, _handle_term)

def run_streaming(cmd, phase_label):
    global child
    log_line(f"[{phase_label}] $ {cmd}")
    child = subprocess.Popen(
        cmd,
        shell=True,
        cwd=workdir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    state["child_pid"] = child.pid
    write_state()
    assert child.stdout is not None
    for line in child.stdout:
        log_fp.write(line)
        log_fp.flush()
    return child.wait()

def start_tunnel_watcher():
    global tunnel_proc
    if not (kind == "SERVICE" and enable_tunnel and health_port):
        return
    cf = shutil.which("cloudflared")
    if cf and not is_mock:
        log_line(f"[TUNNEL] Starting cloudflared tunnel for 127.0.0.1:{health_port} ...")
        tunnel_proc = subprocess.Popen(
            [cf, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{health_port}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        url_re = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
        def _watch():
            assert tunnel_proc and tunnel_proc.stdout
            for line in tunnel_proc.stdout:
                m = url_re.search(line)
                if m:
                    state["public_url"] = m.group(0)
                    write_state()
                    log_line(f"[TUNNEL] Public URL ready: {state['public_url']}")
        threading.Thread(target=_watch, daemon=True).start()
    elif is_mock:
        time.sleep(0.5)
        state["public_url"] = f"http://127.0.0.1:{health_port}"
        write_state()
        log_line(f"[TUNNEL] Sandbox service endpoint exposed at {state['public_url']}")

try:
    if install_cmd:
        rc = run_streaming(install_cmd, "BUILD")
        if rc != 0:
            log_line(f"[BUILD] Dependency installation failed with exit code {rc}")
            state["status"] = "FAILED"
            state["exit_code"] = rc
            write_state()
            sys.exit(rc)

    state["status"] = "RUNNING"
    write_state()
    threading.Thread(target=start_tunnel_watcher, daemon=True).start()

    rc = run_streaming(start_cmd, "RUN")
    if tunnel_proc and tunnel_proc.poll() is None:
        tunnel_proc.terminate()
    state["exit_code"] = rc
    state["status"] = "SUCCEEDED" if rc == 0 else "FAILED"
    write_state()
    log_line(f"[RUNNER] Process exited with code {rc} -> status={state['status']}")
finally:
    log_fp.close()
"""


def deployment_to_out(session: Session, dep: Deployment) -> DeploymentOut:
    proj = session.get(Project, dep.project_id)
    rt = session.get(RuntimeRecord, dep.runtime_id)
    return DeploymentOut(
        id=dep.id,
        project_id=dep.project_id,
        project_name=proj.name if proj else dep.project_id,
        project_kind=proj.kind if proj else "JOB",
        runtime_id=dep.runtime_id,
        runtime_label=(rt.display_name or rt.resource_name) if rt else dep.runtime_id,
        status=dep.status,
        trigger_reason=dep.trigger_reason,
        pid=dep.pid,
        workdir=dep.workdir,
        log_path=dep.log_path,
        public_url=dep.public_url,
        health_status=dep.health_status,
        exit_code=dep.exit_code,
        error_message=dep.error_message,
        checkpoint_synced_at=dep.checkpoint_synced_at,
        started_at=dep.started_at,
        finished_at=dep.finished_at,
        updated_at=dep.updated_at,
    )


def _runtime_paths(provider_mode: str, runtime_resource: str, project_slug: str, dep_id: str) -> dict[str, str]:
    """Returns both Jupyter-relative paths (no leading /) and OS paths inside the runtime."""
    if provider_mode == "mock":
        rid = runtime_resource.split("/")[-1]
        from app.core.config import get_settings

        root = f"{get_settings().mock_root_dir.rstrip('/')}/{rid}"
        return {
            "j_workdir": f"content/projects/{project_slug}",
            "os_workdir": f"{root}/content/projects/{project_slug}",
            "j_daemon": "tmp/colab_console/runner_daemon.py",
            "os_daemon": f"{root}/tmp/colab_console/runner_daemon.py",
            "j_cfg": f"tmp/colab_console/{dep_id}.cfg.json",
            "os_cfg": f"{root}/tmp/colab_console/{dep_id}.cfg.json",
            "j_log": f"tmp/colab_console/{dep_id}.log",
            "os_log": f"{root}/tmp/colab_console/{dep_id}.log",
            "os_status": f"{root}/tmp/colab_console/{dep_id}.status.json",
        }
    return {
        "j_workdir": f"content/projects/{project_slug}",
        "os_workdir": f"/content/projects/{project_slug}",
        "j_daemon": "tmp/colab_console/runner_daemon.py",
        "os_daemon": "/tmp/colab_console/runner_daemon.py",
        "j_cfg": f"tmp/colab_console/{dep_id}.cfg.json",
        "os_cfg": f"/tmp/colab_console/{dep_id}.cfg.json",
        "j_log": f"tmp/colab_console/{dep_id}.log",
        "os_log": f"/tmp/colab_console/{dep_id}.log",
        "os_status": f"/tmp/colab_console/{dep_id}.status.json",
    }


async def deploy_project(
    session: Session,
    project: Project,
    req: DeployRequestIn,
) -> Deployment:
    rt, reason = await select_or_provision_runtime(
        session=session,
        project=project,
        explicit_runtime_id=req.runtime_id,
        force_new=req.force_new_runtime,
    )

    dep = Deployment(
        project_id=project.id,
        runtime_id=rt.id,
        status="SYNCING",
        trigger_reason=f"{req.trigger_reason} ({reason})",
    )
    paths = _runtime_paths(rt.provider_mode, rt.resource_name, project.slug, dep.id)
    dep.workdir = paths["os_workdir"]
    dep.log_path = paths["j_log"]
    session.add(dep)
    session.commit()
    session.refresh(dep)

    await event_bus.publish_global(
        "deployment_updated",
        {
            "deployment_id": dep.id,
            "project_id": project.id,
            "runtime_id": rt.id,
            "status": dep.status,
        },
    )

    asyncio.create_task(_execute_deployment_pipeline(dep.id, req.restore_checkpoint))
    return dep


async def _execute_deployment_pipeline(deployment_id: str, restore_checkpoint: bool) -> None:
    vault = get_vault()
    with Session(get_engine()) as session:
        dep = session.get(Deployment, deployment_id)
        if not dep:
            return
        project = session.get(Project, dep.project_id)
        rt = session.get(RuntimeRecord, dep.runtime_id)
        if not project or not rt:
            return

        jupyter = registry.get_jupyter(rt.provider_mode)
        conn = build_runtime_connection(rt)
        paths = _runtime_paths(rt.provider_mode, rt.resource_name, project.slug, dep.id)

        try:
            await event_bus.publish_log_line(
                dep.id,
                f"[CONTROL] Scheduled on runtime {rt.display_name} ({rt.accelerator or 'CPU'}) -> {paths['os_workdir']}\n",
            )
            await jupyter.ensure_directory(conn, paths["j_workdir"])
            await jupyter.ensure_directory(conn, "tmp/colab_console")

            # 1. Code sync
            if project.source_type == "INLINE" and project.inline_script.strip():
                await jupyter.upload_file(
                    conn,
                    f"{paths['j_workdir']}/main.py",
                    project.inline_script.encode("utf-8"),
                )
                await event_bus.publish_log_line(dep.id, "[SYNC] Uploaded inline script -> main.py\n")
            elif project.source_type == "GIT" and project.repo_url.strip():
                repo_q = shlex.quote(project.repo_url.strip())
                branch_q = shlex.quote(project.branch.strip() or "main")
                wd_q = shlex.quote(paths["os_workdir"])
                git_code = (
                    "import os, subprocess, sys\n"
                    f"wd = {paths['os_workdir']!r}\n"
                    "if os.path.isdir(os.path.join(wd, '.git')):\n"
                    f"    cmd = f'git -C {wd_q} fetch origin && git -C {wd_q} checkout {branch_q} && git -C {wd_q} pull --ff-only origin {branch_q}'\n"
                    "else:\n"
                    f"    cmd = f'git clone --depth 1 -b {branch_q} {repo_q} {wd_q}'\n"
                    "r = subprocess.run(cmd, shell=True, capture_output=True, text=True)\n"
                    "print(r.stdout)\n"
                    "print(r.stderr, file=sys.stderr)\n"
                    "sys.exit(r.returncode)\n"
                )
                res = await jupyter.execute_python(conn, git_code, timeout_seconds=120.0)
                if res.stdout:
                    await event_bus.publish_log_line(dep.id, res.stdout)
                if res.exit_code != 0:
                    raise ColabAPIError(f"Git sync failed: {res.stderr or res.error_value}", status_code=500)
            else:
                await event_bus.publish_log_line(dep.id, "[SYNC] Using existing files in project workspace\n")

            # 2. Optional checkpoint restore
            if restore_checkpoint and project.checkpoint_dir and project.checkpoint_target_uri:
                restore_code = (
                    "import os, shutil\n"
                    f"src = {project.checkpoint_target_uri!r}\n"
                    f"dst = os.path.join({paths['os_workdir']!r}, {project.checkpoint_dir!r})\n"
                    "if os.path.isdir(src):\n"
                    "    shutil.copytree(src, dst, dirs_exist_ok=True)\n"
                    "    print('[CKPT] Restored checkpoint directory from', src)\n"
                    "else:\n"
                    "    print('[CKPT] Remote checkpoint path not present, starting fresh:', src)\n"
                )
                r_res = await jupyter.execute_python(conn, restore_code, timeout_seconds=60.0)
                if r_res.stdout:
                    await event_bus.publish_log_line(dep.id, r_res.stdout)

            # 3. Upload runner_daemon.py and single-use cfg JSON
            await jupyter.upload_file(conn, paths["j_daemon"], RUNNER_DAEMON_SCRIPT.encode("utf-8"))
            env_vars = vault.decrypt_json(project.enc_env_json) if project.enc_env_json else {}
            cfg_payload = {
                "deployment_id": dep.id,
                "workdir": paths["os_workdir"],
                "log_path": paths["os_log"],
                "status_path": paths["os_status"],
                "install_cmd": project.install_cmd,
                "start_cmd": project.start_cmd,
                "kind": project.kind,
                "health_port": project.health_port,
                "health_path": project.health_path,
                "enable_tunnel": project.enable_tunnel,
                "env_vars": env_vars,
            }
            await jupyter.upload_file(
                conn,
                paths["j_cfg"],
                json.dumps(cfg_payload, ensure_ascii=False).encode("utf-8"),
            )

            # 4. Launch detached runner_daemon
            dep.status = "BUILDING"
            dep.updated_at = utcnow()
            session.add(dep)
            session.commit()

            launch_code = (
                "import json, subprocess, sys\n"
                f"p = subprocess.Popen([sys.executable, {paths['os_daemon']!r}, {paths['os_cfg']!r}], "
                "start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "print(json.dumps({'pid': p.pid}))\n"
            )
            launch_res = await jupyter.execute_python(conn, launch_code, timeout_seconds=30.0)
            if launch_res.exit_code != 0:
                raise ColabAPIError(f"Failed to spawn runner daemon: {launch_res.stderr}", status_code=500)

            pid_info = json.loads(launch_res.stdout.strip().splitlines()[-1])
            dep.pid = int(pid_info["pid"])
            dep.status = "RUNNING"
            dep.updated_at = utcnow()
            session.add(dep)
            session.commit()

            await event_bus.publish_global(
                "deployment_updated",
                {"deployment_id": dep.id, "status": dep.status, "pid": dep.pid},
            )
            await event_bus.publish_log_line(
                dep.id,
                f"[CONTROL] Workload started (runner PID={dep.pid}). Streaming logs...\n",
            )

            # Trigger an immediate telemetry probe & start background log tailing
            asyncio.create_task(_tail_deployment_logs(dep.id))
            await asyncio.sleep(0.8)
            await sample_runtime(session, rt)

        except Exception as exc:
            dep.status = "FAILED"
            dep.error_message = str(exc)
            dep.finished_at = utcnow()
            dep.updated_at = utcnow()
            session.add(dep)
            session.commit()
            await event_bus.publish_log_line(dep.id, f"[ERROR] Deployment failed: {exc}\n")
            await trigger_alert(
                session,
                rule_type="JOB_FAILED",
                severity="critical",
                title=f"部署启动失败: {project.name}",
                detail=str(exc),
                runtime_id=rt.id,
                deployment_id=dep.id,
            )
            await event_bus.publish_global(
                "deployment_updated",
                {"deployment_id": dep.id, "status": dep.status, "error": str(exc)},
            )


async def read_deployment_log_chunk(
    session: Session,
    dep: Deployment,
    offset: int = 0,
) -> tuple[str, int]:
    rt = session.get(RuntimeRecord, dep.runtime_id)
    if not rt or rt.status == "DELETED":
        return "", offset
    jupyter = registry.get_jupyter(rt.provider_mode)
    conn = build_runtime_connection(rt)
    try:
        status_code, _headers, stream = await jupyter.download_file_stream(
            conn,
            dep.log_path,
            range_header=f"bytes={offset}-" if offset > 0 else None,
        )
        chunks: list[bytes] = []
        async for b in stream:
            chunks.append(b)
        raw = b"".join(chunks)
        if status_code == 200 and offset > 0:
            raw = raw[offset:]
        return raw.decode("utf-8", errors="replace"), offset + len(raw)
    except ColabAPIError:
        return "", offset


async def _tail_deployment_logs(deployment_id: str) -> None:
    """Polls the runtime log file incrementally and broadcasts lines to SSE subscribers."""
    offset = 0
    idle_cycles = 0
    while idle_cycles < 1800:  # up to ~30 min active tailing
        with Session(get_engine()) as session:
            dep = session.get(Deployment, deployment_id)
            if not dep:
                return
            text, new_offset = await read_deployment_log_chunk(session, dep, offset)
            if text:
                offset = new_offset
                idle_cycles = 0
                for line in text.splitlines(keepends=True):
                    await event_bus.publish_log_line(deployment_id, line)
            else:
                idle_cycles += 1

            if dep.status in ("SUCCEEDED", "FAILED", "STOPPED", "LOST"):
                # Do one final drain then stop
                final_text, _ = await read_deployment_log_chunk(session, dep, offset)
                for line in final_text.splitlines(keepends=True):
                    await event_bus.publish_log_line(deployment_id, line)
                return
        await asyncio.sleep(1.0)


async def stop_deployment(session: Session, dep: Deployment) -> Deployment:
    rt = session.get(RuntimeRecord, dep.runtime_id)
    if rt and rt.status == "READY" and dep.pid:
        jupyter = registry.get_jupyter(rt.provider_mode)
        conn = build_runtime_connection(rt)
        kill_code = (
            "import os, signal\n"
            f"pid = {int(dep.pid)}\n"
            "try:\n"
            "    os.killpg(os.getpgid(pid), signal.SIGTERM)\n"
            "except Exception:\n"
            "    try:\n"
            "        os.kill(pid, signal.SIGTERM)\n"
            "    except Exception:\n"
            "        pass\n"
        )
        try:
            await jupyter.execute_python(conn, kill_code, timeout_seconds=10.0)
        except Exception:
            pass

    dep.status = "STOPPED"
    dep.health_status = "unknown"
    dep.finished_at = utcnow()
    dep.updated_at = utcnow()
    session.add(dep)
    session.commit()
    session.refresh(dep)

    await event_bus.publish_log_line(dep.id, "[CONTROL] Deployment stopped by user.\n")
    await event_bus.publish_global(
        "deployment_updated",
        {"deployment_id": dep.id, "status": dep.status},
    )
    return dep


async def sync_deployment_checkpoint(session: Session, dep: Deployment) -> dict[str, str]:
    project = session.get(Project, dep.project_id)
    rt = session.get(RuntimeRecord, dep.runtime_id)
    if not project or not rt or rt.status != "READY":
        raise ColabAPIError("Associated runtime is not ready for checkpoint sync.", status_code=400)
    if not project.checkpoint_dir:
        raise ColabAPIError("Project has no checkpoint_dir configured.", status_code=400)

    jupyter = registry.get_jupyter(rt.provider_mode)
    conn = build_runtime_connection(rt)
    target = project.checkpoint_target_uri or f"/tmp/colab_checkpoints/{project.slug}"
    if rt.provider_mode == "mock" and target.startswith("/content/"):
        from app.core.config import get_settings

        rid = rt.resource_name.split("/")[-1]
        target = f"{get_settings().mock_root_dir.rstrip('/')}/{rid}/{target.lstrip('/')}"

    sync_code = (
        "import os, shutil, subprocess\n"
        f"src = os.path.join({dep.workdir!r}, {project.checkpoint_dir!r})\n"
        f"dst = {target!r}\n"
        "if not os.path.exists(src):\n"
        "    raise FileNotFoundError(f'Checkpoint dir not found: {src}')\n"
        "if dst.startswith('s3://') or dst.startswith('gs://'):\n"
        "    tool = 'aws s3 sync' if dst.startswith('s3://') else 'gsutil -m rsync -r'\n"
        "    subprocess.check_call(f'{tool} {src} {dst}', shell=True)\n"
        "else:\n"
        "    os.makedirs(dst, exist_ok=True)\n"
        "    shutil.copytree(src, dst, dirs_exist_ok=True)\n"
        "print(f'Synced {src} -> {dst}')\n"
    )
    res = await jupyter.execute_python(conn, sync_code, timeout_seconds=120.0)
    if res.exit_code != 0:
        raise ColabAPIError(f"Checkpoint sync failed: {res.stderr or res.stdout}", status_code=500)

    dep.checkpoint_synced_at = utcnow()
    dep.updated_at = utcnow()
    session.add(dep)
    session.commit()
    await event_bus.publish_log_line(dep.id, f"[CKPT] {res.stdout.strip()}\n")
    return {"message": res.stdout.strip(), "target": target}
