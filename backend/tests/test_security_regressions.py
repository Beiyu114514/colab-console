import ast
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect

from app.api.v1.users import _client_ip
from app.core.config import get_settings
from app.core.crypto import reset_vault
from app.core.db import reset_engine
from app.core.security import login_rate_limiter
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.deployer import (
    _build_checkpoint_restore_script,
    _build_checkpoint_sync_script,
    _build_git_sync_script,
    validate_checkpoint_dir,
    validate_checkpoint_target_uri,
    validate_git_branch,
    validate_git_repo_url,
)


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
    monkeypatch.delenv("ALLOW_MOCK_LOCAL_EXEC", raising=False)
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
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
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("LOGIN_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_KEYS", "10000")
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


def _bootstrap_admin(tc: TestClient) -> None:
    res = tc.post(
        "/api/v1/users/auth/setup",
        json={
            "username": "secadmin",
            "display_name": "Security Admin",
            "password": "AdminPassword123!",
        },
    )
    assert res.status_code == 200


# =============================================================================
# Critical #1: Mock local execution disabled by default & host env isolation
# =============================================================================


def test_mock_local_exec_disabled_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)

        rts = tc.get("/api/v1/runtimes").json()
        assert len(rts) >= 1
        rt_id = rts[0]["id"]

        # Safe synthetic sampling still works without spawning host subprocesses
        sample = tc.post(f"/api/v1/runtimes/{rt_id}/sample")
        assert sample.status_code == 200
        assert sample.json()["gpu_mem_total_mb"] > 0

        # Arbitrary code execution in mock mode is blocked by default
        ex = tc.post(f"/api/v1/runtimes/{rt_id}/execute", json={"code": "print('pwn')"})
        assert ex.status_code == 403
        assert ex.json()["reason"] == "MOCK_LOCAL_EXEC_DISABLED"

        # Project deployment in mock mode is blocked by default
        projects = tc.get("/api/v1/projects").json()
        dep = tc.post(f"/api/v1/projects/{projects[0]['id']}/deploy", json={})
        assert dep.status_code == 403
        assert dep.json()["reason"] == "MOCK_LOCAL_EXEC_DISABLED"

        # WebSocket PTY terminal in mock mode is blocked by default
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with tc.websocket_connect(
                f"/api/v1/runtimes/{rt_id}/terminal",
                headers={"Origin": "https://console.example.com"},
            ):
                pass
        assert exc_info.value.code == 4403


def test_mock_exec_and_pty_do_not_leak_host_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    secret_env = {
        "ALLOW_MOCK_LOCAL_EXEC": "true",
        "MASTER_KEY": "super-secret-master-key-value",
        "GOOGLE_CLIENT_SECRET": "super-secret-google-oauth-secret",
        "INITIAL_ADMIN_USERNAME": "secadmin",
        "INITIAL_ADMIN_PASSWORD": "SuperSecretInitPassword!",
        "CUSTOM_HOST_SECRET": "host-only-credential-999",
    }
    app = _make_app(tmp_path, monkeypatch, extra_env=secret_env)
    with TestClient(app) as tc:
        login = tc.post(
            "/api/v1/users/auth/login",
            json={"username": "secadmin", "password": "SuperSecretInitPassword!"},
        )
        assert login.status_code == 200
        rt_id = tc.get("/api/v1/runtimes").json()[0]["id"]

        # 1) Quick Python execution must not inherit host secrets
        res = tc.post(
            f"/api/v1/runtimes/{rt_id}/execute",
            json={"code": "import json, os; print(json.dumps(dict(os.environ)))"},
        )
        assert res.status_code == 200
        child_env = json.loads(res.json()["stdout"])
        for secret_key in ("MASTER_KEY", "GOOGLE_CLIENT_SECRET", "INITIAL_ADMIN_PASSWORD", "CUSTOM_HOST_SECRET"):
            assert secret_key not in child_env
        assert str(tmp_path / "mock_fs") in child_env["HOME"]
        assert str(tmp_path / "mock_fs") in child_env["TMPDIR"]

        # 2) Mock PTY bash shell must not inherit host secrets
        with tc.websocket_connect(
            f"/api/v1/runtimes/{rt_id}/terminal",
            headers={"Origin": "https://console.example.com"},
        ) as ws:
            ws.receive_json()  # banner
            ws.send_json({"type": "input", "data": "env; echo ENV_DUMP_DONE\n"})
            collected = ""
            for _ in range(30):
                msg = ws.receive_json()
                collected += msg.get("data", "")
                if "ENV_DUMP_DONE" in collected:
                    break
            assert "ENV_DUMP_DONE" in collected
            assert "super-secret-master-key-value" not in collected
            assert "super-secret-google-oauth-secret" not in collected
            assert "SuperSecretInitPassword!" not in collected
            assert "host-only-credential-999" not in collected


# =============================================================================
# Critical #2: WebSocket CSWSH Origin Validation
# =============================================================================


def test_websocket_terminal_origin_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch, extra_env={"ALLOW_MOCK_LOCAL_EXEC": "true"})
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        rt_id = tc.get("/api/v1/runtimes").json()[0]["id"]

        # Cross-site Origin must be rejected
        for bad_headers in (
            {"Origin": "https://evil.attacker.example"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with tc.websocket_connect(f"/api/v1/runtimes/{rt_id}/terminal", headers=bad_headers):
                    pass
            assert exc_info.value.code == 4403

        # Allowed Origin succeeds
        with tc.websocket_connect(
            f"/api/v1/runtimes/{rt_id}/terminal",
            headers={"Origin": "https://console.example.com"},
        ) as ws:
            banner = ws.receive_json()
            assert banner["type"] == "output"


# =============================================================================
# Critical #3: XFF spoofing bypass & LoginRateLimiter memory DoS
# =============================================================================


def test_login_rate_limit_blocks_xff_spoofing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        assert tc.post("/api/v1/users/auth/logout").status_code == 200

        # Attacker rotates forged X-Forwarded-For on every failed attempt
        for i in range(5):
            r = tc.post(
                "/api/v1/users/auth/login",
                json={"username": "secadmin", "password": "wrong-password"},
                headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
            )
            assert r.status_code == 401

        # 6th attempt with yet another forged XFF and correct password must still be locked
        locked = tc.post(
            "/api/v1/users/auth/login",
            json={"username": "secadmin", "password": "AdminPassword123!"},
            headers={"X-Forwarded-For": "198.51.100.99"},
        )
        assert locked.status_code == 429


def test_client_ip_trusted_proxy_rightmost_untrusted_hop(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1,10.0.0.0/8")
    get_settings.cache_clear()

    def _req(peer: str, xff: str = "") -> Request:
        headers = [(b"x-forwarded-for", xff.encode())] if xff else []
        return Request({"type": "http", "client": (peer, 12345), "headers": headers})

    # Behind trusted proxy: client prepended fake 9.9.9.9, proxy appended real 203.0.113.42, internal hop 10.1.2.3
    assert _client_ip(_req("127.0.0.1", "9.9.9.9, 203.0.113.42, 10.1.2.3")) == "203.0.113.42"
    # Direct untrusted client spoofing XFF: must ignore XFF and return peer IP
    assert _client_ip(_req("198.51.100.7", "1.2.3.4")) == "198.51.100.7"
    get_settings.cache_clear()


def test_login_rate_limiter_bounded_memory_and_ip_spray(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_KEYS", "32")
    monkeypatch.setenv("LOGIN_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS", "5")
    get_settings.cache_clear()
    login_rate_limiter.clear_all()

    # Checking non-existent keys must not leak empty entries
    assert login_rate_limiter.check_locked("10.1.1.1", "ghost") is None
    assert len(login_rate_limiter._failures) == 0

    # Flooding 500 distinct keys stays capped at LOGIN_RATE_LIMIT_MAX_KEYS
    for i in range(500):
        login_rate_limiter.record_failure(f"198.51.{i // 256}.{i % 256}", f"user_{i}")
    assert len(login_rate_limiter._failures) <= 32

    # Username spraying from a single IP triggers IP-level lockout
    login_rate_limiter.clear_all()
    for i in range(20):
        login_rate_limiter.record_failure("203.0.113.55", f"spray_user_{i}")
    assert login_rate_limiter.check_locked("203.0.113.55", "brand_new_target") is not None

    login_rate_limiter.clear_all()
    get_settings.cache_clear()


# =============================================================================
# Critical #4: Git sync Python injection / SyntaxError / git option injection
# =============================================================================


def test_git_sync_validation_and_safe_argv_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Special characters like ? & in valid URLs must produce valid Python without shell=True
    script = _build_git_sync_script(
        str(tmp_path / "work"),
        "https://github.com/org/repo.git?ref=1&token=abc",
        "feature/foo+bar",
    )
    tree = ast.parse(script)
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "shell":
            assert isinstance(node.value, ast.Constant) and node.value.value is False

    # Stub `git` binary to verify exact argv passed without shell interpretation
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_log = tmp_path / "git_argv.json"
    fake_git = bin_dir / "git"
    fake_git.write_text(
        f"#!{sys.executable}\n"
        f"import json, sys\n"
        f"open({str(argv_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    fake_git.chmod(fake_git.stat().st_mode | stat.S_IEXEC)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    recorded = json.loads(argv_log.read_text(encoding="utf-8"))
    assert recorded == [
        "clone",
        "--depth",
        "1",
        "--branch",
        "feature/foo+bar",
        "--",
        "https://github.com/org/repo.git?ref=1&token=abc",
        str(tmp_path / "work"),
    ]

    # Malicious URLs & branches must be rejected
    for bad_url in (
        "--upload-pack=id",
        "ext::sh -c id",
        "file:///etc/passwd",
        "https://github.com/org/repo.git; id",
        "https://github.com/org/repo.git\nmalicious",
    ):
        with pytest.raises(ColabAPIError) as exc:
            validate_git_repo_url(bad_url)
        assert exc.value.status_code == 400

    for bad_branch in (
        "+__import__('os').system('id')+",
        "--upload-pack=id",
        "main;id",
        "main..other",
        "feat$(id)",
    ):
        with pytest.raises(ColabAPIError) as exc:
            validate_git_branch(bad_branch)
        assert exc.value.status_code == 400

    # API rejects malicious Git project creation
    app = _make_app(tmp_path / "api", monkeypatch, extra_env={"ALLOW_MOCK_LOCAL_EXEC": "true"})
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        res = tc.post(
            "/api/v1/projects",
            json={
                "name": "Evil Git Project",
                "kind": "JOB",
                "source_type": "GIT",
                "repo_url": "https://github.com/org/repo.git",
                "branch": "+print(123)+",
                "start_cmd": "python3 main.py",
            },
        )
        assert res.status_code == 400
        assert res.json()["reason"] == "INVALID_GIT_BRANCH"


# =============================================================================
# Critical #5: Checkpoint shell injection & workspace path traversal
# =============================================================================


def test_checkpoint_validation_and_safe_sync_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Path traversal and absolute paths rejected
    for bad_dir in ("/etc", "../../data", "ckpts/../../secret", "C:\\windows", "."):
        with pytest.raises(ColabAPIError) as exc:
            validate_checkpoint_dir(bad_dir)
        assert exc.value.status_code == 400

    for bad_target in (
        "/etc/cron.d/pwn",
        "/content/../../app/data",
        "--recursive",
        "file:///etc/passwd",
        "s3://bucket/a\nid",
    ):
        with pytest.raises(ColabAPIError) as exc:
            validate_checkpoint_target_uri(bad_target)
        assert exc.value.status_code == 400

    # Sync & restore scripts must never use shell=True
    for script in (
        _build_checkpoint_sync_script("/content/projects/demo", "ckpts", "s3://my-bucket/dir;touch_pwn"),
        _build_checkpoint_restore_script("/content/projects/demo", "ckpts", "gs://my-bucket/dir;touch_pwn"),
    ):
        tree = ast.parse(script)
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "shell":
                assert isinstance(node.value, ast.Constant) and node.value.value is False

    # Stub `aws` CLI and prove shell metacharacters in s3 URI are NOT executed by a shell
    work_dir = tmp_path / "work"
    (work_dir / "ckpts").mkdir(parents=True)
    (work_dir / "ckpts" / "step1.json").write_text("{}", encoding="utf-8")
    pwn_marker = tmp_path / "pwned_marker"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws_argv = tmp_path / "aws_argv.json"
    fake_aws = bin_dir / "aws"
    fake_aws.write_text(
        f"#!{sys.executable}\n"
        f"import json, sys\n"
        f"open({str(aws_argv)!r}, 'w').write(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    fake_aws.chmod(fake_aws.stat().st_mode | stat.S_IEXEC)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

    injected_dst = f"s3://my-bucket/path;touch {pwn_marker}"
    sync_script = _build_checkpoint_sync_script(str(work_dir), "ckpts", injected_dst)
    proc = subprocess.run([sys.executable, "-c", sync_script], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert not pwn_marker.exists()
    assert json.loads(aws_argv.read_text(encoding="utf-8")) == [
        "s3",
        "sync",
        str((work_dir / "ckpts").resolve()),
        injected_dst,
    ]

    # Symlink inside workspace escaping outside workdir must be blocked at runtime
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    symlink_ckpt = work_dir / "escape_link"
    symlink_ckpt.symlink_to(outside_dir)
    escape_script = _build_checkpoint_sync_script(str(work_dir), "escape_link", str(tmp_path / "dst"))
    proc_escape = subprocess.run([sys.executable, "-c", escape_script], capture_output=True, text=True)
    assert proc_escape.returncode != 0
    assert "escapes project workspace" in proc_escape.stderr

    # API rejects malicious checkpoint_dir / checkpoint_target_uri on create & patch
    app = _make_app(tmp_path / "api", monkeypatch, extra_env={"ALLOW_MOCK_LOCAL_EXEC": "true"})
    with TestClient(app) as tc:
        _bootstrap_admin(tc)
        bad_create = tc.post(
            "/api/v1/projects",
            json={
                "name": "Bad Checkpoint Project",
                "kind": "JOB",
                "source_type": "INLINE",
                "inline_script": "print(1)",
                "start_cmd": "python3 main.py",
                "checkpoint_dir": "/etc",
                "checkpoint_target_uri": "/content/backup",
            },
        )
        assert bad_create.status_code == 400
        assert bad_create.json()["reason"] == "INVALID_CHECKPOINT_DIR"

        bad_target = tc.post(
            "/api/v1/projects",
            json={
                "name": "Bad Target Project",
                "kind": "JOB",
                "source_type": "INLINE",
                "inline_script": "print(1)",
                "start_cmd": "python3 main.py",
                "checkpoint_dir": "ckpts",
                "checkpoint_target_uri": "/etc/passwd",
            },
        )
        assert bad_target.status_code == 400
        assert bad_target.json()["reason"] == "INVALID_CHECKPOINT_TARGET"
