import ast
from datetime import timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text
from sqlmodel import Session, select
from starlette.websockets import WebSocketDisconnect

from app.api.v1 import auth as auth_api
from app.api.v1 import observability as obs_api
from app.api.v1 import projects as projects_api
from app.api.v1 import runtimes as runtimes_api
from app.api.v1 import users as users_api
from app.api.v1.files_terminal import build_content_disposition
from app.core.config import get_settings
from app.core.crypto import reset_vault
from app.core.db import get_engine, reset_engine
from app.core.security import login_rate_limiter
from app.models.entities import AlertEvent, AlertRule, Deployment, Project, RuntimeRecord, utcnow
from app.providers.base import ColabAPIError, ColabControlProvider
from app.providers.jupyter_proxy import _encode_jupyter_path, _sanitize_jupyter_path
from app.providers.registry import registry
from app.services import alert_service, monitor, runtime_service, token_refresher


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
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "100")
    monkeypatch.setenv("ALLOW_PRIVATE_WEBHOOKS", "false")
    monkeypatch.setenv("ALLOWED_PUBLIC_URL_HOSTS", "")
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
            "username": "highadmin",
            "display_name": "High Admin",
            "password": "AdminPassword123!",
        },
    )
    assert res.status_code == 200
    return res.json()


# =============================================================================
# High #1: Health probe SSRF & Webhook SSRF
# =============================================================================


def test_health_probe_ssrf_validation_and_pinned_loopback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Probe script must not use urllib.request.urlopen (which allows @host SSRF & redirects)
    assert "urllib.request" not in monitor.RUNTIME_PROBE_SCRIPT
    ast.parse(monitor.RUNTIME_PROBE_SCRIPT)

    # Start a local HTTP server: /health returns 200, /redirect returns 302
    hit_paths: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hit_paths.append(self.path)
            if self.path == "/health":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
            elif self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        mock_root = tmp_path / "probe_root"
        status_dir = mock_root / "tmp" / "colab_console"
        status_dir.mkdir(parents=True)
        (mock_root / "content").mkdir(parents=True)

        # Good status file pointing to /health on our local server with alive PID (current process)
        (status_dir / "dep_ok.status.json").write_text(
            json.dumps(
                {
                    "deployment_id": "dep_ok",
                    "status": "RUNNING",
                    "pid": os.getpid(),
                    "health_port": port,
                    "health_path": "/health",
                }
            ),
            encoding="utf-8",
        )
        # Malicious SSRF attempt via @metadata userinfo trick
        (status_dir / "dep_ssrf.status.json").write_text(
            json.dumps(
                {
                    "deployment_id": "dep_ssrf",
                    "status": "RUNNING",
                    "pid": os.getpid(),
                    "health_port": port,
                    "health_path": "@169.254.169.254/latest/meta-data",
                }
            ),
            encoding="utf-8",
        )
        # Redirect to metadata IP must NOT be followed by http.client.HTTPConnection
        (status_dir / "dep_redirect.status.json").write_text(
            json.dumps(
                {
                    "deployment_id": "dep_redirect",
                    "status": "RUNNING",
                    "pid": os.getpid(),
                    "health_port": port,
                    "health_path": "/redirect",
                }
            ),
            encoding="utf-8",
        )
        # Invalid port out of range
        (status_dir / "dep_badport.status.json").write_text(
            json.dumps(
                {
                    "deployment_id": "dep_badport",
                    "status": "RUNNING",
                    "pid": os.getpid(),
                    "health_port": 70000,
                    "health_path": "/health",
                }
            ),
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
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
        deps = parsed["deployments"]
        assert deps["dep_ok"]["health_status"] == "healthy"
        assert deps["dep_redirect"]["health_status"] == "healthy"
        assert deps["dep_ssrf"]["health_status"] == "unhealthy"
        assert deps["dep_badport"]["health_status"] == "unhealthy"
        assert "/health" in hit_paths
        assert "/redirect" in hit_paths
    finally:
        server.shutdown()
        server.server_close()

    # API rejects invalid health_path and health_port on create/patch
    app = _make_app(tmp_path / "api", monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        for bad_path in ("@169.254.169.254/meta", "//evil.com/health", "health", "/ok\r\nHost: evil"):
            r = tc.post(
                "/api/v1/projects",
                json={
                    "name": "Bad Probe",
                    "kind": "SERVICE",
                    "source_type": "INLINE",
                    "start_cmd": "python3 main.py",
                    "health_port": 8080,
                    "health_path": bad_path,
                },
            )
            assert r.status_code == 400
            assert r.json()["reason"] == "INVALID_HEALTH_PATH"

        for bad_port in (0, -5, 65536):
            r = tc.post(
                "/api/v1/projects",
                json={
                    "name": "Bad Port",
                    "kind": "SERVICE",
                    "source_type": "INLINE",
                    "start_cmd": "python3 main.py",
                    "health_port": bad_port,
                    "health_path": "/health",
                },
            )
            assert r.status_code == 422


@pytest.mark.asyncio
async def test_webhook_ssrf_blocked_on_api_and_dns_rebinding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        bad_urls = [
            "http://127.0.0.1:8000/internal",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/admin",
            "http://[::ffff:127.0.0.1]/admin",
            "http://10.0.0.1/hook",
            "http://172.16.5.4/hook",
            "http://192.168.1.10/hook",
            "http://100.64.0.1/hook",
            "http://localhost/hook",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://2130706433/hook",
            "http://0x7f000001/hook",
            "file:///etc/passwd",
            "https://user:pass@hooks.example.com/abc",
        ]
        for url in bad_urls:
            r = tc.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "SSRF Rule",
                    "rule_type": "JOB_FAILED",
                    "threshold": 1.0,
                    "webhook_url": url,
                    "enabled": True,
                },
            )
            assert r.status_code == 400, f"Expected 400 for {url}, got {r.status_code}"

        # Public HTTPS webhook URL passes validation
        ok_rule = tc.post(
            "/api/v1/alerts/rules",
            json={
                "name": "Public Webhook",
                "rule_type": "JOB_FAILED",
                "threshold": 1.0,
                "webhook_url": "https://hooks.example.com/services/T00/B00/XXX",
                "enabled": True,
            },
        )
        assert ok_rule.status_code == 200

    # Delivery-time DNS rebinding check: public domain resolving to cloud metadata IP is blocked
    monkeypatch.setattr(alert_service, "_resolve_webhook_ips", lambda _h, _p: ["169.254.169.254"])
    sent = await alert_service._deliver_webhook(
        "https://rebind.example.com/hook",
        "critical",
        "JOB_FAILED",
        "Title",
        "Detail",
    )
    assert sent is False


# =============================================================================
# High #2: bootstrap_initial_admin case normalization & fail-fast
# =============================================================================


def test_bootstrap_initial_admin_normalizes_case_and_fails_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1) Uppercase INITIAL_ADMIN_USERNAME is normalized to lowercase and login succeeds
    app_ok = _make_app(
        tmp_path / "ok",
        monkeypatch,
        extra_env={
            "INITIAL_ADMIN_USERNAME": "MixedCaseAdmin",
            "INITIAL_ADMIN_PASSWORD": "StrongBootstrapPassword123!",
        },
    )
    with TestClient(app_ok) as tc:
        st = tc.get("/api/v1/users/auth/status").json()
        assert st["setup_required"] is False

        login = tc.post(
            "/api/v1/users/auth/login",
            json={"username": "MixedCaseAdmin", "password": "StrongBootstrapPassword123!"},
        )
        assert login.status_code == 200
        assert login.json()["user"]["username"] == "mixedcaseadmin"

        # Setup endpoint must be locked
        setup_again = tc.post(
            "/api/v1/users/auth/setup",
            json={"username": "attacker", "password": "AttackerPassword123!"},
        )
        assert setup_again.status_code == 403

    # 2) Password < 8 chars must fail fast at startup instead of leaving /auth/setup public
    app_short = _make_app(
        tmp_path / "short",
        monkeypatch,
        extra_env={
            "INITIAL_ADMIN_USERNAME": "admin",
            "INITIAL_ADMIN_PASSWORD": "123",
        },
    )
    with pytest.raises(ValueError, match="INITIAL_ADMIN_PASSWORD"):
        with TestClient(app_short):
            pass

    # 3) Partial config (username without password) must fail fast
    app_partial = _make_app(
        tmp_path / "partial",
        monkeypatch,
        extra_env={
            "INITIAL_ADMIN_USERNAME": "admin",
            "INITIAL_ADMIN_PASSWORD": "",
        },
    )
    with pytest.raises(ValueError, match="INITIAL_ADMIN_USERNAME"):
        with TestClient(app_partial):
            pass


# =============================================================================
# High #3: Deleting AlertRule with referencing AlertEvent must not 500
# =============================================================================


@pytest.mark.asyncio
async def test_delete_alert_rule_with_existing_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        rule = tc.post(
            "/api/v1/alerts/rules",
            json={
                "name": "Rule With Events",
                "rule_type": "HEALTH_FAILED",
                "threshold": 1.0,
                "webhook_url": "",
                "enabled": True,
            },
        ).json()

        with Session(get_engine()) as session:
            ev = await alert_service.trigger_alert(
                session,
                rule_type="HEALTH_FAILED",
                title="Service Down",
                detail="503",
                severity="warn",
            )
            assert ev is not None
            assert ev.rule_id == rule["id"]
            ev_id = ev.id

        # Deleting the rule while AlertEvent references it must succeed cleanly (no FK 500)
        del_res = tc.delete(f"/api/v1/alerts/rules/{rule['id']}")
        assert del_res.status_code == 200

        events = tc.get("/api/v1/alerts/events?limit=20").json()
        matched = [e for e in events if e["id"] == ev_id]
        assert len(matched) == 1
        assert matched[0]["rule_id"] is None


# =============================================================================
# High #4: Upload cap (413), Unicode download header, Jupyter path quoting & root delete guard
# =============================================================================


def test_file_upload_limit_unicode_download_and_path_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Live Jupyter path sanitization & URL encoding
    assert _sanitize_jupyter_path("/content/sub/dir/") == "content/sub/dir"
    assert _encode_jupyter_path("content/dir #1/测试?.bin") == "content/dir%20%231/%E6%B5%8B%E8%AF%95%3F.bin"
    for bad in ("../etc/passwd", "content/../../secret", "content\\evil", "content/\x00a"):
        with pytest.raises(ColabAPIError) as exc:
            _sanitize_jupyter_path(bad)
        assert exc.value.status_code == 400

    # Content-Disposition sanitizes quotes/CRLF and encodes UTF-8 with RFC 5987
    cd_cn = build_content_disposition("content/模型权重_测试.bin")
    cd_cn.encode("latin-1")  # Must be pure ASCII / latin-1 encodable
    assert "filename*=UTF-8''" in cd_cn
    assert "%E6%A8%A1%E5%9E%8B" in cd_cn

    cd_inj = build_content_disposition('evil"\r\nX-Injected: 1.txt')
    assert "\r" not in cd_inj and "\n" not in cd_inj
    cd_inj.encode("latin-1")

    # End-to-end API tests with 1 MB upload limit
    app = _make_app(tmp_path, monkeypatch, extra_env={"MAX_UPLOAD_SIZE_MB": "1"})
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        rt_id = tc.get("/api/v1/runtimes").json()[0]["id"]

        # Oversized upload (>1 MB) is rejected with 413 FILE_TOO_LARGE
        too_big = b"A" * (1024 * 1024 + 128)
        r_big = tc.post(
            f"/api/v1/runtimes/{rt_id}/files/upload",
            data={"directory": "content"},
            files={"file": ("huge.bin", too_big, "application/octet-stream")},
        )
        assert r_big.status_code == 413
        assert r_big.json()["reason"] == "FILE_TOO_LARGE"

        # Unicode filename upload + download succeeds without 500 UnicodeEncodeError
        r_cn = tc.post(
            f"/api/v1/runtimes/{rt_id}/files/upload",
            data={"directory": "content"},
            files={"file": ("测试报告_2026.txt", b"hello-unicode", "text/plain")},
        )
        assert r_cn.status_code == 200
        dl_cn = tc.get(
            f"/api/v1/runtimes/{rt_id}/files/download",
            params={"path": "content/测试报告_2026.txt"},
        )
        assert dl_cn.status_code == 200
        assert dl_cn.content == b"hello-unicode"
        assert "filename*=UTF-8''" in dl_cn.headers["content-disposition"]

        # Deleting runtime root / protected system directories is blocked
        for protected_path in ("", "/", "content", "tmp"):
            r_del = tc.delete(f"/api/v1/runtimes/{rt_id}/files", params={"path": protected_path})
            assert r_del.status_code == 400


# =============================================================================
# High #5: Query-string ?token= rejected on HTTP & WebSocket
# =============================================================================


def test_query_string_token_rejected_on_http_and_ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        login_data = _bootstrap_admin(tc)
        raw_token = login_data["access_token"]
        rt_id = tc.get("/api/v1/runtimes").json()[0]["id"]

        # Upload a file for download auth test
        up = tc.post(
            f"/api/v1/runtimes/{rt_id}/files/upload",
            data={"directory": "content"},
            files={"file": ("secret.txt", b"top-secret", "text/plain")},
        )
        assert up.status_code == 200

    # Fresh unauthenticated client using ONLY ?token=... must be rejected
    with TestClient(app) as unauth_tc:
        assert unauth_tc.get(f"/api/v1/runtimes?token={raw_token}").status_code == 401
        assert (
            unauth_tc.get(
                f"/api/v1/runtimes/{rt_id}/files/download?path=content/secret.txt&token={raw_token}"
            ).status_code
            == 401
        )
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with unauth_tc.websocket_connect(
                f"/api/v1/runtimes/{rt_id}/terminal?token={raw_token}",
                headers={"Origin": "https://console.example.com"},
            ):
                pass
        assert exc_info.value.code == 4403

        # Bearer header remains valid for API/CLI clients
        assert (
            unauth_tc.get("/api/v1/runtimes", headers={"Authorization": f"Bearer {raw_token}"}).status_code
            == 200
        )


# =============================================================================
# High #6: State machine reconciliation (OOM/SIGKILL, 404 token refresh, provisioning timeout)
# =============================================================================


@pytest.mark.asyncio
async def test_oom_killed_deployment_reconciles_to_failed_and_alerts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        rt = tc.get("/api/v1/runtimes").json()[0]
        proj = tc.get("/api/v1/projects").json()[0]

        with Session(get_engine()) as session:
            dep = Deployment(
                project_id=proj["id"],
                runtime_id=rt["id"],
                status="RUNNING",
                pid=999999,
                workdir="/tmp/w",
                log_path="tmp/colab_console/oom.log",
            )
            session.add(dep)
            session.commit()
            session.refresh(dep)
            dep_id = dep.id

            rt_rec = session.get(RuntimeRecord, rt["id"])
            assert rt_rec is not None
            # Simulate OOM/SIGKILL: process is dead (alive=False) while status.json is still "RUNNING"
            await monitor._reconcile_deployments(
                session,
                rt_rec,
                {
                    dep_id: {
                        "deployment_id": dep_id,
                        "status": "RUNNING",
                        "pid": 999999,
                        "alive": False,
                        "health_status": "unknown",
                    }
                },
            )
            updated = session.get(Deployment, dep_id)
            assert updated is not None
            assert updated.status == "FAILED"
            assert updated.finished_at is not None
            assert "OOM/SIGKILL" in updated.error_message

            events = session.exec(
                select(AlertEvent).where(AlertEvent.deployment_id == dep_id, AlertEvent.rule_type == "JOB_FAILED")
            ).all()
            assert len(events) == 1


@pytest.mark.asyncio
async def test_token_refresh_404_marks_deployments_lost_and_triggers_webhook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        rt = tc.get("/api/v1/runtimes").json()[0]
        proj = tc.get("/api/v1/projects").json()[0]

        webhook_calls: list[tuple[str, str]] = []

        async def _fake_deliver(url: str, severity: str, rule_type: str, title: str, detail: str) -> bool:
            webhook_calls.append((url, rule_type))
            return True

        monkeypatch.setattr(alert_service, "_deliver_webhook", _fake_deliver)

        with Session(get_engine()) as session:
            # Attach a webhook URL to the seeded RUNTIME_LOST rule
            lost_rule = session.exec(
                select(AlertRule).where(AlertRule.rule_type == "RUNTIME_LOST")
            ).first()
            assert lost_rule is not None
            lost_rule.webhook_url = "https://hooks.example.com/runtime-lost"
            session.add(lost_rule)

            dep = Deployment(
                project_id=proj["id"],
                runtime_id=rt["id"],
                status="RUNNING",
                workdir="/tmp/w",
                log_path="tmp/colab_console/lost.log",
            )
            session.add(dep)
            session.commit()
            dep_id = dep.id

            class _MissingControl(ColabControlProvider):
                async def get_subscription(self, access_token: str):
                    return {}

                async def list_runtime_specs(self, access_token: str):
                    return []

                async def list_runtimes(self, access_token: str):
                    return []

                async def create_runtime(self, *args, **kwargs):
                    return {}

                async def get_runtime(self, access_token: str, resource_name: str):
                    raise ColabAPIError("Not found", status_code=404)

                async def delete_runtime(self, access_token: str, resource_name: str, allow_missing: bool = True):
                    return {}

                async def get_operation(self, access_token: str, operation_name: str):
                    return {}

                async def wait_operation(self, access_token: str, operation_name: str, timeout: str = "60s"):
                    return {}

            rt_rec = session.get(RuntimeRecord, rt["id"])
            assert rt_rec is not None
            await token_refresher.refresh_single_runtime_token(session, rt_rec, _MissingControl(), "mock")

            refreshed_rt = session.get(RuntimeRecord, rt["id"])
            refreshed_dep = session.get(Deployment, dep_id)
            assert refreshed_rt is not None and refreshed_rt.status == "UNREACHABLE"
            assert refreshed_dep is not None and refreshed_dep.status == "LOST"
            assert webhook_calls == [("https://hooks.example.com/runtime-lost", "RUNTIME_LOST")]


@pytest.mark.asyncio
async def test_finalize_runtime_operation_handles_timeout_and_missing_conn_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)

    async def _no_sleep(_sec: float):
        return None

    monkeypatch.setattr(runtime_service.asyncio, "sleep", _no_sleep)

    class _TimeoutControl(ColabControlProvider):
        async def get_subscription(self, access_token: str):
            return {}

        async def list_runtime_specs(self, access_token: str):
            return []

        async def list_runtimes(self, access_token: str):
            return []

        async def create_runtime(self, *args, **kwargs):
            return {}

        async def get_runtime(self, access_token: str, resource_name: str):
            return {"name": resource_name, "connectionInfo": {}}

        async def delete_runtime(self, access_token: str, resource_name: str, allow_missing: bool = True):
            return {}

        async def get_operation(self, access_token: str, operation_name: str):
            return {"name": operation_name, "done": False}

        async def wait_operation(self, access_token: str, operation_name: str, timeout: str = "60s"):
            return {"name": operation_name, "done": False}

    class _EmptyConnControl(_TimeoutControl):
        async def wait_operation(self, access_token: str, operation_name: str, timeout: str = "60s"):
            return {"name": operation_name, "done": True, "response": {"name": "runtimes/empty-conn"}}

    with Session(get_engine()) as session:
        rt_to = RuntimeRecord(
            resource_name="runtimes/pending-timeout",
            display_name="timeout-rt",
            provider_mode="mock",
            status="PROVISIONING",
        )
        rt_empty = RuntimeRecord(
            resource_name="runtimes/empty-conn",
            display_name="empty-rt",
            provider_mode="mock",
            status="PROVISIONING",
        )
        session.add(rt_to)
        session.add(rt_empty)
        session.commit()
        id_to, id_empty = rt_to.id, rt_empty.id

    monkeypatch.setattr(registry, "get_control", lambda _mode: _TimeoutControl())
    res_to = await runtime_service._finalize_runtime_operation(id_to, "operations/op-to", "mock")
    assert res_to.status == "UNREACHABLE"
    assert "timed out" in res_to.last_error

    monkeypatch.setattr(registry, "get_control", lambda _mode: _EmptyConnControl())
    res_empty = await runtime_service._finalize_runtime_operation(id_empty, "operations/op-empty", "mock")
    assert res_empty.status == "UNREACHABLE"
    assert "connectionInfo" in res_empty.last_error


# =============================================================================
# High #7: docker-compose.yml passes NEXT_PUBLIC_API_BASE_URL as build arg
# =============================================================================


def test_docker_compose_passes_next_public_api_base_url_as_build_arg():
    compose_path = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    content = compose_path.read_text(encoding="utf-8")
    assert "args:" in content
    assert "NEXT_PUBLIC_API_BASE_URL: ${NEXT_PUBLIC_API_BASE_URL:-http://localhost:8000}" in content


# =============================================================================
# High #9: public_url sanitization against javascript: / arbitrary phishing URLs
# =============================================================================


@pytest.mark.asyncio
async def test_public_url_sanitized_on_ingest_and_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert monitor.sanitize_public_url("javascript:alert(1)", "mock") == ""
    assert monitor.sanitize_public_url("data:text/html,<script>alert(1)</script>", "live") == ""
    assert monitor.sanitize_public_url("https://evil.phishing.example/login", "live") == ""
    assert monitor.sanitize_public_url("http://127.0.0.1:18080", "live") == ""
    assert monitor.sanitize_public_url("http://127.0.0.1:18080", "mock") == "http://127.0.0.1:18080"
    assert (
        monitor.sanitize_public_url("https://demo-tunnel-123.trycloudflare.com", "live")
        == "https://demo-tunnel-123.trycloudflare.com"
    )

    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        rt = tc.get("/api/v1/runtimes").json()[0]
        proj = tc.get("/api/v1/projects").json()[0]

        with Session(get_engine()) as session:
            dep = Deployment(
                project_id=proj["id"],
                runtime_id=rt["id"],
                status="RUNNING",
                pid=os.getpid(),
                public_url="",
            )
            session.add(dep)
            session.commit()
            session.refresh(dep)
            dep_id = dep.id

            rt_rec = session.get(RuntimeRecord, rt["id"])
            assert rt_rec is not None
            await monitor._reconcile_deployments(
                session,
                rt_rec,
                {
                    dep_id: {
                        "deployment_id": dep_id,
                        "status": "RUNNING",
                        "pid": os.getpid(),
                        "alive": True,
                        "health_status": "healthy",
                        "public_url": "javascript:alert(document.cookie)",
                    }
                },
            )
            reloaded = session.get(Deployment, dep_id)
            assert reloaded is not None and reloaded.public_url == ""

            # Even if legacy DB row already contains javascript:, API response strips it
            reloaded.public_url = "javascript:alert(1)"
            session.add(reloaded)
            session.commit()

        api_dep = tc.get(f"/api/v1/deployments/{dep_id}").json()
        assert api_dep["public_url"] == ""


# =============================================================================
# High #10: Disabled alert rules stay silent & delivered flag not overwritten
# =============================================================================


@pytest.mark.asyncio
async def test_disabled_alert_rules_do_not_fire_and_delivered_preserves_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)

        # Disable all seeded alert rules
        rules = tc.get("/api/v1/alerts/rules").json()
        for r in rules:
            res = tc.patch(f"/api/v1/alerts/rules/{r['id']}", json={"enabled": False})
            assert res.status_code == 200

        with Session(get_engine()) as session:
            # trigger_alert must not emit events when all rules for the type are disabled
            ev = await alert_service.trigger_alert(
                session,
                rule_type="JOB_FAILED",
                title="Should not fire",
                detail="Disabled",
            )
            assert ev is None

            # Re-enable two JOB_FAILED rules: first webhook succeeds, second fails -> delivered stays True
            r1 = AlertRule(
                name="WH OK",
                rule_type="JOB_FAILED",
                threshold=1.0,
                webhook_url="https://ok.example.com/hook",
                enabled=True,
            )
            r2 = AlertRule(
                name="WH Fail",
                rule_type="JOB_FAILED",
                threshold=1.0,
                webhook_url="https://fail.example.com/hook",
                enabled=True,
            )
            session.add(r1)
            session.add(r2)
            session.commit()

            async def _mixed_deliver(url: str, *_args) -> bool:
                return "ok.example.com" in url

            monkeypatch.setattr(alert_service, "_deliver_webhook", _mixed_deliver)
            ev2 = await alert_service.trigger_alert(
                session,
                rule_type="JOB_FAILED",
                title="Mixed Webhooks",
                detail="One succeeded, one failed",
            )
            assert ev2 is not None
            assert ev2.delivered is True

            # Monitor GPU_MEM_HIGH: when all GPU_MEM_HIGH rules are disabled, 99% VRAM must NOT trigger an alert
            rt = session.exec(select(RuntimeRecord).where(RuntimeRecord.status == "READY")).first()
            assert rt is not None
            monkeypatch.setattr(
                monitor,
                "_synthesize_mock_gpu",
                lambda _rt, _cnt: {
                    "name": "NVIDIA T4",
                    "util": 99.0,
                    "mem_used": 15900.0,
                    "mem_total": 16000.0,
                    "temp": 80.0,
                },
            )
            monkeypatch.setenv("ALLOW_MOCK_LOCAL_EXEC", "false")
            get_settings.cache_clear()
            await monitor.sample_runtime(session, rt)
            vram_events = session.exec(
                select(AlertEvent).where(AlertEvent.rule_type == "GPU_MEM_HIGH")
            ).all()
            assert vram_events == []


# =============================================================================
# High #11: SQLite busy_timeout & sync DB/scrypt routes off event loop
# =============================================================================


def test_sqlite_pragmas_and_sync_route_threadpool_offloading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        with get_engine().connect() as conn:
            busy_timeout = conn.execute(text("PRAGMA busy_timeout;")).scalar()
            fk_enabled = conn.execute(text("PRAGMA foreign_keys;")).scalar()
            journal = conn.execute(text("PRAGMA journal_mode;")).scalar()
        assert busy_timeout == 15000
        assert fk_enabled == 1
        assert str(journal).lower() == "wal"

    # Pure-sync DB and CPU-bound scrypt route handlers must be sync `def` (offloaded to threadpool)
    sync_handlers = [
        users_api.console_auth_status,
        users_api.setup_initial_admin,
        users_api.login,
        users_api.logout_console,
        users_api.change_own_password,
        users_api.list_users,
        users_api.create_user,
        users_api.update_user,
        users_api.delete_user,
        obs_api.get_dashboard_summary,
        obs_api.list_alert_rules,
        obs_api.create_alert_rule,
        obs_api.update_alert_rule,
        obs_api.delete_alert_rule,
        obs_api.list_alert_events,
        projects_api.list_projects,
        projects_api.create_project,
        projects_api.get_project,
        projects_api.update_project,
        projects_api.list_deployments,
        projects_api.get_deployment,
        runtimes_api.list_runtimes,
        runtimes_api.get_runtime,
        runtimes_api.get_runtime_metrics,
        auth_api.get_auth_status,
        auth_api.google_login,
        auth_api.logout,
    ]
    for fn in sync_handlers:
        assert not inspect.iscoroutinefunction(fn), f"{fn.__module__}.{fn.__name__} should be sync def"


# =============================================================================
# High #12: UTC-aware SQLite datetimes & explicit 'Z' JSON serialization
# =============================================================================


def test_utc_timestamps_from_sqlite_and_json_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        login_data = _bootstrap_admin(tc)
        assert login_data["expires_at"].endswith("Z")
        assert login_data["user"]["created_at"].endswith("Z")
        assert login_data["user"]["last_login_at"].endswith("Z")

        rts = tc.get("/api/v1/runtimes").json()
        assert len(rts) >= 1
        rt = rts[0]
        assert rt["created_at"].endswith("Z")
        assert rt["token_expire_at"].endswith("Z")
        assert rt["last_seen_at"].endswith("Z")
        if rt["latest_metric"]:
            assert rt["latest_metric"]["ts"].endswith("Z")

        sample = tc.post(f"/api/v1/runtimes/{rt['id']}/sample").json()
        assert sample["ts"].endswith("Z")

        projects = tc.get("/api/v1/projects").json()
        assert projects[0]["created_at"].endswith("Z")
        assert projects[0]["updated_at"].endswith("Z")

        rules = tc.get("/api/v1/alerts/rules").json()
        assert rules[0]["created_at"].endswith("Z")

        # SQLModel rows read back from SQLite carry tzinfo=timezone.utc
        with Session(get_engine()) as session:
            db_rt = session.get(RuntimeRecord, rt["id"])
            assert db_rt is not None
            assert db_rt.created_at.tzinfo == timezone.utc
            assert db_rt.last_seen_at is not None and db_rt.last_seen_at.tzinfo == timezone.utc
            # Comparing directly against utcnow() must never raise naive/aware TypeError
            assert db_rt.created_at <= utcnow()
