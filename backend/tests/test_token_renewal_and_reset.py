import ast
import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any, Optional

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlmodel import Session, select
from websockets import exceptions as ws_exceptions
from websockets.datastructures import Headers
from websockets.http11 import Response as WsResponse

from app.core.config import get_settings
from app.core.crypto import get_vault, reset_vault
from app.core.db import get_engine, init_db, reset_engine
from app.core.events import event_bus
from app.core.security import login_rate_limiter
from app.models.entities import (
    AlertEvent,
    AlertRule,
    AppSetting,
    Deployment,
    OAuthAccount,
    Project,
    RuntimeRecord,
    utcnow,
)
from app.providers.base import ColabAPIError, ExecResult, RuntimeConnection
from app.providers.jupyter_proxy import LiveJupyterProxyProvider
from app.providers.registry import registry
from app.services import auth_service, deployer, monitor, token_refresher


@pytest.fixture(autouse=True)
def _cleanup_globals():
    monitor.reset_monitor_caches()
    yield
    monitor.reset_monitor_caches()
    reset_engine()
    reset_vault()
    login_rate_limiter.clear_all()
    get_settings.cache_clear()
    registry._mode = "mock"


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "mock",
    oauth_configured: bool = False,
) -> Path:
    data_dir = tmp_path / "data"
    mock_root = tmp_path / "mock_fs"
    db_file = data_dir / "test.db"

    monkeypatch.setenv("COLAB_CONSOLE_MODE", mode)
    monkeypatch.setenv("ALLOW_MOCK_LOCAL_EXEC", "true")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MOCK_ROOT_DIR", str(mock_root))
    monkeypatch.setenv("FRONTEND_URL", "https://console.example.com")
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id" if oauth_configured else "")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret" if oauth_configured else "")
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "")
    monkeypatch.setenv("MONITOR_INTERVAL_SECONDS", "60")

    get_settings.cache_clear()
    reset_vault()
    reset_engine()
    login_rate_limiter.clear_all()
    registry._mode = "live" if (mode == "live" and oauth_configured) else "mock"
    registry.mock_control._runtimes.clear()
    registry.mock_control._operations.clear()
    return db_file


def _seed_live_account_and_runtime(
    session: Session,
    *,
    proxy_url: str = "https://rt-1.prod.colab.dev",
    proxy_token: str = "proxy-tok-v1",
    oauth_access: str = "oauth-access-v1",
    oauth_refresh: str = "oauth-refresh-v1",
    oauth_expires_in_seconds: int = 3600,
    token_expires_in_seconds: int = 3600,
    monitor_session_id: str = "",
) -> tuple[OAuthAccount, RuntimeRecord]:
    vault = get_vault()
    now = utcnow()
    acc = OAuthAccount(
        email="owner@example.com",
        display_name="Owner",
        subscription_tier="SUBSCRIPTION_TIER_PRO_PLUS",
        mode="live",
        enc_access_token=vault.encrypt_str(oauth_access),
        enc_refresh_token=vault.encrypt_str(oauth_refresh),
        scopes="https://www.googleapis.com/auth/colaboratory",
        expires_at=now + timedelta(seconds=oauth_expires_in_seconds),
    )
    rt = RuntimeRecord(
        resource_name="runtimes/rt-live-1",
        display_name="Live T4",
        provider_mode="live",
        variant="VARIANT_GPU",
        accelerator="T4",
        shape="SHAPE_STANDARD",
        enc_proxy_url=vault.encrypt_str(proxy_url),
        enc_proxy_token=vault.encrypt_str(proxy_token),
        token_expire_at=now + timedelta(seconds=token_expires_in_seconds),
        status="READY",
        monitor_session_id=monitor_session_id,
    )
    session.add(acc)
    session.add(rt)
    session.commit()
    session.refresh(acc)
    session.refresh(rt)
    return acc, rt


def _make_remote_runtime_response(
    *,
    url: str = "https://rt-1.prod.colab.dev",
    token: str = "proxy-tok-v2",
    expires_in_seconds: int = 3600,
) -> dict[str, Any]:
    exp = (utcnow() + timedelta(seconds=expires_in_seconds)).isoformat().replace("+00:00", "Z")
    return {
        "name": "runtimes/rt-live-1",
        "connectionInfo": {
            "url": url,
            "token": token,
            "expireTime": exp,
        },
    }


def _make_probe_payload(
    *,
    vm_marker: str = "marker-a",
    vm_marker_created: bool = False,
    vm_boot_id: str = "boot-uuid-1",
    status_dir_exists: bool = True,
    deployments: Optional[dict[str, Any]] = None,
) -> str:
    return json.dumps(
        {
            "probe_ok": True,
            "gpu": {"name": "Tesla T4", "util": 12.5, "mem_used": 1024.0, "mem_total": 15360.0, "temp": 45.0},
            "cpu_pct": 15.0,
            "ram_used_mb": 2048.0,
            "ram_total_mb": 12288.0,
            "disk_used_gb": 18.5,
            "disk_total_gb": 100.0,
            "status_dir_exists": status_dir_exists,
            "vm_marker": vm_marker,
            "vm_marker_created": vm_marker_created,
            "vm_boot_id": vm_boot_id,
            "vm_hostname": "colab-vm-1",
            "deployments": deployments or {},
        }
    )


class _FakeLiveControl:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.refresh_calls: list[tuple[str, str]] = []

    async def get_runtime(self, access_token: str, runtime_name: str) -> dict[str, Any]:
        self.refresh_calls.append((access_token, runtime_name))
        if not self._responses:
            raise AssertionError("Unexpected extra get_runtime call")
        item = self._responses.pop(0)
        if callable(item):
            item = item(access_token, runtime_name)
        if isinstance(item, Exception):
            raise item
        return item

    async def aclose(self) -> None:
        return None


class _FakeLiveJupyter:
    def __init__(self) -> None:
        self.sessions: list[dict[str, Any]] = []
        self.kernels: list[dict[str, Any]] = []
        self.create_session_calls = 0
        self.delete_session_calls: list[str] = []
        self.delete_kernel_calls: list[str] = []
        self.exec_calls: list[tuple[str, Optional[str]]] = []
        self.list_files_calls: list[str] = []
        self.list_kernels_calls: list[str] = []
        self.probe_handler: Any = None
        self.list_kernels_handler: Any = None
        self.list_files_handler: Any = None

    async def list_kernels(self, conn: RuntimeConnection) -> list[dict[str, Any]]:
        self.list_kernels_calls.append(conn.proxy_token)
        if self.list_kernels_handler:
            return self.list_kernels_handler(conn)
        return list(self.kernels)

    async def list_sessions(self, conn: RuntimeConnection) -> list[dict[str, Any]]:
        return list(self.sessions)

    async def create_session(
        self,
        conn: RuntimeConnection,
        path: str,
        name: str,
        kernel_name: str = "python3",
    ) -> dict[str, Any]:
        self.create_session_calls += 1
        sid = f"sess-{self.create_session_calls}"
        kid = f"kern-{self.create_session_calls}"
        sess = {"id": sid, "path": path, "name": name, "kernel": {"id": kid, "name": kernel_name}}
        self.sessions.append(sess)
        self.kernels.append({"id": kid, "name": kernel_name})
        return sess

    async def delete_session(self, conn: RuntimeConnection, session_id: str) -> None:
        self.delete_session_calls.append(session_id)
        self.sessions = [s for s in self.sessions if s.get("id") != session_id]

    async def delete_kernel(self, conn: RuntimeConnection, kernel_id: str) -> None:
        self.delete_kernel_calls.append(kernel_id)
        self.kernels = [k for k in self.kernels if k.get("id") != kernel_id]

    async def execute_python(
        self,
        conn: RuntimeConnection,
        code: str,
        kernel_id: Optional[str] = None,
        timeout_seconds: float = 60.0,
    ) -> ExecResult:
        self.exec_calls.append((conn.proxy_token, kernel_id))
        if self.probe_handler:
            return self.probe_handler(conn, code, kernel_id)
        return ExecResult(stdout=_make_probe_payload(), exit_code=0)

    async def list_files(self, conn: RuntimeConnection, path: str = "content") -> list[dict[str, Any]]:
        self.list_files_calls.append(conn.proxy_token)
        if self.list_files_handler:
            return self.list_files_handler(conn, path)
        return [{"name": "project", "path": "content/project", "type": "directory", "size": 0}]

    async def aclose(self) -> None:
        return None


# =============================================================================
# 1. Persistent monitor session reuse & self-healing in live mode
# =============================================================================


def test_live_monitor_reuses_persistent_session_and_self_heals_dead_kernel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_env(tmp_path, monkeypatch, mode="live", oauth_configured=True)
    init_db()
    fake_jupyter = _FakeLiveJupyter()
    monkeypatch.setattr(registry, "live_jupyter", fake_jupyter)

    with Session(get_engine()) as session:
        _, rt = _seed_live_account_and_runtime(session)

        # Probe 1 creates a persistent monitor session and runs probe on its kernel
        asyncio.run(monitor.sample_runtime(session, rt))
        session.refresh(rt)
        assert rt.monitor_session_id == "sess-1"
        assert fake_jupyter.create_session_calls == 1
        assert fake_jupyter.exec_calls[-1] == ("proxy-tok-v1", "kern-1")

        # Probes 2 & 3 reuse the exact same persistent kernel without creating/deleting kernels
        asyncio.run(monitor.sample_runtime(session, rt))
        asyncio.run(monitor.sample_runtime(session, rt))
        assert fake_jupyter.create_session_calls == 1
        assert fake_jupyter.delete_kernel_calls == []
        assert [kid for _, kid in fake_jupyter.exec_calls] == ["kern-1", "kern-1", "kern-1"]

        # Path A: persistent kernel vanished from list_kernels() -> _ensure_monitor_kernel recreates sess-2/kern-2
        fake_jupyter.kernels.clear()
        sample = asyncio.run(monitor.sample_runtime(session, rt))
        session.refresh(rt)
        assert sample is not None
        assert rt.status == "READY"
        assert rt.monitor_session_id == "sess-2"
        assert fake_jupyter.create_session_calls == 2
        assert "sess-1" in fake_jupyter.delete_session_calls
        assert fake_jupyter.exec_calls[-1] == ("proxy-tok-v1", "kern-2")

        # Path B: kernel still listed in list_kernels(), but execute_python fails/times out -> force_recreate sess-3
        def _hung_kern2(_conn, _code, kernel_id):
            if kernel_id == "kern-2":
                raise TimeoutError("monitor kernel hung")
            return ExecResult(stdout=_make_probe_payload(), exit_code=0)

        fake_jupyter.probe_handler = _hung_kern2
        sample2 = asyncio.run(monitor.sample_runtime(session, rt))
        session.refresh(rt)
        assert sample2 is not None
        assert rt.monitor_session_id == "sess-3"
        assert fake_jupyter.create_session_calls == 3
        assert "sess-2" in fake_jupyter.delete_session_calls
        assert fake_jupyter.exec_calls[-1] == ("proxy-tok-v1", "kern-3")


# =============================================================================
# 2. RUNTIME_PROBE_SCRIPT leak-free repeated execution in same kernel namespace
# =============================================================================


def test_runtime_probe_script_reusable_without_namespace_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COLAB_MOCK_ROOT", str(tmp_path))
    ns: dict[str, Any] = {}
    outputs: list[dict[str, Any]] = []
    for _ in range(2):
        # Capture stdout from executing RUNTIME_PROBE_SCRIPT inside the same globals dict
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            exec(compile(monitor.RUNTIME_PROBE_SCRIPT, "<probe>", "exec"), ns)
        payload = json.loads(buf.getvalue().strip().splitlines()[-1])
        outputs.append(payload)
        assert "_colab_console_probe" not in ns

    assert outputs[0]["probe_ok"] is True
    assert outputs[0]["vm_marker_created"] is True
    assert outputs[0]["vm_marker"]
    assert outputs[1]["vm_marker_created"] is False
    assert outputs[1]["vm_marker"] == outputs[0]["vm_marker"]


# =============================================================================
# 3. sample_runtime silent token refresh on 401, 403, 404, and WS handshake error
# =============================================================================


@pytest.mark.parametrize(
    ("status_code", "reason"),
    [
        (401, "PROXY_AUTH_EXPIRED"),
        (403, "PROXY_AUTH_EXPIRED"),
        (404, "PROXY_NOT_FOUND"),
    ],
)
def test_sample_runtime_refreshes_proxy_token_on_401_403_404(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    reason: str,
):
    _setup_env(tmp_path, monkeypatch, mode="live", oauth_configured=True)
    init_db()

    fake_control = _FakeLiveControl([_make_remote_runtime_response()])
    fake_jupyter = _FakeLiveJupyter()

    def _reject_old_token(conn: RuntimeConnection):
        if conn.proxy_token == "proxy-tok-v1":
            raise ColabAPIError("proxy token expired", status_code=status_code, reason=reason)
        return list(fake_jupyter.kernels)

    fake_jupyter.list_kernels_handler = _reject_old_token
    monkeypatch.setattr(registry, "live_control", fake_control)
    monkeypatch.setattr(registry, "live_jupyter", fake_jupyter)

    with Session(get_engine()) as session:
        _, rt = _seed_live_account_and_runtime(session)
        sample = asyncio.run(monitor.sample_runtime(session, rt))
        session.refresh(rt)
        assert sample is not None
        assert rt.status == "READY"
        assert get_vault().decrypt_str(rt.enc_proxy_token) == "proxy-tok-v2"
        assert len(fake_control.refresh_calls) == 1
        assert fake_jupyter.list_kernels_calls == ["proxy-tok-v1", "proxy-tok-v2"]


def test_live_jupyter_ws_handshake_and_http_404_classification(monkeypatch: pytest.MonkeyPatch):
    provider = LiveJupyterProxyProvider()
    conn = RuntimeConnection(
        runtime_id="rt_1",
        resource_name="runtimes/rt-1",
        proxy_url="https://rt-1.prod.colab.dev",
        proxy_token="expired-tok",
    )

    # 1) WebSocket InvalidStatus 401 -> ColabAPIError(401, PROXY_AUTH_EXPIRED)
    class _FailingWsConnect:
        async def __aenter__(self):
            raise ws_exceptions.InvalidStatus(WsResponse(401, "Unauthorized", Headers()))

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr("app.providers.jupyter_proxy.websockets.connect", lambda *a, **kw: _FailingWsConnect())
    with pytest.raises(ColabAPIError) as exc_ws:
        asyncio.run(provider.execute_python(conn, "print(1)", kernel_id="kern-1"))
    assert exc_ws.value.status_code == 401
    assert exc_ws.value.reason == "PROXY_AUTH_EXPIRED"

    # 2) HTTP 404 JSON from Jupyter vs HTML 404 from Colab proxy vs 401
    async def _run_http_checks():
        def _handler(request: httpx.Request) -> httpx.Response:
            if "missing_file" in str(request.url):
                return httpx.Response(
                    404,
                    headers={"content-type": "application/json"},
                    json={"message": "No such file or directory: content/missing_file"},
                )
            if "proxy_dead" in str(request.url):
                return httpx.Response(404, headers={"content-type": "text/html"}, text="<html>Not Found</html>")
            return httpx.Response(401, text="Unauthorized")

        http_provider = LiveJupyterProxyProvider(transport=httpx.MockTransport(_handler))
        try:
            with pytest.raises(ColabAPIError) as e_jup:
                await http_provider._req(conn, "GET", "/api/contents/missing_file")
            assert e_jup.value.status_code == 404
            assert e_jup.value.reason == "JUPYTER_NOT_FOUND"

            with pytest.raises(ColabAPIError) as e_proxy:
                await http_provider._req(conn, "GET", "/api/contents/proxy_dead")
            assert e_proxy.value.status_code == 404
            assert e_proxy.value.reason == "PROXY_NOT_FOUND"

            with pytest.raises(ColabAPIError) as e_auth:
                await http_provider._req(conn, "GET", "/api/kernels")
            assert e_auth.value.status_code == 401
            assert e_auth.value.reason == "PROXY_AUTH_EXPIRED"
        finally:
            await http_provider.aclose()

    asyncio.run(_run_http_checks())


# =============================================================================
# 4. Concurrent proxy token refresh deduplication + OAuth 401 force-refresh
# =============================================================================


def test_concurrent_runtime_token_refresh_deduplicates_and_retries_oauth_401(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_env(tmp_path, monkeypatch, mode="live", oauth_configured=True)
    init_db()

    oauth_refresh_calls: list[str] = []

    async def _fake_oauth_refresh(refresh_token: str) -> dict[str, Any]:
        oauth_refresh_calls.append(refresh_token)
        return {
            "access_token": "oauth-access-v2",
            "refresh_token": "oauth-refresh-v2",
            "expires_in": 3600,
        }

    monkeypatch.setattr(auth_service, "refresh_oauth_access_token", _fake_oauth_refresh)

    # First control call rejects cached oauth-access-v1 with 401; retry with oauth-access-v2 succeeds
    def _control_step(access_token: str, _runtime_name: str):
        if access_token == "oauth-access-v1":
            raise ColabAPIError("OAuth access token revoked", status_code=401, reason="UNAUTHENTICATED")
        return _make_remote_runtime_response()

    fake_control = _FakeLiveControl([_control_step, _control_step])

    with Session(get_engine()) as session:
        acc, rt = _seed_live_account_and_runtime(session)
        rt_id = rt.id
        acc_id = acc.id

    async def _run_concurrent():
        async def _worker():
            with Session(get_engine()) as s:
                r = s.get(RuntimeRecord, rt_id)
                assert r is not None
                return await token_refresher.refresh_single_runtime_token(
                    s,
                    r,
                    fake_control,
                    "live",
                    failed_proxy_token="proxy-tok-v1",
                )

        return await asyncio.gather(_worker(), _worker(), _worker(), _worker())

    results = asyncio.run(_run_concurrent())
    assert all(r.status == "READY" for r in results)
    # Only ONE worker hit the Colab API (2 calls total: 1st with stale OAuth 401, 2nd with refreshed OAuth)
    assert fake_control.refresh_calls == [
        ("oauth-access-v1", "runtimes/rt-live-1"),
        ("oauth-access-v2", "runtimes/rt-live-1"),
    ]
    assert oauth_refresh_calls == ["oauth-refresh-v1"]

    with Session(get_engine()) as session:
        fresh_rt = session.get(RuntimeRecord, rt_id)
        fresh_acc = session.get(OAuthAccount, acc_id)
        assert fresh_rt is not None and fresh_acc is not None
        assert get_vault().decrypt_str(fresh_rt.enc_proxy_token) == "proxy-tok-v2"
        assert get_vault().decrypt_str(fresh_acc.enc_access_token) == "oauth-access-v2"
        assert get_vault().decrypt_str(fresh_acc.enc_refresh_token) == "oauth-refresh-v2"


# =============================================================================
# 5. VM reset detection (marker wipe & boot_id change) + missing status.json
# =============================================================================


def test_vm_reset_marker_wipe_and_boot_id_change_marks_deployments_lost_and_alerts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_env(tmp_path, monkeypatch, mode="live", oauth_configured=True)
    init_db()
    fake_jupyter = _FakeLiveJupyter()
    monkeypatch.setattr(registry, "live_jupyter", fake_jupyter)

    published_events: list[tuple[str, dict[str, Any]]] = []
    orig_publish = event_bus.publish_global

    async def _capture_publish(event_type: str, data: dict[str, Any]) -> None:
        published_events.append((event_type, data))
        await orig_publish(event_type, data)

    monkeypatch.setattr(event_bus, "publish_global", _capture_publish)

    with Session(get_engine()) as session:
        _, rt = _seed_live_account_and_runtime(session)
        session.add(AlertRule(name="Runtime Lost", rule_type="RUNTIME_LOST", enabled=True))
        proj = Project(name="Demo Job", slug="demo-job", start_cmd="python main.py")
        session.add(proj)
        session.commit()
        session.refresh(proj)

        dep = Deployment(
            project_id=proj.id,
            runtime_id=rt.id,
            status="RUNNING",
            pid=4321,
            started_at=utcnow() - timedelta(minutes=10),
        )
        session.add(dep)
        session.commit()
        session.refresh(dep)

        # Probe 1: establish healthy VM fingerprint + running deployment
        fake_jupyter.probe_handler = lambda _c, _code, _kid: ExecResult(
            stdout=_make_probe_payload(
                vm_marker="marker-original",
                vm_marker_created=True,
                vm_boot_id="boot-1",
                deployments={dep.id: {"status": "RUNNING", "pid": 4321, "alive": True}},
            ),
            exit_code=0,
        )
        asyncio.run(monitor.sample_runtime(session, rt))
        session.refresh(dep)
        assert dep.status == "RUNNING"

        # Probe 2: VM container silently wiped (/tmp/colab_console + /content reset -> new marker)
        fake_jupyter.probe_handler = lambda _c, _code, _kid: ExecResult(
            stdout=_make_probe_payload(
                vm_marker="marker-wiped-fresh",
                vm_marker_created=True,
                vm_boot_id="boot-1",
                deployments={},
            ),
            exit_code=0,
        )
        asyncio.run(monitor.sample_runtime(session, rt))
        session.refresh(dep)
        session.refresh(rt)

        assert dep.status == "LOST"
        assert "reset" in dep.error_message.lower()
        assert "重置" in rt.last_error or "reset" in rt.last_error.lower()
        alerts = session.exec(select(AlertEvent).where(AlertEvent.rule_type == "RUNTIME_LOST")).all()
        assert len(alerts) >= 1
        assert any(ev_type == "runtime_reset" for ev_type, _ in published_events)

        # Probe 3: new deployment + boot_id change also triggers reset detection
        dep2 = Deployment(
            project_id=proj.id,
            runtime_id=rt.id,
            status="RUNNING",
            pid=9876,
            started_at=utcnow() - timedelta(minutes=5),
        )
        session.add(dep2)
        session.commit()
        session.refresh(dep2)

        published_events.clear()
        fake_jupyter.probe_handler = lambda _c, _code, _kid: ExecResult(
            stdout=_make_probe_payload(
                vm_marker="marker-wiped-fresh",
                vm_marker_created=False,
                vm_boot_id="boot-2-new-vm",
                deployments={},
            ),
            exit_code=0,
        )
        asyncio.run(monitor.sample_runtime(session, rt))
        session.refresh(dep2)
        assert dep2.status == "LOST"
        assert any(ev_type == "runtime_reset" for ev_type, _ in published_events)


def test_reconcile_deployments_missing_status_json_marks_lost_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_env(tmp_path, monkeypatch, mode="live", oauth_configured=True)
    init_db()

    with Session(get_engine()) as session:
        _, rt = _seed_live_account_and_runtime(session)
        proj = Project(name="Missing Status Job", slug="missing-status-job", start_cmd="python train.py")
        session.add(proj)
        session.commit()
        session.refresh(proj)

        dep = Deployment(
            project_id=proj.id,
            runtime_id=rt.id,
            status="RUNNING",
            pid=2222,
            started_at=utcnow() - timedelta(minutes=2),
        )
        session.add(dep)
        session.commit()
        session.refresh(dep)

        # Default probe_ok=False preserves legacy behavior (does not mark LOST)
        asyncio.run(monitor._reconcile_deployments(session, rt, {}))
        session.refresh(dep)
        assert dep.status == "RUNNING"

        # With probe_ok=True and status_dir_exists=True: 1st miss tolerated, 2nd consecutive miss marks LOST
        asyncio.run(
            monitor._reconcile_deployments(session, rt, {}, probe_ok=True, status_dir_exists=True)
        )
        session.refresh(dep)
        assert dep.status == "RUNNING"

        asyncio.run(
            monitor._reconcile_deployments(session, rt, {}, probe_ok=True, status_dir_exists=True)
        )
        session.refresh(dep)
        assert dep.status == "LOST"

        # With probe_ok=True and status_dir_exists=False: immediately marks LOST on first probe
        dep2 = Deployment(
            project_id=proj.id,
            runtime_id=rt.id,
            status="RUNNING",
            pid=3333,
            started_at=utcnow() - timedelta(minutes=2),
        )
        session.add(dep2)
        session.commit()
        session.refresh(dep2)
        asyncio.run(
            monitor._reconcile_deployments(session, rt, {}, probe_ok=True, status_dir_exists=False)
        )
        session.refresh(dep2)
        assert dep2.status == "LOST"


# =============================================================================
# 6. proxy_url change clears monitor_session_id and flags SSE event
# =============================================================================


def test_proxy_url_change_clears_monitor_session_and_flags_sse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_env(tmp_path, monkeypatch, mode="live", oauth_configured=True)
    init_db()

    published: list[tuple[str, dict[str, Any]]] = []
    orig_publish = event_bus.publish_global

    async def _capture(event_type: str, data: dict[str, Any]) -> None:
        published.append((event_type, data))
        await orig_publish(event_type, data)

    monkeypatch.setattr(event_bus, "publish_global", _capture)

    fake_control = _FakeLiveControl(
        [_make_remote_runtime_response(url="https://rt-new-vm.prod.colab.dev", token="proxy-tok-v2")]
    )

    with Session(get_engine()) as session:
        _, rt = _seed_live_account_and_runtime(
            session,
            proxy_url="https://rt-old-vm.prod.colab.dev",
            monitor_session_id="sess-old",
        )
        refreshed = asyncio.run(
            token_refresher.refresh_single_runtime_token(session, rt, fake_control, "live")
        )
        assert refreshed.monitor_session_id == ""
        assert get_vault().decrypt_str(refreshed.enc_proxy_url) == "https://rt-new-vm.prod.colab.dev"
        refresh_events = [d for t, d in published if t == "runtime_token_refreshed"]
        assert len(refresh_events) == 1
        assert refresh_events[0]["proxy_url_changed"] is True


# =============================================================================
# 7. Files & kernels API retry on expired proxy token, NOT on genuine Jupyter 404
# =============================================================================


def test_files_and_kernels_api_retry_on_proxy_token_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_env(tmp_path, monkeypatch, mode="live", oauth_configured=True)
    from app.main import create_app

    app = create_app()
    fake_control = _FakeLiveControl([_make_remote_runtime_response()])
    fake_jupyter = _FakeLiveJupyter()

    def _files_handler(conn: RuntimeConnection, path: str):
        if conn.proxy_token == "proxy-tok-v1":
            raise ColabAPIError("proxy token expired", status_code=401, reason="PROXY_AUTH_EXPIRED")
        if path == "content/does-not-exist":
            raise ColabAPIError("No such file", status_code=404, reason="JUPYTER_NOT_FOUND")
        return [{"name": "ok.txt", "path": "content/ok.txt", "type": "file", "size": 5}]

    fake_jupyter.list_files_handler = _files_handler
    monkeypatch.setattr(registry, "live_control", fake_control)
    monkeypatch.setattr(registry, "live_jupyter", fake_jupyter)

    with TestClient(app) as tc:
        res_setup = tc.post(
            "/api/v1/users/auth/setup",
            json={"username": "admin1", "display_name": "Admin", "password": "AdminPassword123!"},
        )
        assert res_setup.status_code == 200
        with Session(get_engine()) as session:
            _, rt = _seed_live_account_and_runtime(session)
            rt_id = rt.id

        # 1) Expired proxy token -> auto-refreshes once and succeeds with 200
        r1 = tc.get(f"/api/v1/runtimes/{rt_id}/files?path=content")
        assert r1.status_code == 200, r1.text
        assert r1.json()[0]["name"] == "ok.txt"
        assert len(fake_control.refresh_calls) == 1

        # 2) Genuine Jupyter missing-path 404 -> must NOT call refresh_runtime_token again
        r2 = tc.get(f"/api/v1/runtimes/{rt_id}/files?path=content/does-not-exist")
        assert r2.status_code == 404
        assert len(fake_control.refresh_calls) == 1


# =============================================================================
# 8. Safe sparse Git sync preserves pre-existing files in workdir
# =============================================================================


def test_git_sync_preserves_existing_workdir_files_on_sparse_failure(tmp_path: Path):
    wd = tmp_path / "projects" / "my-proj"
    (wd / "sub").mkdir(parents=True)
    (wd / "user_checkpoint.pt").write_text("precious-weights", encoding="utf-8")
    (wd / "sub" / "notes.txt").write_text("keep-me", encoding="utf-8")

    script = deployer._build_git_sync_script(
        str(wd),
        "https://github.com/org/repo.git",
        "main",
        sparse_paths=["notebooks/run.ipynb"],
    )
    # Verify script syntax and no shell=True
    tree = ast.parse(script)
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "shell":
            assert isinstance(node.value, ast.Constant) and node.value.value is False

    # Fake git: fail sparse partial clone (exit 128), succeed on fallback full clone
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_git = bin_dir / "git"
    fake_git.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if '--filter=blob:none' in args:\n"
        "    print('server does not allow partial clone', file=sys.stderr)\n"
        "    sys.exit(128)\n"
        "if args and args[0] == 'clone':\n"
        "    dst = pathlib.Path(args[-1])\n"
        "    (dst / '.git').mkdir(parents=True, exist_ok=True)\n"
        "    (dst / 'sub').mkdir(parents=True, exist_ok=True)\n"
        "    (dst / 'train.py').write_text('print(1)\\n', encoding='utf-8')\n"
        "    (dst / 'sub' / 'helper.py').write_text('x = 1\\n', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_git.chmod(fake_git.stat().st_mode | stat.S_IEXEC)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr

    # Pre-existing files must still be intact alongside cloned repo files & .git
    assert (wd / "user_checkpoint.pt").read_text(encoding="utf-8") == "precious-weights"
    assert (wd / "sub" / "notes.txt").read_text(encoding="utf-8") == "keep-me"
    assert (wd / ".git").is_dir()
    assert (wd / "train.py").read_text(encoding="utf-8") == "print(1)\n"
    assert (wd / "sub" / "helper.py").read_text(encoding="utf-8") == "x = 1\n"
    # No stray staging directories left behind
    leftovers = [p for p in wd.parent.iterdir() if p.name.startswith(".git_sync_")]
    assert leftovers == []


# =============================================================================
# 9. Persisted provider_mode survives restart & upgrade; compose persists MOCK_ROOT_DIR
# =============================================================================


def test_provider_mode_persists_across_restart_and_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_env(tmp_path, monkeypatch, mode="mock", oauth_configured=True)
    from app.main import create_app

    # 1) Boot in mock mode, switch to live via API -> persisted in app_settings
    with TestClient(create_app()) as tc:
        res_setup = tc.post(
            "/api/v1/users/auth/setup",
            json={"username": "admin2", "display_name": "Admin", "password": "AdminPassword123!"},
        )
        assert res_setup.status_code == 200
        sw = tc.post("/api/v1/auth/mode", json={"mode": "live"})
        assert sw.status_code == 200
        assert sw.json()["mode"] == "live"

    # 2) Simulate container restart (COLAB_CONSOLE_MODE still 'mock', in-memory registry reset to 'mock')
    reset_engine()
    registry._mode = "mock"
    with TestClient(create_app()) as tc2:
        login = tc2.post(
            "/api/v1/users/auth/login",
            json={"username": "admin2", "password": "AdminPassword123!"},
        )
        assert login.status_code == 200
        st = tc2.get("/api/v1/auth/status")
        assert st.status_code == 200
        assert st.json()["mode"] == "live"

        # Explicitly switching back to mock also persists across restart
        sw_back = tc2.post("/api/v1/auth/mode", json={"mode": "mock"})
        assert sw_back.status_code == 200
        assert sw_back.json()["mode"] == "mock"

    reset_engine()
    registry._mode = "live"
    with TestClient(create_app()) as tc3:
        login = tc3.post(
            "/api/v1/users/auth/login",
            json={"username": "admin2", "password": "AdminPassword123!"},
        )
        assert login.status_code == 200
        assert tc3.get("/api/v1/auth/status").json()["mode"] == "mock"

    # 3) Upgrade path: no app_settings row, but existing live OAuthAccount -> auto-restores live
    with Session(get_engine()) as session:
        setting = session.get(AppSetting, "provider_mode")
        if setting:
            session.delete(setting)
        _seed_live_account_and_runtime(session)

    reset_engine()
    registry._mode = "mock"
    with TestClient(create_app()) as tc4:
        login = tc4.post(
            "/api/v1/users/auth/login",
            json={"username": "admin2", "password": "AdminPassword123!"},
        )
        assert login.status_code == 200
        assert tc4.get("/api/v1/auth/status").json()["mode"] == "live"


def test_docker_compose_persists_mock_root_under_app_data():
    compose_path = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    content = compose_path.read_text(encoding="utf-8")
    assert "MOCK_ROOT_DIR=${MOCK_ROOT_DIR:-/app/data/mock-runtimes}" in content
    assert "NEXT_PUBLIC_API_BASE_URL" in content
