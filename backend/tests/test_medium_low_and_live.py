import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.crypto import SecretVault, reset_vault
from app.core.db import get_engine, reset_engine
from app.core.events import _background_tasks, event_bus, spawn_background_task
from app.core.security import login_rate_limiter
from app.models.entities import AlertEvent, Deployment, OAuthAccount, Project, RuntimeRecord
from app.providers.base import ColabAPIError, RuntimeConnection
from app.providers.colab_control import LiveColabControlProvider
from app.providers.jupyter_proxy import LiveJupyterProxyProvider
from app.providers.registry import registry
from app.services import auth_service, deployer, runtime_service, scheduler


@pytest.fixture(autouse=True)
def _cleanup_globals():
    yield
    reset_engine()
    reset_vault()
    login_rate_limiter.clear_all()
    get_settings.cache_clear()


def _make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_env: dict[str, str] | None = None):
    data_dir = tmp_path / "data"
    mock_root = tmp_path / "mock_fs"
    db_file = data_dir / "test.db"

    monkeypatch.setenv("COLAB_CONSOLE_MODE", "mock")
    monkeypatch.setenv("ALLOW_MOCK_LOCAL_EXEC", "true")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MOCK_ROOT_DIR", str(mock_root))
    monkeypatch.setenv("FRONTEND_URL", "https://console.example.com")
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "")
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "")
    monkeypatch.setenv("MONITOR_INTERVAL_SECONDS", "60")
    if extra_env:
        for k, v in extra_env.items():
            monkeypatch.setenv(k, v)

    get_settings.cache_clear()
    reset_vault()
    reset_engine()
    login_rate_limiter.clear_all()
    registry._mode = "mock"
    registry.mock_control._runtimes.clear()
    registry.mock_control._operations.clear()

    from app.main import create_app

    return create_app()


def _bootstrap_admin(tc: TestClient) -> dict:
    res = tc.post(
        "/api/v1/users/auth/setup",
        json={
            "username": "medadmin",
            "display_name": "Med Admin",
            "password": "AdminPassword123!",
        },
    )
    assert res.status_code == 200
    return res.json()


# =============================================================================
# Medium #1: runner_daemon process-group kill + thread-safe state + delete_runtime cleanup
# =============================================================================


def test_runner_daemon_kills_child_process_group_on_sigterm(tmp_path: Path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    pid_file = workdir / "grandchild.pid"
    daemon_script = tmp_path / "runner_daemon.py"
    daemon_script.write_text(deployer.RUNNER_DAEMON_SCRIPT, encoding="utf-8")
    status_path = tmp_path / "dep1.status.json"
    log_path = tmp_path / "dep1.log"
    cfg_path = tmp_path / "dep1.cfg.json"

    # Shell command spawns a background grandchild Python process and waits on it
    start_cmd = (
        f"{sys.executable} -c \"import os, time; "
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)\" & wait"
    )
    cfg_path.write_text(
        json.dumps(
            {
                "deployment_id": "dep_pg",
                "workdir": str(workdir),
                "log_path": str(log_path),
                "status_path": str(status_path),
                "install_cmd": "",
                "start_cmd": start_cmd,
                "kind": "SERVICE",
                "health_port": 18888,
                "health_path": "/health",
                "enable_tunnel": True,
                "env_vars": {},
            }
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["COLAB_MOCK_ROOT"] = str(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, str(daemon_script), str(cfg_path)],
        env=env,
        start_new_session=True,
    )
    try:
        # Wait for grandchild PID file to appear
        grandchild_pid = None
        for _ in range(40):
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip().isdigit():
                grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
                break
            time.sleep(0.1)
        assert grandchild_pid is not None, "Grandchild did not start"

        # Send SIGTERM to runner_daemon -> must terminate BOTH shell and grandchild process group
        proc.terminate()
        proc.wait(timeout=8)

        # Verify grandchild is dead (not orphaned)
        dead = False
        for _ in range(20):
            try:
                os.kill(grandchild_pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                dead = True
                break
        assert dead, f"Grandchild process {grandchild_pid} survived runner SIGTERM"

        st = json.loads(status_path.read_text(encoding="utf-8"))
        assert st["status"] == "STOPPED"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)


def test_delete_runtime_stops_running_deployment_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        proj = tc.post(
            "/api/v1/projects",
            json={
                "name": "Long Sleeper",
                "kind": "JOB",
                "source_type": "INLINE",
                "inline_script": "import time\nprint('SLEEPING', flush=True)\ntime.sleep(60)\n",
                "start_cmd": "python3 -u main.py",
                "preferred_variant": "VARIANT_GPU",
                "preferred_accelerator": "T4",
            },
        ).json()
        dep = tc.post(f"/api/v1/projects/{proj['id']}/deploy", json={}).json()
        rt_id = dep["runtime_id"]

        # Wait until deployment reaches RUNNING with a PID
        runner_pid = None
        for _ in range(30):
            d = tc.get(f"/api/v1/deployments/{dep['id']}").json()
            if d["status"] == "RUNNING" and d["pid"]:
                runner_pid = d["pid"]
                break
            time.sleep(0.15)
        assert runner_pid is not None

        # Delete runtime -> active deployment must be stopped and process terminated
        assert tc.delete(f"/api/v1/runtimes/{rt_id}").status_code == 200
        d_after = tc.get(f"/api/v1/deployments/{dep['id']}").json()
        assert d_after["status"] == "STOPPED"

        dead = False
        for _ in range(25):
            try:
                os.kill(runner_pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                dead = True
                break
        assert dead, f"Runner PID {runner_pid} was not terminated when deleting runtime"


# =============================================================================
# Medium #2: Scheduler mode check, preferred_shape check & concurrent deploy lock
# =============================================================================


@pytest.mark.asyncio
async def test_scheduler_enforces_mode_and_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)

    with Session(get_engine()) as session:
        # Insert a READY live-mode runtime while registry.mode == "mock"
        live_rt = RuntimeRecord(
            resource_name="runtimes/live-only-1",
            display_name="live-node",
            provider_mode="live",
            variant="VARIANT_GPU",
            accelerator="T4",
            shape="SHAPE_STANDARD",
            status="READY",
        )
        session.add(live_rt)
        session.commit()
        session.refresh(live_rt)

        proj_highmem = Project(
            name="Highmem Job",
            slug="highmem-job",
            kind="JOB",
            source_type="INLINE",
            start_cmd="python3 main.py",
            preferred_variant="VARIANT_GPU",
            preferred_accelerator="T4",
            preferred_shape="SHAPE_HIGHMEM",
        )
        session.add(proj_highmem)
        session.commit()
        session.refresh(proj_highmem)

        # Explicit cross-mode runtime must be rejected
        with pytest.raises(ColabAPIError) as exc:
            await scheduler.select_or_provision_runtime(
                session,
                proj_highmem,
                explicit_runtime_id=live_rt.id,
            )
        assert exc.value.reason == "RUNTIME_MODE_MISMATCH"

        # Seeded T4 runtime is SHAPE_STANDARD -> SHAPE_HIGHMEM project must NOT reuse it
        chosen, reason = await scheduler.select_or_provision_runtime(session, proj_highmem)
        assert reason == "provisioned_new_runtime"
        assert chosen.shape == "SHAPE_HIGHMEM"


# =============================================================================
# Medium #3: Bounded log chunk reads, zero-viewer tailer exit & referenced tasks
# =============================================================================


@pytest.mark.asyncio
async def test_log_chunk_bounded_and_tailer_stops_without_subscribers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        rt = tc.get("/api/v1/runtimes").json()[0]
        proj = tc.get("/api/v1/projects").json()[0]

    with Session(get_engine()) as session:
        rt_rec = session.get(RuntimeRecord, rt["id"])
        assert rt_rec is not None
        conn = deployer.build_runtime_connection(rt_rec)
        # Write a 60 KB log file and read with max_bytes=4096 -> must return tail 4096 bytes
        big_log = ("X" * 56000) + "TAIL_MARKER_END\n"
        await registry.mock_jupyter.upload_file(conn, "tmp/colab_console/big.log", big_log.encode("utf-8"))

        dep = Deployment(
            project_id=proj["id"],
            runtime_id=rt["id"],
            status="RUNNING",
            log_path="tmp/colab_console/big.log",
        )
        session.add(dep)
        session.commit()
        session.refresh(dep)

        chunk, next_off = await deployer.read_deployment_log_chunk(session, dep, offset=0, max_bytes=4096)
        assert len(chunk.encode("utf-8")) == 4096
        assert chunk.endswith("TAIL_MARKER_END\n")
        assert next_off == len(big_log.encode("utf-8"))

        # With zero subscribers, _tail_deployment_logs exits immediately without polling loop
        assert not event_bus.has_log_subscribers(dep.id)
        await deployer._tail_deployment_logs(dep.id)
        assert dep.id not in deployer._ACTIVE_LOG_TAILERS

    # spawn_background_task tracks references while alive and discards on completion
    done_flag = False

    async def _short():
        nonlocal done_flag
        await asyncio.sleep(0.01)
        done_flag = True

    t = spawn_background_task(_short(), name="test-bg-task")
    assert t in _background_tasks
    await t
    await asyncio.sleep(0)
    assert done_flag is True
    assert t not in _background_tasks


# =============================================================================
# Medium #4: setup race, runtime_id validation/duplicate, OAuth callback mode & logout all
# =============================================================================


def test_setup_race_runtime_id_validation_and_oauth_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1) Concurrent /auth/setup: exactly 1 succeeds, others get 403
    app = _make_app(tmp_path / "race", monkeypatch)
    with TestClient(app) as tc:
        def _try_setup(idx: int) -> int:
            r = tc.post(
                "/api/v1/users/auth/setup",
                json={"username": f"admin{idx}", "password": "StrongPassword123!"},
            )
            return r.status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            codes = list(pool.map(_try_setup, range(4)))
        assert codes.count(200) == 1
        assert codes.count(403) == 3

    # 2) runtime_id validation & duplicate check before calling provider.create_runtime
    app2 = _make_app(tmp_path / "rtid", monkeypatch)
    with TestClient(app2) as tc:
        _bootstrap_admin(tc)
        bad_id = tc.post(
            "/api/v1/runtimes",
            json={
                "display_name": "evil",
                "variant": "VARIANT_CPU",
                "accelerator": "",
                "shape": "SHAPE_STANDARD",
                "runtime_id": "../escape",
            },
        )
        assert bad_id.status_code == 400
        assert bad_id.json()["reason"] == "INVALID_RUNTIME_ID"

        first = tc.post(
            "/api/v1/runtimes",
            json={
                "display_name": "custom-1",
                "variant": "VARIANT_CPU",
                "accelerator": "",
                "shape": "SHAPE_STANDARD",
                "runtime_id": "custom-rt-01",
            },
        )
        assert first.status_code == 200

        # Duplicate runtime_id must fail 409 BEFORE invoking provider.create_runtime
        create_calls = 0
        orig_create = registry.mock_control.create_runtime

        async def _spy_create(*args, **kwargs):
            nonlocal create_calls
            create_calls += 1
            return await orig_create(*args, **kwargs)

        monkeypatch.setattr(registry.mock_control, "create_runtime", _spy_create)
        dup = tc.post(
            "/api/v1/runtimes",
            json={
                "display_name": "custom-dup",
                "variant": "VARIANT_CPU",
                "accelerator": "",
                "shape": "SHAPE_STANDARD",
                "runtime_id": "custom-rt-01",
            },
        )
        assert dup.status_code == 409
        assert create_calls == 0

    # 3) Failed OAuth callback must NOT switch global mode to live
    app3 = _make_app(
        tmp_path / "oauth",
        monkeypatch,
        extra_env={"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "csecret"},
    )
    with TestClient(app3) as tc:
        _bootstrap_admin(tc)
        assert registry.mode == "mock"
        _url, state = auth_service.create_oauth_login_url()

        async def _fail_exchange(*_args, **_kwargs):
            raise ColabAPIError("invalid_grant", status_code=400, reason="OAUTH_EXCHANGE_FAILED")

        from app.api.v1 import auth as auth_router

        monkeypatch.setattr(auth_router, "complete_google_oauth_callback", _fail_exchange)
        cb = tc.get(f"/api/v1/auth/google/callback?code=bad&state={state}")
        assert cb.status_code == 400
        assert registry.mode == "mock"

        # Logout in live mode removes ALL live OAuth accounts
        with Session(get_engine()) as session:
            session.add(OAuthAccount(email="a@example.com", mode="live"))
            session.add(OAuthAccount(email="b@example.com", mode="live"))
            session.commit()
        registry.set_mode("live")
        assert tc.post("/api/v1/auth/logout").status_code == 200
        with Session(get_engine()) as session:
            remaining = session.exec(select(OAuthAccount).where(OAuthAccount.mode == "live")).all()
            assert remaining == []


# =============================================================================
# Medium #7 & #8: Mode-scoped summary, hardening hygiene, Range parser & Dockerfiles
# =============================================================================


def test_dashboard_mode_filter_and_hardening_hygiene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Atomic 0o600 .master_key
    vault_dir = tmp_path / "vault_perm"
    SecretVault(master_key="", data_dir=str(vault_dir))
    key_mode = stat.S_IMODE((vault_dir / ".master_key").stat().st_mode)
    assert key_mode == 0o600

    # Production FRONTEND_URL must not auto-allow localhost:3000
    monkeypatch.setenv("FRONTEND_URL", "https://prod.example.com")
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "")
    get_settings.cache_clear()
    prod_origins = get_settings().allowed_origins
    assert "https://prod.example.com" in prod_origins
    assert "http://localhost:3000" not in prod_origins

    # Local dev FRONTEND_URL includes localhost defaults
    monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
    get_settings.cache_clear()
    assert "http://127.0.0.1:3000" in get_settings().allowed_origins

    # End-to-end API checks
    app = _make_app(tmp_path / "api", monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        rt_id = tc.get("/api/v1/runtimes").json()[0]["id"]
        proj = tc.get("/api/v1/projects").json()[0]

        # Insert live-mode runtime + running deployment + alert -> mock dashboard summary must exclude them
        with Session(get_engine()) as session:
            live_rt = RuntimeRecord(
                resource_name="runtimes/live-hidden",
                display_name="live-hidden",
                provider_mode="live",
                status="READY",
            )
            session.add(live_rt)
            session.commit()
            session.refresh(live_rt)
            session.add(
                Deployment(
                    project_id=proj["id"],
                    runtime_id=live_rt.id,
                    status="RUNNING",
                )
            )
            session.add(
                AlertEvent(
                    severity="critical",
                    rule_type="RUNTIME_LOST",
                    title="Live alert",
                    runtime_id=live_rt.id,
                )
            )
            session.commit()

        summary = tc.get("/api/v1/dashboard/summary").json()
        assert summary["running_deployments"] == 0
        assert summary["active_alerts_24h"] == 0

        # ProjectUpdateIn rejects blank name/start_cmd and clears accelerator on VARIANT_CPU
        assert tc.patch(f"/api/v1/projects/{proj['id']}", json={"name": "   "}).status_code == 422
        assert tc.patch(f"/api/v1/projects/{proj['id']}", json={"start_cmd": ""}).status_code == 422
        cpu_proj = tc.patch(
            f"/api/v1/projects/{proj['id']}",
            json={"preferred_variant": "VARIANT_CPU"},
        )
        assert cpu_proj.status_code == 200
        assert cpu_proj.json()["preferred_accelerator"] == ""

        # QuickExecIn enforces timeout bounds [1, 300]
        assert tc.post(f"/api/v1/runtimes/{rt_id}/execute", json={"code": "print(1)", "timeout_seconds": 0}).status_code == 422
        assert tc.post(f"/api/v1/runtimes/{rt_id}/execute", json={"code": "print(1)", "timeout_seconds": 9999}).status_code == 422

        # Admin resetting OWN password via PATCH /users/{self} revokes OTHER sessions while keeping current
        second_login = TestClient(app).post(
            "/api/v1/users/auth/login",
            json={"username": "medadmin", "password": "AdminPassword123!"},
        )
        assert second_login.status_code == 200
        other_token = second_login.json()["access_token"]
        admin_id = second_login.json()["user"]["id"]

        assert tc.patch(f"/api/v1/users/{admin_id}", json={"new_password": "UpdatedAdminPass456!"}).status_code == 200
        # Current session still valid
        assert tc.get("/api/v1/runtimes").status_code == 200
        # Other session must be revoked
        assert (
            TestClient(app)
            .get("/api/v1/runtimes", headers={"Authorization": f"Bearer {other_token}"})
            .status_code
            == 401
        )

        # Mock download Range parser handles suffix, malformed, and out-of-range without crashing
        payload = b"0123456789abcdefghij"
        assert (
            tc.post(
                f"/api/v1/runtimes/{rt_id}/files/upload",
                data={"directory": "content"},
                files={"file": ("range.bin", payload, "application/octet-stream")},
            ).status_code
            == 200
        )
        r_suffix = tc.get(
            f"/api/v1/runtimes/{rt_id}/files/download?path=content/range.bin",
            headers={"Range": "bytes=-5"},
        )
        assert r_suffix.status_code == 206
        assert r_suffix.content == b"fghij"

        r_malformed = tc.get(
            f"/api/v1/runtimes/{rt_id}/files/download?path=content/range.bin",
            headers={"Range": "bytes=not-a-number"},
        )
        assert r_malformed.status_code == 200
        assert r_malformed.content == payload

        r_oor = tc.get(
            f"/api/v1/runtimes/{rt_id}/files/download?path=content/range.bin",
            headers={"Range": "bytes=9999-"},
        )
        assert r_oor.status_code == 416

    # Dockerfiles run non-root USER & prod requirements exclude pytest
    repo_root = Path(__file__).resolve().parents[2]
    assert "USER appuser" in (repo_root / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER nextjs" in (repo_root / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    prod_reqs = (repo_root / "backend" / "requirements.txt").read_text(encoding="utf-8")
    assert "pytest" not in prod_reqs
    assert "pytest" in (repo_root / "backend" / "requirements-dev.txt").read_text(encoding="utf-8")


# =============================================================================
# Low #9: Live provider unit tests (LiveColabControlProvider & LiveJupyterProxyProvider)
# =============================================================================


@pytest.mark.asyncio
async def test_live_colab_control_provider_requests_retries_and_errors():
    seen: list[tuple[str, str, str]] = []
    retry_counter = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("authorization", "")))
        if request.url.path == "/v1beta/subscription":
            return httpx.Response(200, json={"name": "subscription", "tier": "SUBSCRIPTION_TIER_PRO"})
        if request.url.path == "/v1beta/runtimespecs":
            return httpx.Response(200, json={"runtimeSpecs": [{"key": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}, "eligible": True}]})
        if request.url.path == "/v1beta/runtimes" and request.method == "POST":
            retry_counter["n"] += 1
            if retry_counter["n"] == 1:
                return httpx.Response(503, json={"error": {"message": "Transient"}})
            return httpx.Response(200, json={"name": "operations/op-123", "done": False})
        if request.url.path == "/v1beta/runtimes/missing":
            return httpx.Response(
                404,
                json={"error": {"message": "Not found", "status": "NOT_FOUND", "details": [{"reason": "RUNTIME_GONE"}]}},
            )
        return httpx.Response(200, json={})

    provider = LiveColabControlProvider(
        base_url="https://colab.mock.test",
        transport=httpx.MockTransport(_handler),
    )
    try:
        sub = await provider.get_subscription("tok-123")
        assert sub["tier"] == "SUBSCRIPTION_TIER_PRO"
        specs = await provider.list_runtime_specs("tok-123")
        assert len(specs) == 1
        op = await provider.create_runtime("tok-123", "VARIANT_GPU", "L4", "SHAPE_STANDARD")
        assert op["name"] == "operations/op-123"
        assert retry_counter["n"] == 2

        with pytest.raises(ColabAPIError) as exc:
            await provider.get_runtime("tok-123", "runtimes/missing")
        assert exc.value.status_code == 404
        assert exc.value.reason == "RUNTIME_GONE"
        assert all(auth == "Bearer tok-123" for _, _, auth in seen)
    finally:
        await provider.aclose()


@pytest.mark.asyncio
async def test_live_jupyter_proxy_provider_encoding_chunked_upload_and_streaming():
    requests_log: list[tuple[str, str, dict | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-colab-runtime-proxy-token") == "proxy-tok-xyz"
        body_json = json.loads(request.content.decode()) if request.content else None
        requests_log.append((request.method, str(request.url.raw_path, "ascii"), body_json))
        if request.url.raw_path.startswith(b"/api/contents/") and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "content": [
                        {"name": "b.txt", "path": "content/b.txt", "type": "file", "size": 5},
                        {"name": "dirA", "path": "content/dirA", "type": "directory"},
                    ]
                },
            )
        if request.url.raw_path.startswith(b"/files/"):
            if b"missing" in request.url.raw_path:
                return httpx.Response(404, text="not found")
            return httpx.Response(
                206,
                content=b"hello-stream",
                headers={"content-type": "application/octet-stream", "content-range": "bytes 0-11/12"},
            )
        return httpx.Response(200, json={})

    provider = LiveJupyterProxyProvider(transport=httpx.MockTransport(_handler))
    conn = RuntimeConnection(
        runtime_id="rt_live",
        resource_name="runtimes/live-1",
        proxy_url="https://proxy.colab.test",
        proxy_token="proxy-tok-xyz",
    )
    try:
        items = await provider.list_files(conn, "content/dir #1/测试")
        assert items[0]["type"] == "directory"
        assert any("/api/contents/content/dir%20%231/%E6%B5%8B%E8%AF%95" in path for _, path, _ in requests_log)

        # Multi-chunk upload sends chunk=1 then chunk=-1
        await provider.upload_file(conn, "content/big #file.bin", b"0123456789", chunk_size=6)
        put_payloads = [body for m, p, body in requests_log if m == "PUT" and "big%20%23file.bin" in p]
        assert [p["chunk"] for p in put_payloads] == [1, -1]

        # Download stream forwards Range and streams chunks
        status, headers, stream = await provider.download_file_stream(conn, "content/weights.bin", range_header="bytes=0-11")
        assert status == 206
        assert headers["content-range"] == "bytes 0-11/12"
        data = b"".join([chunk async for chunk in stream])
        assert data == b"hello-stream"

        # 404 download raises ColabAPIError cleanly
        with pytest.raises(ColabAPIError) as exc:
            await provider.download_file_stream(conn, "content/missing.bin")
        assert exc.value.status_code == 404
    finally:
        await provider.aclose()
