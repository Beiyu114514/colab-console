import json
from pathlib import Path
import time

from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from app.core.config import get_settings
from app.core.crypto import reset_vault
from app.core.db import reset_engine
from app.core.security import login_rate_limiter
from app.providers.registry import registry


@pytest.fixture()
def app_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    mock_root = tmp_path / "mock_fs"
    db_file = data_dir / "test.db"

    monkeypatch.setenv("COLAB_CONSOLE_MODE", "mock")
    monkeypatch.setenv("ALLOW_MOCK_LOCAL_EXEC", "true")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MOCK_ROOT_DIR", str(mock_root))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "")
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "")
    monkeypatch.setenv("MONITOR_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("LOGIN_LOCKOUT_SECONDS", "60")

    get_settings.cache_clear()
    reset_vault()
    reset_engine()
    login_rate_limiter.clear_all()
    registry._mode = "mock"
    registry.mock_control._runtimes.clear()
    registry.mock_control._operations.clear()

    from app.main import create_app

    app = create_app()
    yield app

    reset_engine()
    reset_vault()
    login_rate_limiter.clear_all()
    get_settings.cache_clear()


@pytest.fixture()
def anon_client(app_factory):
    with TestClient(app_factory) as tc:
        yield tc


@pytest.fixture()
def client(app_factory):
    """Authenticated admin TestClient (with HttpOnly session cookie + Bearer header)."""
    with TestClient(app_factory) as tc:
        setup = tc.post(
            "/api/v1/users/auth/setup",
            json={
                "username": "rootadmin",
                "display_name": "Root Admin",
                "password": "AdminPassword123!",
            },
        )
        assert setup.status_code == 200
        yield tc


def test_unauthenticated_blocked_setup_lock_and_bruteforce(anon_client: TestClient):
    # Public health & bootstrap status work without auth
    assert anon_client.get("/healthz").status_code == 200
    st = anon_client.get("/api/v1/users/auth/status").json()
    assert st["setup_required"] is True
    assert st["authenticated"] is False

    # Protected routes reject unauthenticated callers with 401
    assert anon_client.get("/api/v1/runtimes").status_code == 401
    assert anon_client.get("/api/v1/projects").status_code == 401
    assert anon_client.get("/api/v1/dashboard/summary").status_code == 401

    # Complete one-time admin bootstrap
    setup = anon_client.post(
        "/api/v1/users/auth/setup",
        json={"username": "boss", "display_name": "Boss", "password": "StrongPassword99!"},
    )
    assert setup.status_code == 200
    assert setup.json()["user"]["role"] == "admin"

    # Second setup attempt is permanently locked (403)
    again = anon_client.post(
        "/api/v1/users/auth/setup",
        json={"username": "hacker", "password": "StrongPassword99!"},
    )
    assert again.status_code == 403

    # Logout and verify session revoked immediately
    assert anon_client.post("/api/v1/users/auth/logout").status_code == 200
    assert anon_client.get("/api/v1/runtimes").status_code == 401

    # Brute-force protection locks after 5 consecutive failures
    for _ in range(5):
        r = anon_client.post(
            "/api/v1/users/auth/login",
            json={"username": "boss", "password": "wrong-password"},
        )
        assert r.status_code == 401
    locked = anon_client.post(
        "/api/v1/users/auth/login",
        json={"username": "boss", "password": "StrongPassword99!"},
    )
    assert locked.status_code == 429


def test_multi_user_rbac_and_session_revocation(client: TestClient, app_factory):
    # Admin creates an operator and a viewer
    op_user = client.post(
        "/api/v1/users",
        json={
            "username": "alice_op",
            "display_name": "Alice Operator",
            "password": "OperatorPass123!",
            "role": "operator",
            "is_active": True,
        },
    )
    assert op_user.status_code == 200
    op_id = op_user.json()["id"]

    vw_user = client.post(
        "/api/v1/users",
        json={
            "username": "bob_viewer",
            "display_name": "Bob Viewer",
            "password": "ViewerPass123!",
            "role": "viewer",
            "is_active": True,
        },
    )
    assert vw_user.status_code == 200

    # Last active admin protection: cannot demote or disable self
    admin_id = client.get("/api/v1/users/auth/status").json()["user"]["id"]
    assert client.patch(f"/api/v1/users/{admin_id}", json={"role": "operator"}).status_code == 400
    assert client.patch(f"/api/v1/users/{admin_id}", json={"is_active": False}).status_code == 400
    assert client.delete(f"/api/v1/users/{admin_id}").status_code == 400

    seeded_rt_id = client.get("/api/v1/runtimes").json()[0]["id"]

    # Viewer client: read allowed, write & terminal forbidden
    with TestClient(app_factory) as viewer_tc:
        res = viewer_tc.post(
            "/api/v1/users/auth/login",
            json={"username": "bob_viewer", "password": "ViewerPass123!"},
        )
        assert res.status_code == 200
        assert viewer_tc.get("/api/v1/dashboard/summary").status_code == 200
        assert viewer_tc.get("/api/v1/runtimes").status_code == 200
        assert viewer_tc.get("/api/v1/projects").status_code == 200
        assert viewer_tc.get(f"/api/v1/runtimes/{seeded_rt_id}/files?path=content").status_code == 200

        # Blocked write / exec / admin operations
        assert (
            viewer_tc.post(
                "/api/v1/runtimes",
                json={"display_name": "nope", "variant": "VARIANT_CPU", "accelerator": "", "shape": "SHAPE_STANDARD"},
            ).status_code
            == 403
        )
        assert viewer_tc.post(f"/api/v1/runtimes/{seeded_rt_id}/execute", json={"code": "print(1)"}).status_code == 403
        assert viewer_tc.get("/api/v1/users").status_code == 403
        assert viewer_tc.post("/api/v1/auth/mode", json={"mode": "mock"}).status_code == 403

        # WebSocket terminal rejected for viewer
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with viewer_tc.websocket_connect(f"/api/v1/runtimes/{seeded_rt_id}/terminal"):
                pass
        assert exc_info.value.code == 4403

    # Operator client: can execute & manage projects, cannot access admin user/mode/alert mutation APIs
    with TestClient(app_factory) as op_tc:
        res = op_tc.post(
            "/api/v1/users/auth/login",
            json={"username": "alice_op", "password": "OperatorPass123!"},
        )
        assert res.status_code == 200
        op_token = res.json()["access_token"]
        assert op_tc.post(f"/api/v1/runtimes/{seeded_rt_id}/execute", json={"code": "print(9)"}).status_code == 200
        assert op_tc.get("/api/v1/users").status_code == 403
        assert op_tc.post("/api/v1/auth/mode", json={"mode": "mock"}).status_code == 403
        assert (
            op_tc.post(
                "/api/v1/alerts/rules",
                json={"name": "op-no", "rule_type": "JOB_FAILED", "threshold": 1, "webhook_url": "", "enabled": True},
            ).status_code
            == 403
        )

        # Operator changes own password -> old token must be revoked immediately
        chg = op_tc.post(
            "/api/v1/users/auth/change-password",
            json={"current_password": "OperatorPass123!", "new_password": "NewOperatorPass456!"},
        )
        assert chg.status_code == 200
        assert (
            TestClient(app_factory).get(
                "/api/v1/runtimes",
                headers={"Authorization": f"Bearer {op_token}"},
            ).status_code
            == 401
        )

        # Admin disables operator -> operator is kicked out immediately
        assert client.patch(f"/api/v1/users/{op_id}", json={"is_active": False}).status_code == 200
        assert op_tc.get("/api/v1/runtimes").status_code == 401


def test_status_specs_and_mode_guard(client: TestClient):
    res = client.get("/healthz")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"

    st = client.get("/api/v1/auth/status").json()
    assert st["authenticated"] is True
    assert st["subscription_tier"] == "SUBSCRIPTION_TIER_PRO_PLUS"

    # Switching to live without OAuth creds must fail cleanly
    live_res = client.post("/api/v1/auth/mode", json={"mode": "live"})
    assert live_res.status_code == 400
    assert live_res.json()["reason"] == "OAUTH_NOT_CONFIGURED"

    specs = client.get("/api/v1/specs").json()
    assert any(s["accelerator"] == "T4" and s["eligible"] for s in specs)
    assert any(s["accelerator"] == "H100" for s in specs)


def test_runtime_lifecycle_token_refresh_and_metrics(client: TestClient):
    rts = client.get("/api/v1/runtimes").json()
    assert len(rts) >= 1
    first = rts[0]
    assert first["status"] == "READY"
    assert first["token_ttl_seconds"] > 3000

    created = client.post(
        "/api/v1/runtimes",
        json={
            "display_name": "a100-train-node",
            "variant": "VARIANT_GPU",
            "accelerator": "A100",
            "shape": "SHAPE_HIGHMEM",
        },
    ).json()
    assert created["status"] == "READY"
    assert created["accelerator"] == "A100"
    rid = created["id"]

    refreshed = client.post(f"/api/v1/runtimes/{rid}/refresh-token").json()
    assert refreshed["status"] == "READY"
    assert refreshed["token_ttl_seconds"] > 3500

    sample = client.post(f"/api/v1/runtimes/{rid}/sample").json()
    assert sample["gpu_mem_total_mb"] == 40 * 1024
    history = client.get(f"/api/v1/runtimes/{rid}/metrics?minutes=30").json()
    assert len(history) >= 1

    ex = client.post(f"/api/v1/runtimes/{rid}/execute", json={"code": "print(6 * 7)"}).json()
    assert ex["exit_code"] == 0
    assert "42" in ex["stdout"]

    kernels = client.get(f"/api/v1/runtimes/{rid}/kernels").json()
    assert len(kernels) >= 1
    assert client.delete(f"/api/v1/runtimes/{rid}/kernels/{kernels[0]['id']}").status_code == 200

    assert client.delete(f"/api/v1/runtimes/{rid}").status_code == 200
    assert client.get(f"/api/v1/runtimes/{rid}").status_code == 404


def test_job_deploy_scheduler_reuse_and_checkpoint(client: TestClient):
    proj = client.post(
        "/api/v1/projects",
        json={
            "name": "Fast Smoke Trainer",
            "kind": "JOB",
            "source_type": "INLINE",
            "inline_script": (
                "import os, json\n"
                "os.makedirs('ckpts', exist_ok=True)\n"
                "with open('ckpts/epoch1.json', 'w') as f:\n"
                "    json.dump({'loss': 0.123, 'token': os.environ.get('API_SECRET')}, f)\n"
                "print('TRAIN_DONE_OK', flush=True)\n"
            ),
            "start_cmd": "python3 -u main.py",
            "preferred_variant": "VARIANT_GPU",
            "preferred_accelerator": "T4",
            "checkpoint_dir": "ckpts",
            "checkpoint_target_uri": "/content/ckpt_backup/smoke",
            "env_vars": {"API_SECRET": "super-secret-value"},
        },
    ).json()
    assert proj["env_keys"] == ["API_SECRET"]
    assert "super-secret-value" not in json.dumps(proj)

    seeded_rt_id = client.get("/api/v1/runtimes").json()[0]["id"]
    dep = client.post(f"/api/v1/projects/{proj['id']}/deploy", json={}).json()
    assert dep["runtime_id"] == seeded_rt_id
    assert "reused_matching_runtime" in dep["trigger_reason"]

    dep_id = dep["id"]
    final_status = ""
    for _ in range(25):
        time.sleep(0.25)
        client.post(f"/api/v1/runtimes/{seeded_rt_id}/sample")
        d = client.get(f"/api/v1/deployments/{dep_id}").json()
        final_status = d["status"]
        if final_status in ("SUCCEEDED", "FAILED"):
            break
    assert final_status == "SUCCEEDED"

    logs = client.get(f"/api/v1/deployments/{dep_id}/logs").json()
    assert "TRAIN_DONE_OK" in logs["content"]

    ckpt = client.post(f"/api/v1/deployments/{dep_id}/checkpoint")
    assert ckpt.status_code == 200
    assert "Synced" in ckpt.json()["message"]

    redep = client.post(
        f"/api/v1/deployments/{dep_id}/redeploy?force_new_runtime=true&restore_checkpoint=true"
    ).json()
    assert redep["runtime_id"] != seeded_rt_id
    assert "provisioned_new_runtime" in redep["trigger_reason"]


def test_service_deploy_health_and_stop(client: TestClient):
    proj = client.post(
        "/api/v1/projects",
        json={
            "name": "Test Health API",
            "kind": "SERVICE",
            "source_type": "INLINE",
            "inline_script": (
                "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                "class H(BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
                "    def log_message(self, *a): pass\n"
                "HTTPServer(('127.0.0.1', 18991), H).serve_forever()\n"
            ),
            "start_cmd": "python3 -u main.py",
            "preferred_variant": "VARIANT_GPU",
            "preferred_accelerator": "T4",
            "health_port": 18991,
            "health_path": "/health",
            "enable_tunnel": True,
        },
    ).json()
    dep = client.post(f"/api/v1/projects/{proj['id']}/deploy", json={}).json()
    rt_id = dep["runtime_id"]
    dep_id = dep["id"]

    healthy = False
    pub_url = ""
    for _ in range(25):
        time.sleep(0.3)
        client.post(f"/api/v1/runtimes/{rt_id}/sample")
        d = client.get(f"/api/v1/deployments/{dep_id}").json()
        if d["health_status"] == "healthy" and d["public_url"]:
            healthy = True
            pub_url = d["public_url"]
            break
    assert healthy is True
    assert "18991" in pub_url

    stopped = client.post(f"/api/v1/deployments/{dep_id}/stop").json()
    assert stopped["status"] == "STOPPED"


def test_files_upload_range_download_and_terminal_ws(client: TestClient):
    rt_id = client.get("/api/v1/runtimes").json()[0]["id"]

    assert client.post(f"/api/v1/runtimes/{rt_id}/files/mkdir", json={"path": "content/models"}).status_code == 200

    payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    up = client.post(
        f"/api/v1/runtimes/{rt_id}/files/upload",
        data={"directory": "content/models"},
        files={"file": ("weights.bin", payload, "application/octet-stream")},
    )
    assert up.status_code == 200
    assert up.json()["path"] == "content/models/weights.bin"

    listing = client.get(f"/api/v1/runtimes/{rt_id}/files?path=content/models").json()
    assert any(item["name"] == "weights.bin" and item["size"] == len(payload) for item in listing)

    dl = client.get(
        f"/api/v1/runtimes/{rt_id}/files/download?path=content/models/weights.bin",
        headers={"Range": "bytes=10-19"},
    )
    assert dl.status_code == 206
    assert dl.content == b"ABCDEFGHIJ"

    assert client.delete(f"/api/v1/runtimes/{rt_id}/files?path=content/models/weights.bin").status_code == 200

    with client.websocket_connect(f"/api/v1/runtimes/{rt_id}/terminal") as ws:
        banner = ws.receive_json()
        assert banner["type"] == "output"
        ws.send_json({"type": "resize", "cols": 100, "rows": 30})
        ws.send_json({"type": "input", "data": "echo COLAB_PTY_WORKS\n"})
        collected = ""
        for _ in range(15):
            msg = ws.receive_json()
            collected += msg.get("data", "")
            if "COLAB_PTY_WORKS" in collected:
                break
        assert "COLAB_PTY_WORKS" in collected


def test_dashboard_summary_and_alerts(client: TestClient):
    summary = client.get("/api/v1/dashboard/summary").json()
    assert summary["ready_runtimes"] >= 1
    assert summary["total_projects"] >= 2

    rule = client.post(
        "/api/v1/alerts/rules",
        json={
            "name": "Custom Webhook Alert",
            "rule_type": "HEALTH_FAILED",
            "threshold": 1.0,
            "webhook_url": "",
            "enabled": True,
        },
    ).json()
    assert rule["rule_type"] == "HEALTH_FAILED"

    toggled = client.patch(f"/api/v1/alerts/rules/{rule['id']}", json={"enabled": False}).json()
    assert toggled["enabled"] is False
    assert client.delete(f"/api/v1/alerts/rules/{rule['id']}").status_code == 200
