import asyncio
import contextlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Optional
from urllib.parse import urlparse
import weakref

from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.crypto import get_vault
from app.core.db import get_engine
from app.core.events import event_bus, spawn_background_task
from app.models.entities import Deployment, Project, RuntimeRecord, utcnow
from app.models.schemas import DeploymentOut, DeployRequestIn
from app.providers.base import ColabAPIError, RuntimeConnection
from app.providers.registry import registry
from app.services import notebook_runner
from app.services.alert_service import trigger_alert
from app.services.monitor import (
    build_runtime_connection,
    run_with_runtime_proxy_retry,
    sample_runtime,
    sanitize_public_url,
)
from app.services.scheduler import select_or_provision_runtime
from app.services.token_refresher import refresh_single_runtime_token

NOTEBOOK_RUNNER_SCRIPT = Path(notebook_runner.__file__).read_text(encoding="utf-8")

_SCP_GIT_URL_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[A-Za-z0-9._/@~+-]+$")
_GIT_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
_CLOUD_BUCKET_URI_RE = re.compile(r"^(s3|gs)://[A-Za-z0-9][A-Za-z0-9._-]{1,62}(/[^\x00-\x1f\x7f]*)?$")

_DEPLOY_SCHEDULE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_ACTIVE_LOG_TAILERS: set[str] = set()
_LOG_TAIL_OFFSETS: dict[str, int] = {}
_MAX_LOG_CHUNK_BYTES = 512 * 1024  # 512 KiB cap per log chunk read
_MAX_200_FALLBACK_READ_BYTES = 16 * 1024 * 1024  # 16 MiB cap when upstream ignores Range


def _get_deploy_schedule_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _DEPLOY_SCHEDULE_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _DEPLOY_SCHEDULE_LOCKS[loop] = lock
    return lock


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_git_repo_url(repo_url: str) -> str:
    clean = repo_url.strip()
    if not clean or clean.startswith("-") or _has_control_chars(clean) or any(ch.isspace() for ch in clean):
        raise ColabAPIError(
            "Invalid Git repository URL.",
            status_code=400,
            reason="INVALID_GIT_URL",
        )
    if _SCP_GIT_URL_RE.match(clean):
        return clean
    parsed = urlparse(clean)
    if parsed.scheme in ("https", "http", "ssh") and parsed.netloc:
        return clean
    raise ColabAPIError(
        "Invalid Git repository URL. Only https://, http://, ssh://, or git@host:path URLs are allowed.",
        status_code=400,
        reason="INVALID_GIT_URL",
    )


def validate_git_branch(branch: str) -> str:
    clean = (branch or "main").strip() or "main"
    if (
        clean.startswith("-")
        or clean.startswith("/")
        or clean.endswith("/")
        or ".." in clean
        or "@{" in clean
        or _has_control_chars(clean)
        or not _GIT_BRANCH_RE.match(clean)
    ):
        raise ColabAPIError(
            "Invalid Git branch name.",
            status_code=400,
            reason="INVALID_GIT_BRANCH",
        )
    return clean


def validate_health_port(health_port: Optional[int]) -> Optional[int]:
    if health_port is None:
        return None
    try:
        port = int(health_port)
    except (TypeError, ValueError) as exc:
        raise ColabAPIError("Invalid health_port.", status_code=400, reason="INVALID_HEALTH_PORT") from exc
    if not (1 <= port <= 65535):
        raise ColabAPIError(
            "health_port must be between 1 and 65535.",
            status_code=400,
            reason="INVALID_HEALTH_PORT",
        )
    return port


def validate_health_path(health_path: Optional[str]) -> str:
    clean = (health_path or "/health").strip() or "/health"
    if (
        not clean.startswith("/")
        or clean.startswith("//")
        or "\\" in clean
        or _has_control_chars(clean)
        or any(ch.isspace() for ch in clean)
    ):
        raise ColabAPIError(
            "health_path must start with '/' (not '//') and contain no whitespace or control characters.",
            status_code=400,
            reason="INVALID_HEALTH_PATH",
        )
    return clean


def validate_checkpoint_dir(checkpoint_dir: Optional[str]) -> str:
    clean = (checkpoint_dir or "").strip()
    if not clean:
        return ""
    if (
        clean.startswith("/")
        or clean.startswith("\\")
        or "\\" in clean
        or ":" in clean
        or _has_control_chars(clean)
    ):
        raise ColabAPIError(
            "checkpoint_dir must be a safe relative subdirectory inside the project workspace.",
            status_code=400,
            reason="INVALID_CHECKPOINT_DIR",
        )
    parts = PurePosixPath(clean).parts
    if not parts or any(p in ("..", "/", "") for p in parts) or parts == (".",):
        raise ColabAPIError(
            "checkpoint_dir must not contain path traversal segments ('..').",
            status_code=400,
            reason="INVALID_CHECKPOINT_DIR",
        )
    return PurePosixPath(*parts).as_posix()


def validate_checkpoint_target_uri(target_uri: Optional[str]) -> str:
    clean = (target_uri or "").strip()
    if not clean:
        return ""
    if clean.startswith("-") or _has_control_chars(clean):
        raise ColabAPIError(
            "Invalid checkpoint_target_uri.",
            status_code=400,
            reason="INVALID_CHECKPOINT_TARGET",
        )
    if clean.startswith(("s3://", "gs://")):
        if not _CLOUD_BUCKET_URI_RE.match(clean) or ".." in PurePosixPath(urlparse(clean).path).parts:
            raise ColabAPIError(
                "Invalid cloud checkpoint URI (expected s3://bucket/path or gs://bucket/path).",
                status_code=400,
                reason="INVALID_CHECKPOINT_TARGET",
            )
        return clean
    if clean.startswith(("/content/", "/tmp/colab_checkpoints/")):
        parts = PurePosixPath(clean).parts
        if ".." in parts:
            raise ColabAPIError(
                "checkpoint_target_uri must not contain path traversal segments ('..').",
                status_code=400,
                reason="INVALID_CHECKPOINT_TARGET",
            )
        if parts[:2] == ("/", "content") and len(parts) < 3:
            raise ColabAPIError(
                "checkpoint_target_uri under /content/ must include a subdirectory name.",
                status_code=400,
                reason="INVALID_CHECKPOINT_TARGET",
            )
        if parts[:3] == ("/", "tmp", "colab_checkpoints") and len(parts) < 4:
            raise ColabAPIError(
                "checkpoint_target_uri under /tmp/colab_checkpoints/ must include a subdirectory name.",
                status_code=400,
                reason="INVALID_CHECKPOINT_TARGET",
            )
        return PurePosixPath(*parts).as_posix()
    raise ColabAPIError(
        "Invalid checkpoint_target_uri. Allowed prefixes: s3://, gs://, /content/, or /tmp/colab_checkpoints/.",
        status_code=400,
        reason="INVALID_CHECKPOINT_TARGET",
    )


def _resolve_checkpoint_target(
    target_uri: str,
    provider_mode: str,
    runtime_resource: str,
    project_slug: str,
) -> str:
    raw = target_uri.strip() or f"/tmp/colab_checkpoints/{project_slug}"
    validated = validate_checkpoint_target_uri(raw)
    if validated.startswith(("s3://", "gs://")) or provider_mode != "mock":
        return validated

    mock_root = Path(get_settings().mock_root_dir).resolve()
    rid = runtime_resource.split("/")[-1]
    if validated.startswith("/content/"):
        rel = validated.lstrip("/")
        resolved = (mock_root / rid / rel).resolve()
    else:
        rel = validated.removeprefix("/tmp/colab_checkpoints/").lstrip("/")
        resolved = (mock_root / "_checkpoints" / rel).resolve()

    if resolved != mock_root and mock_root not in resolved.parents:
        raise ColabAPIError(
            "Resolved mock checkpoint path escapes sandbox root.",
            status_code=400,
            reason="INVALID_CHECKPOINT_TARGET",
        )
    return str(resolved)


def _validate_sparse_checkout_path(rel_path: str) -> str:
    clean = (rel_path or "").strip()
    if (
        not clean
        or clean.startswith(("-", "/", "\\"))
        or "\\" in clean
        or _has_control_chars(clean)
    ):
        raise ColabAPIError("Invalid sparse checkout path.", status_code=400, reason="INVALID_SPARSE_PATH")
    parts = PurePosixPath(clean).parts
    if not parts or any(seg in ("..", "/", "") for seg in parts) or parts == (".",):
        raise ColabAPIError("Sparse checkout path must not traverse directories.", status_code=400, reason="INVALID_SPARSE_PATH")
    return PurePosixPath(*parts).as_posix()


def _build_git_sync_script(
    workdir: str,
    repo_url: str,
    branch: str,
    sparse_paths: Optional[list[str]] = None,
) -> str:
    safe_repo = validate_git_repo_url(repo_url)
    safe_branch = validate_git_branch(branch)
    safe_sparse = [_validate_sparse_checkout_path(p) for p in (sparse_paths or []) if (p or "").strip()]
    cfg_json = json.dumps(
        {"wd": workdir, "repo": safe_repo, "branch": safe_branch, "sparse": safe_sparse}
    )
    return (
        "import json, os, shutil, subprocess, sys, tempfile\n"
        f"cfg = json.loads({cfg_json!r})\n"
        "wd = cfg['wd']\n"
        "repo = cfg['repo']\n"
        "branch = cfg['branch']\n"
        "sparse = cfg['sparse']\n"
        "def _run(args, check=True):\n"
        "    r = subprocess.run(args, shell=False, capture_output=True, text=True)\n"
        "    if r.stdout:\n"
        "        print(r.stdout, end='')\n"
        "    if r.stderr:\n"
        "        print(r.stderr, end='', file=sys.stderr)\n"
        "    if check and r.returncode != 0:\n"
        "        sys.exit(r.returncode)\n"
        "    return r.returncode\n"
        "def _merge_dir(src_dir, dst_dir):\n"
        "    os.makedirs(dst_dir, exist_ok=True)\n"
        "    for entry in os.listdir(src_dir):\n"
        "        src = os.path.join(src_dir, entry)\n"
        "        dst = os.path.join(dst_dir, entry)\n"
        "        if not os.path.lexists(dst):\n"
        "            shutil.move(src, dst)\n"
        "        elif os.path.isdir(src) and not os.path.islink(src) and os.path.isdir(dst) and not os.path.islink(dst):\n"
        "            _merge_dir(src, dst)\n"
        "        elif not (os.path.isdir(dst) and not os.path.islink(dst)):\n"
        "            os.unlink(dst)\n"
        "            shutil.move(src, dst)\n"
        "if os.path.isdir(os.path.join(wd, '.git')):\n"
        "    if sparse:\n"
        "        _run(['git', '-C', wd, 'sparse-checkout', 'add', '--', *sparse], check=False)\n"
        "    _run(['git', '-C', wd, 'fetch', 'origin'])\n"
        "    _run(['git', '-C', wd, 'checkout', branch])\n"
        "    _run(['git', '-C', wd, 'pull', '--ff-only', 'origin', '--', branch])\n"
        "elif not sparse and (not os.path.exists(wd) or (os.path.isdir(wd) and not os.listdir(wd))):\n"
        "    _run(['git', 'clone', '--depth', '1', '--branch', branch, '--', repo, wd])\n"
        "else:\n"
        "    parent_dir = os.path.dirname(os.path.abspath(wd)) or '.'\n"
        "    os.makedirs(parent_dir, exist_ok=True)\n"
        "    stage = tempfile.mkdtemp(prefix='.git_sync_', dir=parent_dir)\n"
        "    clone_dir = os.path.join(stage, 'repo')\n"
        "    try:\n"
        "        cloned_sparse = False\n"
        "        if sparse:\n"
        "            rc = _run(['git', 'clone', '--depth', '1', '--filter=blob:none', '--no-checkout', '--branch', branch, '--', repo, clone_dir], check=False)\n"
        "            if rc == 0:\n"
        "                rc2 = _run(['git', '-C', clone_dir, 'sparse-checkout', 'set', '--no-cone', '--', *sparse], check=False)\n"
        "                if rc2 == 0 and _run(['git', '-C', clone_dir, 'checkout', branch], check=False) == 0:\n"
        "                    cloned_sparse = True\n"
        "            if not cloned_sparse and os.path.exists(clone_dir):\n"
        "                shutil.rmtree(clone_dir, ignore_errors=True)\n"
        "        if not cloned_sparse:\n"
        "            _run(['git', 'clone', '--depth', '1', '--branch', branch, '--', repo, clone_dir])\n"
        "        if os.path.isdir(clone_dir):\n"
        "            _merge_dir(clone_dir, wd)\n"
        "    finally:\n"
        "        shutil.rmtree(stage, ignore_errors=True)\n"
    )


def _build_checkpoint_restore_script(workdir: str, checkpoint_dir: str, target_uri: str) -> str:
    safe_dir = validate_checkpoint_dir(checkpoint_dir)
    cfg_json = json.dumps({"wd": workdir, "ckpt_dir": safe_dir, "src": target_uri})
    return (
        "import json, os, shutil, subprocess\n"
        f"cfg = json.loads({cfg_json!r})\n"
        "wd_real = os.path.realpath(cfg['wd'])\n"
        "dst = os.path.realpath(os.path.join(wd_real, cfg['ckpt_dir']))\n"
        "if os.path.commonpath([wd_real, dst]) != wd_real:\n"
        "    raise ValueError('Checkpoint directory escapes project workspace')\n"
        "src = cfg['src']\n"
        "if src.startswith('s3://'):\n"
        "    os.makedirs(dst, exist_ok=True)\n"
        "    subprocess.check_call(['aws', 's3', 'sync', src, dst], shell=False)\n"
        "    print('[CKPT] Restored checkpoint directory from', src)\n"
        "elif src.startswith('gs://'):\n"
        "    os.makedirs(dst, exist_ok=True)\n"
        "    subprocess.check_call(['gsutil', '-m', 'rsync', '-r', src, dst], shell=False)\n"
        "    print('[CKPT] Restored checkpoint directory from', src)\n"
        "elif os.path.isdir(src):\n"
        "    shutil.copytree(src, dst, dirs_exist_ok=True)\n"
        "    print('[CKPT] Restored checkpoint directory from', src)\n"
        "else:\n"
        "    print('[CKPT] Remote checkpoint path not present, starting fresh:', src)\n"
    )


def _build_checkpoint_sync_script(workdir: str, checkpoint_dir: str, target_uri: str) -> str:
    safe_dir = validate_checkpoint_dir(checkpoint_dir)
    cfg_json = json.dumps({"wd": workdir, "ckpt_dir": safe_dir, "dst": target_uri})
    return (
        "import json, os, shutil, subprocess\n"
        f"cfg = json.loads({cfg_json!r})\n"
        "wd_real = os.path.realpath(cfg['wd'])\n"
        "src = os.path.realpath(os.path.join(wd_real, cfg['ckpt_dir']))\n"
        "if os.path.commonpath([wd_real, src]) != wd_real:\n"
        "    raise ValueError('Checkpoint directory escapes project workspace')\n"
        "if not os.path.exists(src):\n"
        "    raise FileNotFoundError(f'Checkpoint dir not found: {src}')\n"
        "dst = cfg['dst']\n"
        "if dst.startswith('s3://'):\n"
        "    subprocess.check_call(['aws', 's3', 'sync', src, dst], shell=False)\n"
        "elif dst.startswith('gs://'):\n"
        "    subprocess.check_call(['gsutil', '-m', 'rsync', '-r', src, dst], shell=False)\n"
        "else:\n"
        "    os.makedirs(dst, exist_ok=True)\n"
        "    shutil.copytree(src, dst, dirs_exist_ok=True)\n"
        "print(f'Synced {src} -> {dst}')\n"
    )

# Injected into the Colab runtime to run JOB / SERVICE workloads detached from the Jupyter kernel
RUNNER_DAEMON_SCRIPT = r"""#!/usr/bin/env python3
import datetime, hashlib, json, os, platform, re, shutil, signal, socket, subprocess, sys, threading, time, urllib.request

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
env["COLAB_NOTEBOOK_RUNNER"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "notebook_runner.py")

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
state_lock = threading.Lock()
log_lock = threading.Lock()
tunnel_lock = threading.Lock()
run_started = threading.Event()
run_finished = threading.Event()

def _write_state_unlocked():
    snapshot = dict(state)
    tmp = f"{status_path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as sf:
        json.dump(snapshot, sf)
    os.replace(tmp, status_path)

def write_state(**updates):
    with state_lock:
        if updates:
            state.update(updates)
        _write_state_unlocked()

def has_public_url():
    with state_lock:
        return bool(state.get("public_url"))

def claim_public_url(pub):
    with state_lock:
        if state.get("public_url"):
            return False
        state["public_url"] = pub
        _write_state_unlocked()
        return True

log_fp = open(log_path, "a", encoding="utf-8", buffering=1)

def log_line(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
    with log_lock:
        if not log_fp.closed:
            log_fp.write(f"[{ts}] {msg}\n")
            log_fp.flush()

def _terminate_proc_group(proc, timeout=5):
    if not proc or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=timeout)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass

write_state()
child = None
tunnel_proc = None
stop_requested = False
stop_signal_num = 0

def _signal_proc_group(proc, sig):
    if not proc or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        try:
            proc.send_signal(sig)
        except OSError:
            pass

def _handle_term(signum, frame):
    global stop_requested, stop_signal_num
    # Lock-free & non-reentrant: never acquire state_lock/log_lock/tunnel_lock inside a signal handler.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    stop_signal_num = signum
    stop_requested = True
    _signal_proc_group(tunnel_proc, signal.SIGTERM)
    _signal_proc_group(child, signal.SIGTERM)

def _stop_watchdog():
    while not stop_requested:
        time.sleep(0.15)
    with tunnel_lock:
        tp = tunnel_proc
    _terminate_proc_group(tp, timeout=2)
    _terminate_proc_group(child, timeout=5)

signal.signal(signal.SIGTERM, _handle_term)
signal.signal(signal.SIGINT, _handle_term)
threading.Thread(target=_stop_watchdog, daemon=True).start()

_TUNNEL_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
_CLOUDFLARED_VERSION = "2026.12.0"
_CLOUDFLARED_SHA256 = {
    "amd64": "55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef",
    "arm64": "113022beb797eb4bb1fa4a32f451aac7ea013dbfad1a55ee22b59c424bf2d373",
}
_CLOUDFLARED_MAX_BYTES = 128 * 1024 * 1024

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()

def run_streaming(cmd, phase_label):
    global child
    if stop_requested:
        return 0
    log_line(f"[{phase_label}] $ {cmd}")
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=workdir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    child = proc
    if phase_label == "RUN":
        run_started.set()
    write_state(child_pid=proc.pid)
    try:
        if stop_requested:
            _signal_proc_group(proc, signal.SIGTERM)
        assert proc.stdout is not None
        for line in proc.stdout:
            with log_lock:
                if not log_fp.closed:
                    log_fp.write(line)
                    log_fp.flush()
            if kind == "SERVICE" and enable_tunnel:
                m = _TUNNEL_URL_RE.search(line)
                if m:
                    pub = m.group(0)
                    if claim_public_url(pub):
                        log_line(f"[TUNNEL] Captured public URL from workload output: {pub}")
            if stop_requested:
                break
        return proc.wait()
    finally:
        if phase_label == "RUN":
            run_finished.set()
        if child is proc:
            child = None

def _detect_cloudflared_arch():
    mach = platform.machine().lower()
    if mach in ("x86_64", "amd64"):
        return "amd64"
    if mach in ("aarch64", "arm64"):
        return "arm64"
    return None

def _ensure_cloudflared():
    cf = shutil.which("cloudflared")
    if cf:
        return cf
    arch = _detect_cloudflared_arch()
    if not arch:
        log_line(f"[TUNNEL] Unsupported CPU architecture for automatic cloudflared download: {platform.machine()}")
        return None
    expected_sha = _CLOUDFLARED_SHA256[arch]
    local_cf = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        f"cloudflared-{_CLOUDFLARED_VERSION}-linux-{arch}",
    )
    if os.path.isfile(local_cf) and os.access(local_cf, os.X_OK):
        try:
            if _sha256_file(local_cf) == expected_sha:
                return local_cf
            log_line("[TUNNEL] Cached cloudflared binary failed checksum; re-downloading...")
        except OSError:
            pass
    url = f"https://github.com/cloudflare/cloudflared/releases/download/{_CLOUDFLARED_VERSION}/cloudflared-linux-{arch}"
    tmp_cf = f"{local_cf}.{os.getpid()}.{threading.get_ident()}.tmp"
    replaced = False
    try:
        log_line(f"[TUNNEL] cloudflared not found on PATH; downloading pinned release {_CLOUDFLARED_VERSION} ({arch})...")
        req = urllib.request.Request(url, headers={"User-Agent": "colab-console-runner"})
        h = hashlib.sha256()
        total = 0
        with urllib.request.urlopen(req, timeout=30) as resp, open(tmp_cf, "wb") as out_fp:
            while True:
                if stop_requested or run_finished.is_set():
                    return None
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _CLOUDFLARED_MAX_BYTES:
                    raise ValueError("cloudflared download exceeded maximum allowed size")
                h.update(chunk)
                out_fp.write(chunk)
        actual_sha = h.hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"cloudflared SHA-256 mismatch (expected {expected_sha}, got {actual_sha})")
        os.chmod(tmp_cf, 0o755)
        os.replace(tmp_cf, local_cf)
        replaced = True
        log_line(f"[TUNNEL] cloudflared {_CLOUDFLARED_VERSION} verified and installed at {local_cf}")
        return local_cf
    except Exception as exc:
        log_line(f"[TUNNEL] Failed to download/verify cloudflared automatically: {exc}")
        return None
    finally:
        if not replaced and os.path.exists(tmp_cf):
            try:
                os.remove(tmp_cf)
            except OSError:
                pass

def _wait_for_local_port(port):
    while not stop_requested and not run_finished.is_set() and not run_started.is_set():
        time.sleep(0.05)
    while not stop_requested and not run_finished.is_set():
        cur = child
        if cur is not None and cur.poll() is not None:
            return False
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        try:
            if s.connect_ex(("127.0.0.1", int(port))) == 0:
                return True
        except OSError:
            pass
        finally:
            s.close()
        time.sleep(1.0)
    return False

def start_tunnel_watcher():
    global tunnel_proc
    if not (kind == "SERVICE" and enable_tunnel and health_port):
        return
    if not is_mock:
        log_line(f"[TUNNEL] Waiting for local service on 127.0.0.1:{health_port} ...")
        if not _wait_for_local_port(health_port) or stop_requested or run_finished.is_set():
            return
        if has_public_url():
            return
        cf = _ensure_cloudflared()
        if not cf:
            return
        with tunnel_lock:
            if stop_requested or run_finished.is_set() or has_public_url():
                return
            log_line(f"[TUNNEL] Starting cloudflared tunnel for 127.0.0.1:{health_port} ...")
            proc = subprocess.Popen(
                [cf, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{health_port}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            tunnel_proc = proc
        def _watch(tproc):
            assert tproc.stdout is not None
            for line in tproc.stdout:
                m = _TUNNEL_URL_RE.search(line)
                if m:
                    pub = m.group(0)
                    write_state(public_url=pub)
                    log_line(f"[TUNNEL] Public URL ready: {pub}")
        threading.Thread(target=_watch, args=(proc,), daemon=True).start()
    elif is_mock:
        time.sleep(0.5)
        if stop_requested or run_finished.is_set():
            return
        pub = f"http://127.0.0.1:{health_port}"
        if claim_public_url(pub):
            log_line(f"[TUNNEL] Sandbox service endpoint exposed at {pub}")

try:
    if install_cmd:
        rc = run_streaming(install_cmd, "BUILD")
        if stop_requested:
            with tunnel_lock:
                tp = tunnel_proc
            _terminate_proc_group(tp, timeout=2)
            _terminate_proc_group(child, timeout=5)
            log_line(f"[RUNNER] Received signal {stop_signal_num}, stopping workload...")
            write_state(status="STOPPED", exit_code=0)
            sys.exit(0)
        if rc != 0:
            log_line(f"[BUILD] Dependency installation failed with exit code {rc}")
            write_state(status="FAILED", exit_code=rc)
            sys.exit(rc)

    if stop_requested:
        with tunnel_lock:
            tp = tunnel_proc
        _terminate_proc_group(tp, timeout=2)
        _terminate_proc_group(child, timeout=5)
        log_line(f"[RUNNER] Received signal {stop_signal_num}, stopping workload...")
        write_state(status="STOPPED", exit_code=0)
        sys.exit(0)

    write_state(status="RUNNING")
    threading.Thread(target=start_tunnel_watcher, daemon=True).start()

    rc = run_streaming(start_cmd, "RUN")
    run_finished.set()
    with tunnel_lock:
        tp = tunnel_proc
    _terminate_proc_group(tp, timeout=2)
    if stop_requested:
        _terminate_proc_group(child, timeout=5)
        log_line(f"[RUNNER] Received signal {stop_signal_num}, stopping workload...")
        write_state(status="STOPPED", exit_code=0)
        sys.exit(0)
    final_status = "SUCCEEDED" if rc == 0 else "FAILED"
    write_state(exit_code=rc, status=final_status)
    log_line(f"[RUNNER] Process exited with code {rc} -> status={final_status}")
finally:
    run_finished.set()
    with log_lock:
        if not log_fp.closed:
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
        public_url=sanitize_public_url(dep.public_url, rt.provider_mode if rt else "live"),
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
            "j_notebook_runner": "tmp/colab_console/notebook_runner.py",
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
        "j_notebook_runner": "tmp/colab_console/notebook_runner.py",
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
    if registry.mode == "mock" and not get_settings().allow_mock_local_exec:
        raise ColabAPIError(
            "Local workload deployment in mock mode is disabled. "
            "Set ALLOW_MOCK_LOCAL_EXEC=true only in trusted local development environments.",
            status_code=403,
            reason="MOCK_LOCAL_EXEC_DISABLED",
        )
    if project.source_type == "GIT" and project.repo_url.strip():
        validate_git_repo_url(project.repo_url)
        validate_git_branch(project.branch)
    if project.checkpoint_dir:
        validate_checkpoint_dir(project.checkpoint_dir)
    if project.checkpoint_target_uri:
        validate_checkpoint_target_uri(project.checkpoint_target_uri)
    validate_health_port(project.health_port)
    validate_health_path(project.health_path)

    lock_cm: contextlib.AbstractAsyncContextManager[object] = (
        contextlib.nullcontext() if req.runtime_id else _get_deploy_schedule_lock()
    )
    async with lock_cm:
        rt, reason = await select_or_provision_runtime(
            session=session,
            project=project,
            explicit_runtime_id=req.runtime_id,
            force_new=req.force_new_runtime,
        )
        if rt.provider_mode == "mock" and not get_settings().allow_mock_local_exec:
            raise ColabAPIError(
                "Local workload deployment in mock mode is disabled. "
                "Set ALLOW_MOCK_LOCAL_EXEC=true only in trusted local development environments.",
                status_code=403,
                reason="MOCK_LOCAL_EXEC_DISABLED",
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

    spawn_background_task(
        _execute_deployment_pipeline(dep.id, req.restore_checkpoint),
        name=f"deploy-{dep.id}",
    )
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
        paths = _runtime_paths(rt.provider_mode, rt.resource_name, project.slug, dep.id)

        try:
            await event_bus.publish_log_line(
                dep.id,
                f"[CONTROL] Scheduled on runtime {rt.display_name} ({rt.accelerator or 'CPU'}) -> {paths['os_workdir']}\n",
            )
            await run_with_runtime_proxy_retry(
                session, rt, lambda c: jupyter.ensure_directory(c, paths["j_workdir"])
            )
            await run_with_runtime_proxy_retry(
                session, rt, lambda c: jupyter.ensure_directory(c, "tmp/colab_console")
            )

            env_vars = vault.decrypt_json(project.enc_env_json) if project.enc_env_json else {}

            # 1. Code sync
            if project.source_type == "INLINE" and project.inline_script.strip():
                inline_bytes = project.inline_script.encode("utf-8")
                await run_with_runtime_proxy_retry(
                    session,
                    rt,
                    lambda c: jupyter.upload_file(c, f"{paths['j_workdir']}/main.py", inline_bytes),
                )
                await event_bus.publish_log_line(dep.id, "[SYNC] Uploaded inline script -> main.py\n")
            elif project.source_type == "GIT" and project.repo_url.strip():
                if rt.provider_mode == "mock" and env_vars.get("COLAB_RECIPE_ID"):
                    await event_bus.publish_log_line(
                        dep.id,
                        f"[SYNC] Sandbox mode: skipping remote git clone for recipe {env_vars.get('COLAB_RECIPE_ID')}\n",
                    )
                else:
                    sparse_paths: list[str] = []
                    nb_path = (env_vars.get("COLAB_NOTEBOOK_PATH") or "").strip()
                    if nb_path:
                        sparse_paths.append(nb_path)
                        raw_wfs = (env_vars.get("COLAB_WORKFLOW_FILES") or "").strip()
                        if raw_wfs:
                            try:
                                parsed_wfs = json.loads(raw_wfs)
                                if isinstance(parsed_wfs, list):
                                    sparse_paths.extend(str(w) for w in parsed_wfs if isinstance(w, str) and w.strip())
                            except json.JSONDecodeError:
                                pass
                    git_code = _build_git_sync_script(
                        paths["os_workdir"],
                        project.repo_url,
                        project.branch,
                        sparse_paths=sparse_paths or None,
                    )
                    res = await run_with_runtime_proxy_retry(
                        session, rt, lambda c: jupyter.execute_python(c, git_code, timeout_seconds=120.0)
                    )
                    if res.stdout:
                        await event_bus.publish_log_line(dep.id, res.stdout)
                    if res.exit_code != 0:
                        raise ColabAPIError(f"Git sync failed: {res.stderr or res.error_value}", status_code=500)
            else:
                await event_bus.publish_log_line(dep.id, "[SYNC] Using existing files in project workspace\n")

            # 2. Optional checkpoint restore
            if restore_checkpoint and project.checkpoint_dir and project.checkpoint_target_uri:
                restore_src = _resolve_checkpoint_target(
                    project.checkpoint_target_uri,
                    rt.provider_mode,
                    rt.resource_name,
                    project.slug,
                )
                restore_code = _build_checkpoint_restore_script(
                    paths["os_workdir"],
                    project.checkpoint_dir,
                    restore_src,
                )
                r_res = await run_with_runtime_proxy_retry(
                    session, rt, lambda c: jupyter.execute_python(c, restore_code, timeout_seconds=60.0)
                )
                if r_res.stdout:
                    await event_bus.publish_log_line(dep.id, r_res.stdout)
                if r_res.exit_code != 0:
                    raise ColabAPIError(
                        f"Checkpoint restore failed: {r_res.stderr or r_res.error_value}",
                        status_code=500,
                    )

            # 3. Upload runner_daemon.py, notebook_runner.py, and single-use cfg JSON
            daemon_bytes = RUNNER_DAEMON_SCRIPT.encode("utf-8")
            nb_runner_bytes = NOTEBOOK_RUNNER_SCRIPT.encode("utf-8")
            await run_with_runtime_proxy_retry(
                session, rt, lambda c: jupyter.upload_file(c, paths["j_daemon"], daemon_bytes)
            )
            await run_with_runtime_proxy_retry(
                session, rt, lambda c: jupyter.upload_file(c, paths["j_notebook_runner"], nb_runner_bytes)
            )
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
            cfg_bytes = json.dumps(cfg_payload, ensure_ascii=False).encode("utf-8")
            await run_with_runtime_proxy_retry(
                session,
                rt,
                lambda c: jupyter.upload_file(c, paths["j_cfg"], cfg_bytes),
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
            launch_res = await run_with_runtime_proxy_retry(
                session, rt, lambda c: jupyter.execute_python(c, launch_code, timeout_seconds=30.0)
            )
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

            # Trigger an immediate telemetry probe & start on-demand log tailing if viewers are listening
            if event_bus.has_log_subscribers(dep.id):
                ensure_log_tailer(dep.id, start_offset=0)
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


async def read_deployment_log_chunk_from_connection(
    provider_mode: str,
    conn: RuntimeConnection,
    log_path: str,
    offset: int = 0,
    max_bytes: int = _MAX_LOG_CHUNK_BYTES,
    *,
    raise_proxy_error: bool = False,
) -> tuple[str, int]:
    jupyter = registry.get_jupyter(provider_mode)
    try:
        range_hdr = f"bytes={offset}-{offset + max_bytes - 1}" if offset > 0 else f"bytes=-{max_bytes}"
        status_code, headers, stream = await jupyter.download_file_stream(
            conn,
            log_path,
            range_header=range_hdr,
        )
        async with contextlib.aclosing(stream):
            if status_code == 206:
                chunks: list[bytes] = []
                total_read = 0
                async for b in stream:
                    if total_read >= max_bytes:
                        break
                    take = b[: max_bytes - total_read]
                    chunks.append(take)
                    total_read += len(take)
                raw = b"".join(chunks)
                content_range = headers.get("content-range", "")
                # e.g. "bytes 1024-2047/2048"
                if "/" in content_range:
                    range_part = content_range.split(" ", 1)[-1].split("/", 1)[0]
                    if "-" in range_part:
                        try:
                            start_str, end_str = range_part.split("-", 1)
                            start_byte = int(start_str)
                            end_byte = int(end_str)
                            next_off = min(end_byte + 1, start_byte + len(raw))
                            return raw.decode("utf-8", errors="replace"), next_off
                        except ValueError:
                            pass
                return raw.decode("utf-8", errors="replace"), offset + len(raw)

            # Fallback if upstream ignored Range and returned full 200 OK
            if offset > 0:
                skipped = 0
                collected: list[bytes] = []
                collected_len = 0
                async for b in stream:
                    if not b:
                        continue
                    if skipped < offset:
                        need_skip = offset - skipped
                        if len(b) <= need_skip:
                            skipped += len(b)
                            continue
                        b = b[need_skip:]
                        skipped = offset
                    remaining = max_bytes - collected_len
                    if remaining <= 0:
                        break
                    take = b[:remaining]
                    collected.append(take)
                    collected_len += len(take)
                    if collected_len >= max_bytes:
                        break
                raw = b"".join(collected)
                return raw.decode("utf-8", errors="replace"), offset + len(raw)

            # offset == 0 on 200 OK: keep a rolling tail of the last max_bytes bytes
            tail = bytearray()
            total_streamed = 0
            async for b in stream:
                if not b:
                    continue
                total_streamed += len(b)
                if len(b) >= max_bytes:
                    tail = bytearray(b[-max_bytes:])
                else:
                    tail.extend(b)
                    if len(tail) > max_bytes:
                        del tail[: len(tail) - max_bytes]
                if total_streamed >= _MAX_200_FALLBACK_READ_BYTES:
                    break
            return bytes(tail).decode("utf-8", errors="replace"), total_streamed
    except ColabAPIError as exc:
        if exc.status_code == 416:
            return "", offset
        if raise_proxy_error and (
            exc.status_code in (401, 403)
            or (exc.status_code == 404 and exc.reason != "JUPYTER_NOT_FOUND")
        ):
            raise
        return "", offset


async def read_deployment_log_chunk(
    session: Session,
    dep: Deployment,
    offset: int = 0,
    max_bytes: int = _MAX_LOG_CHUNK_BYTES,
) -> tuple[str, int]:
    rt = session.get(RuntimeRecord, dep.runtime_id)
    if not rt or rt.status == "DELETED":
        return "", offset
    try:
        return await run_with_runtime_proxy_retry(
            session,
            rt,
            lambda c: read_deployment_log_chunk_from_connection(
                rt.provider_mode,
                c,
                dep.log_path,
                offset=offset,
                max_bytes=max_bytes,
                raise_proxy_error=True,
            ),
        )
    except ColabAPIError:
        return "", offset


def ensure_log_tailer(deployment_id: str, start_offset: int = 0) -> None:
    """Starts an on-demand log tailer only while active SSE subscribers exist."""
    if deployment_id in _ACTIVE_LOG_TAILERS:
        # Never fast-forward an already-running tailer's offset or existing viewers lose lines.
        return
    _LOG_TAIL_OFFSETS[deployment_id] = max(0, start_offset)
    _ACTIVE_LOG_TAILERS.add(deployment_id)
    spawn_background_task(_tail_deployment_logs(deployment_id), name=f"tail-{deployment_id}")


async def _tail_deployment_logs(deployment_id: str) -> None:
    """Polls the runtime log file incrementally ONLY while viewers are subscribed."""
    try:
        offset = _LOG_TAIL_OFFSETS.get(deployment_id, 0)
        idle_cycles = 0
        while idle_cycles < 1800 and event_bus.has_log_subscribers(deployment_id):
            with Session(get_engine()) as session:
                dep = session.get(Deployment, deployment_id)
                if not dep:
                    return
                rt = session.get(RuntimeRecord, dep.runtime_id)
                dep_status = dep.status
                log_path = dep.log_path
                conn_info = (
                    (rt.id, rt.provider_mode, build_runtime_connection(rt))
                    if (rt and rt.status != "DELETED")
                    else None
                )

            if conn_info is not None:
                rt_id, rt_mode, conn = conn_info
                try:
                    text, new_offset = await read_deployment_log_chunk_from_connection(
                        rt_mode, conn, log_path, offset, raise_proxy_error=True
                    )
                except ColabAPIError as exc:
                    new_conn: Optional[RuntimeConnection] = None
                    with Session(get_engine()) as refresh_session:
                        rt_ref = refresh_session.get(RuntimeRecord, rt_id)
                        if rt_ref and rt_ref.status != "DELETED":
                            rt_ref = await refresh_single_runtime_token(
                                refresh_session,
                                rt_ref,
                                registry.get_control(rt_ref.provider_mode),
                                rt_ref.provider_mode,
                                failed_proxy_token=conn.proxy_token,
                            )
                            if rt_ref.status == "READY":
                                new_conn = build_runtime_connection(rt_ref)
                    if new_conn is not None and (
                        exc.status_code != 404
                        or new_conn.proxy_token != conn.proxy_token
                        or new_conn.proxy_url != conn.proxy_url
                    ):
                        text, new_offset = await read_deployment_log_chunk_from_connection(
                            rt_mode, new_conn, log_path, offset
                        )
                        conn_info = (rt_id, rt_mode, new_conn)
                    else:
                        text, new_offset = "", offset
            else:
                text, new_offset = "", offset

            if text:
                offset = new_offset
                _LOG_TAIL_OFFSETS[deployment_id] = offset
                idle_cycles = 0
                for line in text.splitlines(keepends=True):
                    await event_bus.publish_log_line(deployment_id, line)
            else:
                idle_cycles += 1

            if dep_status in ("SUCCEEDED", "FAILED", "STOPPED", "LOST"):
                if conn_info is not None:
                    final_text, final_offset = await read_deployment_log_chunk_from_connection(
                        conn_info[1], conn_info[2], log_path, offset
                    )
                    if final_text:
                        _LOG_TAIL_OFFSETS[deployment_id] = final_offset
                        for line in final_text.splitlines(keepends=True):
                            await event_bus.publish_log_line(deployment_id, line)
                return
            await asyncio.sleep(1.0)
    finally:
        _ACTIVE_LOG_TAILERS.discard(deployment_id)
        _LOG_TAIL_OFFSETS.pop(deployment_id, None)


async def stop_deployment(session: Session, dep: Deployment) -> Deployment:
    rt = session.get(RuntimeRecord, dep.runtime_id)
    if rt and rt.status == "READY" and dep.pid:
        jupyter = registry.get_jupyter(rt.provider_mode)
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
            await run_with_runtime_proxy_retry(
                session, rt, lambda c: jupyter.execute_python(c, kill_code, timeout_seconds=10.0)
            )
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
    if rt.provider_mode == "mock" and not get_settings().allow_mock_local_exec:
        raise ColabAPIError(
            "Local checkpoint sync in mock mode is disabled. "
            "Set ALLOW_MOCK_LOCAL_EXEC=true only in trusted local development environments.",
            status_code=403,
            reason="MOCK_LOCAL_EXEC_DISABLED",
        )
    if not project.checkpoint_dir:
        raise ColabAPIError("Project has no checkpoint_dir configured.", status_code=400)

    jupyter = registry.get_jupyter(rt.provider_mode)
    target = _resolve_checkpoint_target(
        project.checkpoint_target_uri,
        rt.provider_mode,
        rt.resource_name,
        project.slug,
    )
    sync_code = _build_checkpoint_sync_script(dep.workdir, project.checkpoint_dir, target)
    res = await run_with_runtime_proxy_retry(
        session, rt, lambda c: jupyter.execute_python(c, sync_code, timeout_seconds=120.0)
    )
    if res.exit_code != 0:
        raise ColabAPIError(f"Checkpoint sync failed: {res.stderr or res.stdout}", status_code=500)

    dep.checkpoint_synced_at = utcnow()
    dep.updated_at = utcnow()
    session.add(dep)
    session.commit()
    await event_bus.publish_log_line(dep.id, f"[CKPT] {res.stdout.strip()}\n")
    return {"message": res.stdout.strip(), "target": target}
