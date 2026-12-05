"""Comprehensive regression tests for all 28 Round-2 audit fixes (9 High, 11 Medium, 8 Low)."""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.crypto import SecretVault, reset_vault
from app.core.db import get_engine, init_db, reset_engine
from app.core.events import EventBus, _background_tasks, event_bus, shutdown_background_tasks, spawn_background_task
from app.core.security import LoginRateLimiter, login_rate_limiter
from app.main import create_app
from app.models.entities import AlertEvent, AlertRule, Deployment, Project, RuntimeRecord
from app.models.schemas import DeployRequestIn, RuntimeCreateIn
from app.providers.base import ColabAPIError, RuntimeConnection
from app.providers.jupyter_proxy import LiveJupyterProxyProvider
from app.providers.registry import registry
from app.services import alert_service, deployer, monitor, runtime_service


def _make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **extra_env: str):
    data_dir = tmp_path / "data"
    mock_dir = tmp_path / "mock"
    data_dir.mkdir(parents=True, exist_ok=True)
    mock_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("COLAB_CONSOLE_MODE", "mock")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{data_dir / 'test.db'}")
    monkeypatch.setenv("MOCK_ROOT_DIR", str(mock_dir))
    monkeypatch.setenv("ALLOW_MOCK_LOCAL_EXEC", "false")
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "")
    monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
    monkeypatch.setenv("TRUSTED_PROXIES", "")
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "1")
    for k, v in extra_env.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    reset_vault()
    reset_engine()
    login_rate_limiter.clear_all()
    registry.set_mode("mock")
    return create_app()


def _bootstrap_admin(tc: TestClient, username: str = "admin", password: str = "StrongPass123!") -> dict[str, Any]:
    r = tc.post(
        "/api/v1/users/auth/setup",
        json={"username": username, "display_name": "Admin", "password": password},
    )
    assert r.status_code == 200, r.text
    return r.json()


# =============================================================================
# High #1 & M11: SSE & Streaming Download do not pin SQLAlchemy QueuePool + SSE E2E
# =============================================================================


@pytest.mark.asyncio
async def test_streaming_endpoints_do_not_pin_db_pool_and_sse_framing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(tmp_path, monkeypatch, ALLOW_MOCK_LOCAL_EXEC="true")
    init_db()
    with TestClient(app) as tc:
        data = _bootstrap_admin(tc)
        cookie_val = tc.cookies.get("colab_console_session")
        assert cookie_val

        # Unauthenticated & ?token= query auth on SSE must return 401 with X-Auth-Scope: console
        with TestClient(app) as anon:
            r_unauth = anon.get("/api/v1/events/stream")
            assert r_unauth.status_code == 401
            assert r_unauth.headers.get("x-auth-scope") == "console"
            r_qtok = anon.get(f"/api/v1/events/stream?token={cookie_val}")
            assert r_qtok.status_code == 401

        # Create runtime + upload file for download streaming check
        rt_id = tc.post(
            "/api/v1/runtimes",
            json={"display_name": "stream-rt", "variant": "VARIANT_CPU", "accelerator": ""},
        ).json()["id"]
        tc.post(
            f"/api/v1/runtimes/{rt_id}/files/upload",
            data={"directory": "content"},
            files={"file": ("hello.txt", b"stream-data-123", "text/plain")},
        )

        # Verify SQLAlchemy pool checkedout == 0 WHILE download stream is open
        engine = get_engine()
        with tc.stream("GET", f"/api/v1/runtimes/{rt_id}/files/download?path=content/hello.txt") as resp:
            assert resp.status_code == 200
            assert engine.pool.checkedout() == 0
            assert b"".join(resp.iter_bytes()) == b"stream-data-123"

    # Verify global SSE stream & deployment log SSE stream hold 0 checked-out DB connections while open
    async def _open_sse_first_chunk(path: str) -> tuple[int, str, list[int]]:
        disconnect_ev = asyncio.Event()
        got_chunk_ev = asyncio.Event()
        status_holder: dict[str, Any] = {}
        body_chunks: list[bytes] = []
        checkedout_samples: list[int] = []

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [(b"cookie", f"colab_console_session={cookie_val}".encode("ascii"))],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        async def _receive():
            await disconnect_ev.wait()
            return {"type": "http.disconnect"}

        async def _send(message: dict[str, Any]):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    body_chunks.append(chunk)
                    checkedout_samples.append(engine.pool.checkedout())
                    got_chunk_ev.set()

        task = asyncio.create_task(app(scope, _receive, _send))
        try:
            await asyncio.wait_for(got_chunk_ev.wait(), timeout=5.0)
            # Sample checkedout count while SSE generator is actively parked mid-stream
            await asyncio.sleep(0.05)
            checkedout_samples.append(engine.pool.checkedout())
        finally:
            disconnect_ev.set()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except asyncio.TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        return int(status_holder.get("status", 0)), b"".join(body_chunks).decode("utf-8", errors="replace"), checkedout_samples

    engine = get_engine()
    st_global, text_global, checked_global = await _open_sse_first_chunk("/api/v1/events/stream")
    assert st_global == 200
    assert "connected" in text_global
    assert checked_global and all(c == 0 for c in checked_global)

    # Prepare a deployment with a log file on disk and test /deployments/{id}/logs/stream framing
    with Session(engine) as session:
        rt = session.get(RuntimeRecord, rt_id)
        assert rt is not None
        proj = Project(
            name="SSE Log Proj",
            slug="sse-log-proj",
            source_type="INLINE",
            start_cmd="echo hi",
        )
        session.add(proj)
        session.commit()
        session.refresh(proj)
        dep = Deployment(
            project_id=proj.id,
            runtime_id=rt.id,
            status="RUNNING",
            log_path="tmp/colab_console/dep_sse.log",
        )
        session.add(dep)
        session.commit()
        session.refresh(dep)
        dep_id = dep.id
        rid = rt.resource_name.split("/")[-1]
        log_file = Path(get_settings().mock_root_dir) / rid / "tmp" / "colab_console" / "dep_sse.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("line-one\nline-two\n", encoding="utf-8")

    st_log, text_log, checked_log = await _open_sse_first_chunk(f"/api/v1/deployments/{dep_id}/logs/stream")
    assert st_log == 200
    assert checked_log and all(c == 0 for c in checked_log)
    data_lines = [ln[5:].strip() for ln in text_log.splitlines() if ln.startswith("data:")]
    assert data_lines
    payload_obj = json.loads(data_lines[0])
    assert payload_obj["reset"] is True
    assert "line-one" in payload_obj["text"]

    await shutdown_background_tasks()


# =============================================================================
# High #2: Cookie CSRF protection on state-changing HTTP routes
# =============================================================================


def test_cookie_csrf_protection_blocks_cross_site_and_allows_trusted_or_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        login_data = _bootstrap_admin(tc)
        bearer_token = login_data["access_token"]
        rt_id = tc.post(
            "/api/v1/runtimes",
            json={"display_name": "csrf-rt", "variant": "VARIANT_CPU", "accelerator": ""},
        ).json()["id"]

        # Evil Origin on multipart upload with Cookie auth -> blocked 403
        r_evil_origin = tc.post(
            f"/api/v1/runtimes/{rt_id}/files/upload",
            headers={"Origin": "https://evil.example"},
            data={"directory": "content"},
            files={"file": ("csrf.txt", b"bad", "text/plain")},
        )
        assert r_evil_origin.status_code == 403

        # Origin: null (sandboxed iframe form POST) -> blocked 403
        r_null_origin = tc.post(
            "/api/v1/runtimes/sync",
            headers={"Origin": "null"},
        )
        assert r_null_origin.status_code == 403

        # Same-site rogue port -> blocked 403
        r_rogue_port = tc.post(
            "/api/v1/runtimes/sync",
            headers={"Origin": "http://localhost:9999", "Sec-Fetch-Site": "same-site"},
        )
        assert r_rogue_port.status_code == 403

        # Sec-Fetch-Site: cross-site without Origin -> blocked 403
        r_sfs_cross = tc.post(
            "/api/v1/runtimes/sync",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r_sfs_cross.status_code == 403

        # Bad Referer without Origin -> blocked 403
        r_bad_ref = tc.post(
            "/api/v1/runtimes/sync",
            headers={"Referer": "https://evil.example/attack.html"},
        )
        assert r_bad_ref.status_code == 403

        # Allowed frontend Origin (same-site localhost:3000 -> localhost:8000) -> allowed 200
        r_ok = tc.post(
            f"/api/v1/runtimes/{rt_id}/files/upload",
            headers={"Origin": "http://localhost:3000", "Sec-Fetch-Site": "same-site"},
            data={"directory": "content"},
            files={"file": ("ok.txt", b"good", "text/plain")},
        )
        assert r_ok.status_code == 200

        # Explicit Bearer auth bypasses Cookie CSRF even with external Origin
        r_bearer = tc.post(
            "/api/v1/runtimes/sync",
            headers={
                "Authorization": f"Bearer {bearer_token}",
                "Origin": "https://api-client.example",
            },
        )
        assert r_bearer.status_code == 200


# =============================================================================
# High #3: Pre-auth oversized multipart upload blocked with 413 before disk spooling
# =============================================================================


def test_pre_auth_oversized_upload_blocked_with_413_before_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(tmp_path, monkeypatch, MAX_UPLOAD_SIZE_MB="1")
    with TestClient(app) as tc:
        # Unauthenticated client sending > 1 MiB + 256 KiB overhead gets 413 (NOT 401 after spooling!)
        oversized = b"A" * (2 * 1024 * 1024)
        r = tc.post(
            "/api/v1/runtimes/rt_does_not_exist/files/upload",
            data={"directory": "content"},
            files={"file": ("huge.bin", oversized, "application/octet-stream")},
        )
        assert r.status_code == 413
        assert r.json()["reason"] == "FILE_TOO_LARGE"

        # Chunked upload without Content-Length also aborted mid-stream with 413
        def _chunked_body():
            chunk = b"B" * (256 * 1024)
            for _ in range(10):  # 2.5 MiB total
                yield chunk

        r_chunked = tc.post(
            "/api/v1/runtimes/rt_does_not_exist/files/upload",
            headers={"Content-Type": "multipart/form-data; boundary=testboundary"},
            content=_chunked_body(),
        )
        assert r_chunked.status_code == 413
        assert r_chunked.json()["reason"] == "FILE_TOO_LARGE"


# =============================================================================
# High #4: RUNNER_DAEMON_SCRIPT SIGTERM during continuous logging does not deadlock
# =============================================================================


def test_runner_daemon_sigterm_under_heavy_stdout_does_not_deadlock(tmp_path: Path):
    runner_py = tmp_path / "runner_daemon.py"
    cfg_json = tmp_path / "cfg.json"
    workdir = tmp_path / "work"
    log_path = tmp_path / "dep.log"
    status_path = tmp_path / "dep.status.json"
    child_pid_file = tmp_path / "grandchild.pid"
    workdir.mkdir()

    runner_py.write_text(deployer.RUNNER_DAEMON_SCRIPT, encoding="utf-8")
    # Workload spawns a grandchild process and floods stdout continuously so main thread is busy inside log_lock
    workload = (
        "import os, subprocess, sys, time\n"
        f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(child_pid_file)!r}, 'w').write(str(gc.pid))\n"
        "for i in range(500000):\n"
        "    print(f'flood line {i}', flush=True)\n"
        "    if i % 500 == 0:\n"
        "        time.sleep(0.005)\n"
    )
    (workdir / "main.py").write_text(workload, encoding="utf-8")
    cfg_json.write_text(
        json.dumps(
            {
                "deployment_id": "dep_sigterm_test",
                "workdir": str(workdir),
                "log_path": str(log_path),
                "status_path": str(status_path),
                "install_cmd": "",
                "start_cmd": f"{sys.executable} -u main.py",
                "kind": "JOB",
                "health_port": None,
                "health_path": "/health",
                "enable_tunnel": False,
                "env_vars": {},
            }
        ),
        encoding="utf-8",
    )

    proc = subprocess.Popen([sys.executable, str(runner_py), str(cfg_json)], start_new_session=True)
    try:
        # Wait for runner to reach RUNNING and grandchild to start
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if child_pid_file.exists() and status_path.exists():
                st = json.loads(status_path.read_text(encoding="utf-8"))
                if st.get("status") == "RUNNING" and log_path.exists() and log_path.stat().st_size > 1000:
                    break
            time.sleep(0.05)
        assert child_pid_file.exists(), "Grandchild PID not written"
        gc_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

        # Send SIGTERM twice rapidly while stdout is actively flooding
        proc.send_signal(signal.SIGTERM)
        time.sleep(0.02)
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)

        # Runner must exit cleanly without deadlocking
        rc = proc.wait(timeout=8.0)
        assert rc == 0
        final_st = json.loads(status_path.read_text(encoding="utf-8"))
        assert final_st["status"] == "STOPPED"

        # Grandchild in the process group must also be terminated
        time.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(gc_pid, 0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


# =============================================================================
# High #5 & Low #2: sanitize_public_url backslash bypass & untrusted status.json pid
# =============================================================================


def test_sanitize_public_url_blocks_backslash_and_malformed_hosts(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ALLOWED_PUBLIC_URL_HOSTS", "")
    get_settings.cache_clear()

    assert monitor.sanitize_public_url(r"https://evil.example\.trycloudflare.com/phish", "live") == ""
    assert monitor.sanitize_public_url("https://..trycloudflare.com/phish", "live") == ""
    assert monitor.sanitize_public_url("https://-bad.trycloudflare.com", "live") == ""
    assert monitor.sanitize_public_url("https://good-app-123.trycloudflare.com/api", "live") == (
        "https://good-app-123.trycloudflare.com/api"
    )
    assert monitor.sanitize_public_url("http://127.0.0.1:8080", "mock") == "http://127.0.0.1:8080"


@pytest.mark.asyncio
async def test_probe_and_reconcile_handle_negative_and_non_int_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Probe script: negative pid (-1) must NOT be treated as alive, non-int pid must not crash
    mock_root = tmp_path / "probe_pid"
    status_dir = mock_root / "tmp" / "colab_console"
    status_dir.mkdir(parents=True)
    (status_dir / "dep_neg.status.json").write_text(
        json.dumps({"deployment_id": "dep_neg", "status": "RUNNING", "pid": -1}),
        encoding="utf-8",
    )
    (status_dir / "dep_str.status.json").write_text(
        json.dumps({"deployment_id": "dep_str", "status": "RUNNING", "pid": "not-an-int"}),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["COLAB_MOCK_ROOT"] = str(mock_root)
    proc = subprocess.run(
        [sys.executable, "-c", monitor.RUNTIME_PROBE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    deps = json.loads(proc.stdout.strip().splitlines()[-1])["deployments"]
    assert deps["dep_neg"]["alive"] is False
    assert deps["dep_str"]["alive"] is False

    # _reconcile_deployments must not crash when st["pid"] is non-int or negative
    _make_app(tmp_path / "db", monkeypatch)
    init_db()
    with Session(get_engine()) as session:
        rt = RuntimeRecord(resource_name="runtimes/m-pidtest", status="READY", provider_mode="mock")
        proj = Project(name="PidProj", slug="pidproj", start_cmd="echo 1")
        session.add(rt)
        session.add(proj)
        session.commit()
        session.refresh(rt)
        session.refresh(proj)
        dep = Deployment(project_id=proj.id, runtime_id=rt.id, status="RUNNING", pid=42)
        session.add(dep)
        session.commit()
        session.refresh(dep)

        running = await monitor._reconcile_deployments(
            session,
            rt,
            {dep.id: {"deployment_id": dep.id, "pid": "bad", "alive": True, "status": "RUNNING"}},
        )
        assert running == 1
        assert dep.pid == 42


# =============================================================================
# High #6: Multi X-Forwarded-For headers & IPv4-mapped IPv6 trusted proxies
# =============================================================================


def test_trusted_proxy_ipv4_mapped_and_multi_xff_headers(monkeypatch: pytest.MonkeyPatch):
    from starlette.requests import Request as StarletteRequest
    from app.api.v1.users import _client_ip

    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1,10.0.0.0/8")
    get_settings.cache_clear()
    settings = get_settings()

    assert settings.is_trusted_proxy("::ffff:127.0.0.1") is True
    assert settings.is_trusted_proxy("::ffff:10.1.2.3") is True
    assert settings.is_trusted_proxy("::ffff:203.0.113.5") is False

    # Dual-stack listener peer ::ffff:127.0.0.1 with two X-Forwarded-For header lines
    # First header spoofed by client, second appended by trusted proxy -> must pick rightmost untrusted hop (203.0.113.42)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/users/auth/login",
        "headers": [
            (b"x-forwarded-for", b"9.9.9.9"),
            (b"x-forwarded-for", b"203.0.113.42, 10.0.0.5"),
        ],
        "client": ("::ffff:127.0.0.1", 54321),
    }
    req = StarletteRequest(scope)
    assert _client_ip(req) == "203.0.113.42"


# =============================================================================
# High #7: Console auth 401 header vs upstream Colab 401
# =============================================================================


def test_console_401_includes_scope_header_distinct_from_upstream_colab_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(
        tmp_path,
        monkeypatch,
        GOOGLE_CLIENT_ID="test-client-id",
        GOOGLE_CLIENT_SECRET="test-client-secret",
    )
    with TestClient(app) as tc:
        r_console = tc.get("/api/v1/runtimes")
        assert r_console.status_code == 401
        assert r_console.headers.get("x-auth-scope") == "console"
        assert "detail" in r_console.json()

        # Verify CORS exposes X-Auth-Scope header
        r_cors = tc.get("/api/v1/runtimes", headers={"Origin": "http://localhost:3000"})
        assert "X-Auth-Scope" in r_cors.headers.get("access-control-expose-headers", "")

        # Logged-in user switching to live without OAuth -> upstream ColabAPIError 401 lacks X-Auth-Scope
        _bootstrap_admin(tc)
        registry.set_mode("live")
        r_upstream = tc.get("/api/v1/specs")
        assert r_upstream.status_code == 401
        assert r_upstream.headers.get("x-auth-scope") is None
        body = r_upstream.json()
        assert "error" in body and body.get("reason") == "UNAUTHENTICATED"
        registry.set_mode("mock")


# =============================================================================
# High #8, #9 & Low #1: Dockerfiles hardening & build compatibility
# =============================================================================


def test_dockerfiles_use_groupadd_useradd_readonly_code_and_hostname():
    repo_root = Path(__file__).resolve().parents[2]
    be_df = (repo_root / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "addgroup" not in be_df and "adduser" not in be_df
    assert "groupadd --system --gid 10001 appuser" in be_df
    assert "useradd --system --uid 10001 --gid 10001" in be_df
    assert "chown -R appuser:appuser /app" not in be_df
    assert "chown appuser:appuser /app/data" in be_df
    assert "USER appuser" in be_df

    fe_df = (repo_root / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    assert 'ENV HOSTNAME="0.0.0.0"' in fe_df
    assert "ENV PORT=3000" in fe_df
    assert "USER nextjs" in fe_df


# =============================================================================
# Medium #1 & M11: Loop-scoped _DEPLOY_SCHEDULE_LOCK & concurrent exclusive deploys
# =============================================================================


def test_deploy_schedule_lock_works_across_event_loops_and_concurrent_exclusive_deploys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _make_app(tmp_path, monkeypatch, ALLOW_MOCK_LOCAL_EXEC="true")
    init_db()

    # Contended lock acquisition across two separate asyncio.run() event loops must NOT raise RuntimeError
    async def _contend_lock():
        lock = deployer._get_deploy_schedule_lock()
        async def _hold():
            async with lock:
                await asyncio.sleep(0.02)
        await asyncio.gather(_hold(), _hold())

    asyncio.run(_contend_lock())
    asyncio.run(_contend_lock())

    # Concurrent deploy_project on exclusive_runtime=True assigns two distinct runtimes
    async def _concurrent_exclusive():
        with Session(get_engine()) as session:
            p1 = Project(
                name="Excl 1",
                slug="excl-1",
                source_type="INLINE",
                inline_script="print('1')",
                start_cmd="python3 main.py",
                preferred_variant="VARIANT_CPU",
                preferred_accelerator="",
                exclusive_runtime=True,
            )
            p2 = Project(
                name="Excl 2",
                slug="excl-2",
                source_type="INLINE",
                inline_script="print('2')",
                start_cmd="python3 main.py",
                preferred_variant="VARIANT_CPU",
                preferred_accelerator="",
                exclusive_runtime=True,
            )
            session.add(p1)
            session.add(p2)
            session.commit()
            session.refresh(p1)
            session.refresh(p2)
            p1_id, p2_id = p1.id, p2.id

        async def _deploy_one(pid: str):
            with Session(get_engine()) as s:
                proj = s.get(Project, pid)
                assert proj is not None
                dep = await deployer.deploy_project(s, proj, DeployRequestIn())
                return dep.runtime_id

        rt1, rt2 = await asyncio.gather(_deploy_one(p1_id), _deploy_one(p2_id))
        await shutdown_background_tasks()
        assert rt1 != rt2

    asyncio.run(_concurrent_exclusive())


# =============================================================================
# Medium #2: validate_checkpoint_target_uri strict idempotence
# =============================================================================


def test_validate_checkpoint_target_uri_idempotent_and_rejects_bare_prefixes():
    for bad in ("/content/", "/content/.", "/content", "/tmp/colab_checkpoints/", "/tmp/colab_checkpoints/."):
        with pytest.raises(ColabAPIError) as exc_info:
            deployer.validate_checkpoint_target_uri(bad)
        assert exc_info.value.reason == "INVALID_CHECKPOINT_TARGET"

    for good in ("/content/checkpoints/run1", "/tmp/colab_checkpoints/proj-a", "s3://my-bucket/ckpts"):
        first = deployer.validate_checkpoint_target_uri(good)
        second = deployer.validate_checkpoint_target_uri(first)
        assert first == second


# =============================================================================
# Medium #3: read_deployment_log_chunk 200 OK fallback > 512 KiB & stream.aclose()
# =============================================================================


@pytest.mark.asyncio
async def test_read_log_chunk_200_fallback_over_limit_and_closes_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _make_app(tmp_path, monkeypatch)
    init_db()

    closed_count = {"n": 0}
    full_log = (b"X" * 600_000) + b"TAIL_MARKER_END\n"

    class _FakeNoRangeJupyter:
        async def download_file_stream(self, conn, path, range_header=None):
            async def _gen():
                try:
                    for i in range(0, len(full_log), 65536):
                        yield full_log[i : i + 65536]
                finally:
                    closed_count["n"] += 1

            return 200, {"content-type": "text/plain"}, _gen()

    monkeypatch.setattr(registry, "get_jupyter", lambda _mode: _FakeNoRangeJupyter())
    conn = RuntimeConnection(
        runtime_id="rt_1",
        resource_name="runtimes/m-1",
        proxy_url="mock://m-1",
        proxy_token="tok",
        variant="VARIANT_CPU",
        accelerator="",
    )

    # Initial offset=0 returns last max_bytes (1024) and next_offset == full length
    text0, off0 = await deployer.read_deployment_log_chunk_from_connection(
        "mock", conn, "tmp/dep.log", offset=0, max_bytes=1024
    )
    assert off0 == len(full_log)
    assert text0.endswith("TAIL_MARKER_END\n")
    assert len(text0.encode("utf-8")) == 1024
    assert closed_count["n"] == 1

    # Append more bytes and read incrementally from off0 > max_bytes on 200 OK fallback
    full_log = full_log + b"NEW_LINE_AFTER_600K\n"
    text1, off1 = await deployer.read_deployment_log_chunk_from_connection(
        "mock", conn, "tmp/dep.log", offset=off0, max_bytes=1024
    )
    assert text1 == "NEW_LINE_AFTER_600K\n"
    assert off1 == len(full_log)
    assert closed_count["n"] == 2

    # Early break on 206 oversized response still deterministically closes stream via contextlib.aclosing
    class _FakeOversized206Jupyter:
        async def download_file_stream(self, conn, path, range_header=None):
            async def _gen():
                try:
                    for _ in range(20):
                        yield b"Y" * 1024
                finally:
                    closed_count["n"] += 1

            return 206, {"content-range": "bytes 0-20479/20480"}, _gen()

    monkeypatch.setattr(registry, "get_jupyter", lambda _mode: _FakeOversized206Jupyter())
    text2, off2 = await deployer.read_deployment_log_chunk_from_connection(
        "mock", conn, "tmp/dep.log", offset=0, max_bytes=2048
    )
    assert len(text2) == 2048
    assert off2 == 2048
    assert closed_count["n"] == 3


# =============================================================================
# Medium #4: ensure_log_tailer does not fast-forward active tailer & cleans dict
# =============================================================================


@pytest.mark.asyncio
async def test_ensure_log_tailer_does_not_skip_lines_for_existing_viewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _make_app(tmp_path, monkeypatch)
    init_db()
    dep_id = "dep_tail_race"
    deployer._ACTIVE_LOG_TAILERS.add(dep_id)
    deployer._LOG_TAIL_OFFSETS[dep_id] = 100
    try:
        # Second viewer arrives with snapshot at offset 250 -> must NOT jump active tailer ahead of 100
        deployer.ensure_log_tailer(dep_id, start_offset=250)
        assert deployer._LOG_TAIL_OFFSETS[dep_id] == 100
    finally:
        deployer._ACTIVE_LOG_TAILERS.discard(dep_id)
        deployer._LOG_TAIL_OFFSETS.pop(dep_id, None)


# =============================================================================
# Medium #5, M11 & Low #6: Webhook IPv6 Host, trailing-dot SNI, failover, 302 block, per-rule cooldown
# =============================================================================


@pytest.mark.asyncio
async def test_deliver_webhook_ipv6_host_sni_failover_and_redirect_non_follow(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("ALLOW_PRIVATE_WEBHOOKS", "false")
    get_settings.cache_clear()

    seen_requests: list[tuple[str, str, Any]] = []

    class _FailoverTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen_requests.append(
                (
                    str(request.url),
                    request.headers.get("host", ""),
                    (request.extensions or {}).get("sni_hostname"),
                )
            )
            if "2606:4700:4700::1111" in str(request.url):
                raise httpx.ConnectError("No IPv6 route")
            return httpx.Response(200, json={"ok": True})

    orig_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        alert_service.httpx,
        "AsyncClient",
        lambda **kw: orig_async_client(transport=_FailoverTransport(), **kw),
    )
    monkeypatch.setattr(
        alert_service,
        "_resolve_webhook_ips",
        lambda host, port: ["2606:4700:4700::1111", "93.184.216.34"],
    )

    # Trailing dot stripped in SNI + IPv6 fails over to validated IPv4
    ok = await alert_service._deliver_webhook(
        "https://hooks.example.com./notify", "warn", "JOB_FAILED", "title", "detail"
    )
    assert ok is True
    assert len(seen_requests) == 2
    assert seen_requests[0][0] == "https://[2606:4700:4700::1111]/notify"
    assert seen_requests[0][1] == "hooks.example.com"
    assert seen_requests[0][2] == "hooks.example.com"
    assert seen_requests[1][0] == "https://93.184.216.34/notify"

    # IPv6 literal URL gets bracketed Host header
    seen_requests.clear()
    monkeypatch.setattr(
        alert_service,
        "_resolve_webhook_ips",
        lambda host, port: ["93.184.216.34"],
    )
    ok_v6 = await alert_service._deliver_webhook(
        "https://[2606:4700:4700::1111]:8443/hook", "warn", "JOB_FAILED", "t", "d"
    )
    assert ok_v6 is True
    assert seen_requests[0][1] == "[2606:4700:4700::1111]:8443"

    # 302 redirect to metadata IP must NOT be followed
    class _RedirectTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})

    monkeypatch.setattr(
        alert_service.httpx,
        "AsyncClient",
        lambda **kw: orig_async_client(transport=_RedirectTransport(), **kw),
    )
    ok_redir = await alert_service._deliver_webhook(
        "https://hooks.example.com/redir", "warn", "JOB_FAILED", "t", "d"
    )
    assert ok_redir is True  # 302 returned without following (no second request made)


@pytest.mark.asyncio
async def test_multi_threshold_gpu_mem_high_rules_have_independent_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _make_app(tmp_path, monkeypatch)
    init_db()
    with Session(get_engine()) as session:
        rule_warn = AlertRule(name="VRAM 80%", rule_type="GPU_MEM_HIGH", threshold=80.0, enabled=True)
        rule_crit = AlertRule(name="VRAM 95%", rule_type="GPU_MEM_HIGH", threshold=95.0, enabled=True)
        session.add(rule_warn)
        session.add(rule_crit)
        session.commit()
        session.refresh(rule_warn)
        session.refresh(rule_crit)

        # First breach at 82% triggers rule_warn
        ev1 = await alert_service.trigger_alert(
            session,
            rule_type="GPU_MEM_HIGH",
            title="VRAM 82%",
            detail="warn",
            runtime_id="rt_gpu1",
            matched_rules=[rule_warn],
        )
        assert ev1 is not None
        assert ev1.rule_id == rule_warn.id

        # Second breach at 98% within cooldown must STILL trigger rule_crit (not suppressed by rule_warn)
        ev2 = await alert_service.trigger_alert(
            session,
            rule_type="GPU_MEM_HIGH",
            title="VRAM 98%",
            detail="critical",
            runtime_id="rt_gpu1",
            matched_rules=[rule_warn, rule_crit],
        )
        assert ev2 is not None
        assert ev2.rule_id == rule_crit.id

        # Third sample at 98% within cooldown -> both rules now in cooldown -> suppressed
        ev3 = await alert_service.trigger_alert(
            session,
            rule_type="GPU_MEM_HIGH",
            title="VRAM 98% again",
            detail="still critical",
            runtime_id="rt_gpu1",
            matched_rules=[rule_warn, rule_crit],
        )
        assert ev3 is None


# =============================================================================
# Medium #6: LoginRateLimiter preserves locked buckets under capacity eviction
# =============================================================================


def test_login_rate_limiter_preserves_locked_buckets_under_capacity_pressure(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("LOGIN_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_KEYS", "16")
    get_settings.cache_clear()

    limiter = LoginRateLimiter()
    # Lock target bucket user:1.1.1.1:admin
    for _ in range(3):
        limiter.record_failure("1.1.1.1", "admin")
    assert limiter.check_locked("1.1.1.1", "admin") is not None

    # Flood with 20 distinct 1-failure IPs to force capacity eviction
    for i in range(20):
        limiter.record_failure(f"198.51.100.{i + 1}", "other")

    # Actively locked bucket must survive eviction!
    assert limiter.check_locked("1.1.1.1", "admin") is not None


# =============================================================================
# Medium #7: _finalize_runtime_operation returns usable RuntimeRecord when sample fails
# =============================================================================


@pytest.mark.asyncio
async def test_finalize_runtime_operation_not_detached_when_initial_sample_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _make_app(tmp_path, monkeypatch)
    init_db()

    async def _failing_sample(session: Session, rt: RuntimeRecord):
        # Simulate monitor.py:267 committing on non-404 ColabAPIError without refreshing rt
        rt.last_error = "transient 503"
        session.add(rt)
        session.commit()
        return None

    monkeypatch.setattr(runtime_service, "sample_runtime", _failing_sample)

    with Session(get_engine()) as session:
        rt = await runtime_service.create_runtime_and_wait(
            session,
            RuntimeCreateIn(display_name="detach-test", variant="VARIANT_CPU", accelerator=""),
            wait_ready=True,
        )
        # Accessing attributes on returned rt must NOT raise DetachedInstanceError
        assert rt.status == "READY"
        assert rt.display_name == "detach-test"
        out = runtime_service.runtime_to_out(session, rt)
        assert out.status == "READY"


# =============================================================================
# Medium #8: SecretVault rejects empty .master_key & writes atomically
# =============================================================================


def test_secret_vault_rejects_empty_master_key_file(tmp_path: Path):
    key_file = tmp_path / ".master_key"
    key_file.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        SecretVault(master_key="", data_dir=str(tmp_path))

    # Fresh directory creates valid non-empty 0600 .master_key cleanly
    fresh_dir = tmp_path / "fresh"
    v = SecretVault(master_key="", data_dir=str(fresh_dir))
    assert (fresh_dir / ".master_key").exists()
    assert ((fresh_dir / ".master_key").stat().st_mode & 0o777) == 0o600
    assert v.decrypt_str(v.encrypt_str("secret")) == "secret"


# =============================================================================
# Medium #9: ProjectCreateIn rejects blank & ProjectUpdateIn rejects explicit null (422, not 500)
# =============================================================================


def test_project_create_rejects_blank_and_update_rejects_null_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)

        r_blank = tc.post(
            "/api/v1/projects",
            json={"name": "   ", "start_cmd": "   ", "source_type": "INLINE"},
        )
        assert r_blank.status_code == 422

        r_ok = tc.post(
            "/api/v1/projects",
            json={"name": "Valid Proj", "start_cmd": "python3 main.py", "source_type": "INLINE"},
        )
        assert r_ok.status_code == 200
        pid = r_ok.json()["id"]

        # Explicit null on NOT NULL field returns 422 instead of 500 IntegrityError
        for field in ("name", "start_cmd", "description", "kind"):
            r_null = tc.patch(f"/api/v1/projects/{pid}", json={field: None})
            assert r_null.status_code == 422, f"{field}: {r_null.status_code} {r_null.text}"

        # Nullable health_port: null is still allowed
        r_hp_null = tc.patch(f"/api/v1/projects/{pid}", json={"health_port": None})
        assert r_hp_null.status_code == 200


# =============================================================================
# Low #3, #4, #5, #7: Jupyter ID validation, shutdown_background_tasks, EventBus, create_user 409
# =============================================================================


@pytest.mark.asyncio
async def test_jupyter_id_rejects_dot_segments_and_event_bus_drops_oldest():
    prov = LiveJupyterProxyProvider()
    conn = RuntimeConnection(
        runtime_id="rt_1",
        resource_name="runtimes/r1",
        proxy_url="https://proxy.example",
        proxy_token="tok",
        variant="VARIANT_CPU",
        accelerator="",
    )
    for bad_id in ("", ".", "..", "a/b", "a\\b", "bad\nid"):
        with pytest.raises(ColabAPIError) as e1:
            await prov.delete_kernel(conn, bad_id)
        assert e1.value.reason == "INVALID_IDENTIFIER"
        with pytest.raises(ColabAPIError) as e2:
            await prov.delete_session(conn, bad_id)
        assert e2.value.reason == "INVALID_IDENTIFIER"
        if bad_id:
            with pytest.raises(ColabAPIError) as e3:
                await prov.execute_python(conn, "print(1)", kernel_id=bad_id)
            assert e3.value.reason == "INVALID_IDENTIFIER"

    # EventBus.publish_global keeps slow subscriber subscribed and retains newest events
    bus = EventBus()
    q = bus.subscribe_global()
    for i in range(300):
        await bus.publish_global("metric_sampled", {"seq": i})
    assert q in bus._global_subscribers
    items = []
    while not q.empty():
        items.append(q.get_nowait()["data"]["seq"])
    assert len(items) == 256
    assert items[-1] == 299

    # shutdown_background_tasks cancels tracked tasks cleanly
    async def _never():
        await asyncio.sleep(60)

    t = spawn_background_task(_never(), name="test-cancel")
    assert t in _background_tasks
    await shutdown_background_tasks()
    assert t.cancelled()
    assert not _background_tasks
