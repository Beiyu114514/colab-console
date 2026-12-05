import base64
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlmodel import Session

from app.core.config import get_settings
from app.core.crypto import get_vault, reset_vault
from app.core.db import get_engine, reset_engine
from app.core.security import login_rate_limiter
from app.models.entities import Project, RecipeSyncState, utcnow
from app.providers.registry import registry
from app.services import notebook_runner
from app.services.recipes import (
    ISI_REPO_GIT_URL,
    ISI_SYNC_STATE_ID,
    _load_raw_catalog,
    run_recipe_auto_sync_pass,
    sync_recipes_from_upstream,
)


@pytest.fixture()
def recipe_app_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    mock_root = tmp_path / "mock_fs"
    db_file = data_dir / "test_recipes.db"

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

    get_settings.cache_clear()
    reset_vault()
    reset_engine()
    login_rate_limiter.clear_all()
    registry._mode = "mock"
    registry.mock_control._runtimes.clear()
    registry.mock_control._operations.clear()

    from app.main import create_app

    app = create_app()
    yield app, mock_root

    reset_engine()
    reset_vault()
    login_rate_limiter.clear_all()
    get_settings.cache_clear()


@pytest.fixture()
def client(recipe_app_factory):
    app, _ = recipe_app_factory
    with TestClient(app) as tc:
        res = tc.post(
            "/api/v1/users/auth/setup",
            json={
                "username": "recipeadmin",
                "display_name": "Recipe Admin",
                "password": "AdminPassword123!",
            },
        )
        assert res.status_code == 200
        yield tc


def test_catalog_integrity_and_filters(client: TestClient):
    raw = _load_raw_catalog()
    assert len(raw) == 72
    ids = [r["id"] for r in raw]
    assert len(ids) == len(set(ids))

    for r in raw:
        assert r["source_repo"] == ISI_REPO_GIT_URL
        assert r["notebook_path"].endswith(".ipynb")
        assert not r["notebook_path"].startswith("/")
        assert ".." not in r["notebook_path"].split("/")
        assert r["source_url"].startswith("https://github.com/Isi-dev/Google-Colab_Notebooks/blob/main/")
        if r["launch_mode"] == "comfyui":
            assert r["kind"] == "SERVICE"
            assert r["health_port"] == 8188
            assert r["health_path"] == "/system_stats"
            assert r["enable_tunnel"] is True
        elif r["launch_mode"] == "gradio":
            assert r["kind"] == "SERVICE"
            assert r["health_port"] == 7860
            assert r["enable_tunnel"] is True
        else:
            assert r["kind"] == "JOB"
            assert r["health_port"] is None
            assert r["enable_tunnel"] is False

    # API list + filters
    full = client.get("/api/v1/recipes")
    assert full.status_code == 200
    body = full.json()
    assert body["total"] == 72
    assert body["filtered"] == 72
    assert body["service_count"] == 20
    assert body["job_count"] == 52
    assert body["featured_count"] >= 10
    assert len(body["categories"]) == 7

    comfy_only = client.get("/api/v1/recipes?launch_mode=comfyui").json()
    assert comfy_only["filtered"] == 19
    assert all(i["launch_mode"] == "comfyui" for i in comfy_only["items"])

    search_ltx = client.get("/api/v1/recipes?q=LTX-2.3").json()
    assert search_ltx["filtered"] >= 2
    assert any(i["id"] == "isi-comfyui-ltx2-3-ti2v" for i in search_ltx["items"])

    l4_minimax = client.get("/api/v1/recipes?category=minimax&accelerator=L4").json()
    assert l4_minimax["filtered"] >= 5
    assert all(i["category"] == "minimax" and i["recommended_accelerator"] == "L4" for i in l4_minimax["items"])

    detail = client.get("/api/v1/recipes/isi-comfyui-ltx2-3-ti2v")
    assert detail.status_code == 200
    assert len(detail.json()["workflow_files"]) == 5

    missing = client.get("/api/v1/recipes/does-not-exist")
    assert missing.status_code == 404


def test_recipes_auth_and_rbac(recipe_app_factory):
    app, _ = recipe_app_factory
    with TestClient(app) as anon:
        assert anon.get("/api/v1/recipes").status_code == 401
        assert anon.get("/api/v1/recipes/isi-comfyui-ltx2-3-ti2v").status_code == 401
        assert anon.post("/api/v1/recipes/isi-comfyui-ltx2-3-ti2v/launch", json={}).status_code == 401

        assert (
            anon.post(
                "/api/v1/users/auth/setup",
                json={"username": "admin1", "display_name": "Admin", "password": "AdminPassword123!"},
            ).status_code
            == 200
        )
        assert (
            anon.post(
                "/api/v1/users",
                json={
                    "username": "viewer1",
                    "display_name": "Viewer",
                    "password": "ViewerPassword123!",
                    "role": "viewer",
                    "is_active": True,
                },
            ).status_code
            == 200
        )

    with TestClient(app) as viewer_tc:
        assert (
            viewer_tc.post(
                "/api/v1/users/auth/login",
                json={"username": "viewer1", "password": "ViewerPassword123!"},
            ).status_code
            == 200
        )
        assert viewer_tc.get("/api/v1/recipes").status_code == 200
        assert viewer_tc.get("/api/v1/recipes/isi-comfyui-ltx2-3-ti2v").status_code == 200
        assert (
            viewer_tc.post(
                "/api/v1/recipes/isi-comfyui-ltx2-3-ti2v/launch",
                json={"deploy_now": False},
            ).status_code
            == 403
        )


def test_recipe_save_reuse_secret_preservation_and_copy(client: TestClient):
    first = client.post(
        "/api/v1/recipes/isi-comfyui-minimax-h3/launch",
        json={
            "deploy_now": False,
            "preferred_accelerator": "L4",
            "hf_token": "hf_super_secret_token_987654",
            "notebook_params": {"include_manager": True},
        },
    )
    assert first.status_code == 200
    body1 = first.json()
    assert body1["reused_project"] is False
    assert body1["deployment"] is None
    proj1 = body1["project"]
    assert proj1["slug"] == "isi-comfyui-minimax-h3"
    assert proj1["source_type"] == "GIT"
    assert proj1["repo_url"] == ISI_REPO_GIT_URL
    assert proj1["kind"] == "SERVICE"
    assert proj1["health_port"] == 8188
    assert proj1["health_path"] == "/system_stats"
    assert proj1["enable_tunnel"] is True
    assert "HF_TOKEN" in proj1["env_keys"]
    assert "hf_super_secret_token_987654" not in json.dumps(proj1)

    # Recipe listing now links to imported project
    rec = client.get("/api/v1/recipes/isi-comfyui-minimax-h3").json()
    assert rec["imported_project_id"] == proj1["id"]

    # Reuse without passing hf_token preserves the previously encrypted secret
    reused = client.post(
        "/api/v1/recipes/isi-comfyui-minimax-h3/launch",
        json={
            "deploy_now": False,
            "reuse_existing_project": True,
            "preferred_accelerator": "A100",
        },
    )
    assert reused.status_code == 200
    body2 = reused.json()
    assert body2["reused_project"] is True
    assert body2["project"]["id"] == proj1["id"]
    assert body2["project"]["preferred_accelerator"] == "A100"
    assert body2["project"]["preferred_shape"] == "SHAPE_HIGHMEM"

    with Session(get_engine()) as session:
        stored = session.get(Project, proj1["id"])
        assert stored is not None
        decrypted = get_vault().decrypt_json(stored.enc_env_json)
        assert decrypted["HF_TOKEN"] == "hf_super_secret_token_987654"

    # Creating a separate copy generates a distinct project & slug
    copy_res = client.post(
        "/api/v1/recipes/isi-comfyui-minimax-h3/launch",
        json={
            "deploy_now": False,
            "reuse_existing_project": False,
            "project_name": "MiniMax-H3 实验副本",
        },
    )
    assert copy_res.status_code == 200
    assert copy_res.json()["reused_project"] is False
    assert copy_res.json()["project"]["id"] != proj1["id"]
    assert copy_res.json()["project"]["slug"] != proj1["slug"]


def test_recipe_one_click_deploy_service_and_job_sandbox(client: TestClient):
    # 1. One-click launch ComfyUI SERVICE recipe
    srv_res = client.post(
        "/api/v1/recipes/isi-comfyui-ltx2-3-ti2v/launch",
        json={
            "deploy_now": True,
            "preferred_accelerator": "T4",
            "civitai_token": "civ_secret_token_xyz123",
            "notebook_params": {"offload_models_for_low_VRAM": True, "include_manager": False},
        },
    )
    assert srv_res.status_code == 200
    srv_body = srv_res.json()
    dep_id = srv_body["deployment"]["id"]
    rt_id = srv_body["deployment"]["runtime_id"]

    healthy = False
    pub_url = ""
    for _ in range(25):
        client.post(f"/api/v1/runtimes/{rt_id}/sample")
        d = client.get(f"/api/v1/deployments/{dep_id}").json()
        if d["status"] == "RUNNING" and d["health_status"] == "healthy" and d["public_url"]:
            healthy = True
            pub_url = d["public_url"]
            break
        time.sleep(0.25)

    assert healthy, f"ComfyUI sandbox deployment did not become healthy: {client.get(f'/api/v1/deployments/{dep_id}').json()}"
    assert pub_url == "http://127.0.0.1:8188"

    logs = client.get(f"/api/v1/deployments/{dep_id}/logs").json()["content"]
    assert "[WORKFLOW] Sandbox staged" in logs
    assert "LTX-2.3_-_IT2V_Basic_GGUF_Workflow.json" in logs
    assert "civ_secret_token_xyz123" not in logs

    stopped = client.post(f"/api/v1/deployments/{dep_id}/stop")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "STOPPED"

    # 2. One-click launch Headless JOB recipe
    job_res = client.post(
        "/api/v1/recipes/isi-pika-h3-flex-ref2va/launch",
        json={
            "deploy_now": True,
            "preferred_accelerator": "T4",
            "hf_token": "hf_another_secret_value",
        },
    )
    assert job_res.status_code == 200
    job_dep_id = job_res.json()["deployment"]["id"]
    job_rt_id = job_res.json()["deployment"]["runtime_id"]

    final_status = ""
    for _ in range(30):
        client.post(f"/api/v1/runtimes/{job_rt_id}/sample")
        jd = client.get(f"/api/v1/deployments/{job_dep_id}").json()
        final_status = jd["status"]
        if final_status in ("SUCCEEDED", "FAILED", "STOPPED"):
            break
        time.sleep(0.25)

    assert final_status == "SUCCEEDED"
    job_logs = client.get(f"/api/v1/deployments/{job_dep_id}/logs").json()["content"]
    assert "Sandbox job completed!" in job_logs
    assert "hf_another_secret_value" not in job_logs


def test_recipe_validation_and_mock_exec_gate(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    # Invalid notebook param keys
    for bad_key in ("__import__", "class", "bad key", "123abc"):
        r = client.post(
            "/api/v1/recipes/isi-comfyui-ltx2-3-ti2v/launch",
            json={"deploy_now": False, "notebook_params": {bad_key: True}},
        )
        assert r.status_code == 400

    # Reserved env keys blocked
    for bad_env in ("COLAB_NOTEBOOK_RUNNER", "LD_PRELOAD", "PATH", "COLAB_MOCK_ROOT"):
        r = client.post(
            "/api/v1/recipes/isi-comfyui-ltx2-3-ti2v/launch",
            json={"deploy_now": False, "extra_env_vars": {bad_env: "/evil"}},
        )
        assert r.status_code == 400

    # Unsupported accelerator blocked
    assert (
        client.post(
            "/api/v1/recipes/isi-comfyui-ltx2-3-ti2v/launch",
            json={"deploy_now": False, "preferred_accelerator": "RTX9999"},
        ).status_code
        == 400
    )

    # Path traversal in input_media blocked
    assert (
        client.post(
            "/api/v1/recipes/isi-pika-h3-flex-ref2va/launch",
            json={"deploy_now": False, "input_media": "../../etc/passwd"},
        ).status_code
        == 400
    )

    # When ALLOW_MOCK_LOCAL_EXEC=false, deploy_now=True is blocked without creating an orphan project
    monkeypatch.setenv("ALLOW_MOCK_LOCAL_EXEC", "false")
    get_settings.cache_clear()
    before_count = len(client.get("/api/v1/projects").json())
    blocked = client.post(
        "/api/v1/recipes/isi-comfyui-acestep-v1-5/launch",
        json={"deploy_now": True},
    )
    assert blocked.status_code == 403
    assert len(client.get("/api/v1/projects").json()) == before_count

    # Save-only still works even when ALLOW_MOCK_LOCAL_EXEC=false
    saved = client.post(
        "/api/v1/recipes/isi-comfyui-acestep-v1-5/launch",
        json={"deploy_now": False},
    )
    assert saved.status_code == 200
    assert saved.json()["deployment"] is None


def test_notebook_runner_transpiler_and_live_subprocess_execution(tmp_path: Path):
    # Path traversal checks
    with pytest.raises(ValueError):
        notebook_runner.resolve_safe_repo_file(tmp_path, "../escape.ipynb")
    with pytest.raises(ValueError):
        notebook_runner.resolve_safe_repo_file(tmp_path, "/etc/passwd")
    with pytest.raises(ValueError):
        notebook_runner.resolve_safe_repo_file(tmp_path, r"a\b.ipynb")

    # Shell expansion checks
    assert (
        notebook_runner.expand_shell_command(
            'python main.py $launch_args --fps={vid_fps} --scale={1} "$HOME" ${SHELL}',
            {"launch_args": "--cache-none --dont-print-server", "vid_fps": 24},
            {},
        )
        == 'python main.py --cache-none --dont-print-server --fps=24 --scale=1 "$HOME" ${SHELL}'
    )

    # Create synthetic upstream repo + notebook + workflow JSON and run notebook_runner.py as a real process
    repo_dir = tmp_path / "repo"
    nb_dir = repo_dir / "ComfyUI" / "DemoModel"
    nb_dir.mkdir(parents=True)
    wf_file = nb_dir / "demo_workflow.json"
    wf_file.write_text('{"nodes": [1, 2]}', encoding="utf-8")

    fake_comfy = tmp_path / "fake_comfy"
    fake_comfy.mkdir()
    marker_file = tmp_path / "marker.json"

    nb_payload = {
        "cells": [
            {
                "cell_type": "code",
                "source": [
                    "import json, os\n",
                    "from google.colab import files, output\n",
                    "from IPython.display import clear_output\n",
                    "use_cloudflare = True # @param {type:\"boolean\"}\n",
                    "hf_token = \"\" # @param {type:\"string\"}\n",
                    "prompt_text = \"default\" # @param {type:\"string\"}\n",
                    f"%cd {fake_comfy}\n",
                    "launch_args = '--cache-none'\n",
                    "!echo HELLO $launch_args {1 + 1}\n",
                    "get_ipython().system('echo IPYTHON_SHIM_OK')\n",
                    "uploaded = files.upload()\n",
                    "output.serve_kernel_port_as_window(8188)\n",
                    "clear_output()\n",
                    f"with open({str(marker_file)!r}, 'w') as f:\n",
                    "    json.dump({'use_cloudflare': use_cloudflare, 'hf_token': hf_token, 'prompt_text': prompt_text, 'cwd': os.getcwd()}, f)\n",
                ],
            }
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    nb_file = nb_dir / "Demo.ipynb"
    nb_file.write_text(json.dumps(nb_payload), encoding="utf-8")

    env = os.environ.copy()
    env.pop("COLAB_MOCK_ROOT", None)
    env.update(
        {
            "COLAB_RECIPE_ID": "isi-demo",
            "COLAB_RECIPE_NAME": "Demo Recipe",
            "COLAB_NOTEBOOK_PATH": "ComfyUI/DemoModel/Demo.ipynb",
            "COLAB_RECIPE_LAUNCH_MODE": "comfyui",
            "COLAB_WORKFLOW_FILES": json.dumps(["ComfyUI/DemoModel/demo_workflow.json"]),
            "COLAB_NB_OVERRIDES": json.dumps({"prompt_text": "custom prompt"}),
            "HF_TOKEN": "hf_top_secret_unit_test",
        }
    )

    proc = subprocess.run(
        [sys.executable, str(Path(notebook_runner.__file__))],
        cwd=str(repo_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "HELLO --cache-none 2" in proc.stdout
    assert "IPYTHON_SHIM_OK" in proc.stdout
    assert "hf_top_secret_unit_test" not in proc.stdout

    result = json.loads(marker_file.read_text(encoding="utf-8"))
    assert result["use_cloudflare"] is False
    assert result["hf_token"] == "hf_top_secret_unit_test"
    assert result["prompt_text"] == "custom prompt"
    assert Path(result["cwd"]).resolve() == fake_comfy.resolve()

    # Verify sync_workflow_files copies sibling workflow json safely
    copied = notebook_runner.sync_workflow_files(
        repo_dir,
        nb_file,
        ["ComfyUI/DemoModel/demo_workflow.json"],
        comfy_root=fake_comfy,
    )
    assert len(copied) == 1
    assert (fake_comfy / "user" / "default" / "workflows" / "demo_workflow.json").is_file()


def _make_mock_github_transport(
    *,
    tree_sha: str,
    readme_md: str,
    tree_nodes: list[dict],
    blobs: dict[str, dict],
    fail_status: int | None = None,
) -> tuple[httpx.MockTransport, dict[str, int]]:
    calls = {"tree": 0, "readme": 0, "blob": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if fail_status is not None:
            return httpx.Response(fail_status, json={"message": "upstream failure"})
        path = request.url.path
        if "/git/trees/" in path:
            calls["tree"] += 1
            return httpx.Response(200, json={"sha": tree_sha, "truncated": False, "tree": tree_nodes})
        if path.endswith("/readme"):
            calls["readme"] += 1
            b64 = base64.b64encode(readme_md.encode("utf-8")).decode("ascii")
            return httpx.Response(200, json={"content": b64, "encoding": "base64"})
        if "/git/blobs/" in path:
            calls["blob"] += 1
            sha = path.rsplit("/", 1)[-1]
            nb = blobs[sha]
            b64 = base64.b64encode(json.dumps(nb).encode("utf-8")).decode("ascii")
            return httpx.Response(200, json={"sha": sha, "content": b64, "encoding": "base64"})
        return httpx.Response(404, json={"message": "not found"})

    return httpx.MockTransport(_handler), calls


@pytest.mark.asyncio
async def test_upstream_manual_and_auto_sync_discovery_shortcircuit_and_failure_retention(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    # Initial status reflects bundled snapshot and auto-sync disabled by default
    st0 = client.get("/api/v1/recipes/sync")
    assert st0.status_code == 200
    assert st0.json()["status"] == "idle"
    assert st0.json()["using_synced_snapshot"] is False
    assert st0.json()["auto_sync_enabled"] is False
    assert st0.json()["total_recipes"] == 72

    # Build synthetic upstream README containing 1 curated entry (with an extra workflow JSON)
    # + 1 brand-new ComfyUI WebUI notebook + 1 brand-new headless notebook in a new category
    readme_v1 = "\n".join(
        [
            "# Google-Colab_Notebooks",
            "### Latest Notebooks",
            "| Notebooks | Info",
            "| --- | --- |",
            "[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Isi-dev/Google-Colab_Notebooks/blob/main/ComfyUI/NewWan3/ComfyUI_Wan3_Pro.ipynb) | ComfyUI-Wan3 Pro for Video Generation (Tested on the L4)",
            "### LTX",
            "| Notebooks | Info",
            "| --- | --- |",
            "[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Isi-dev/Google-Colab_Notebooks/blob/main/ComfyUI/ComfyUI_LTX2_3/ComfyUI_LTX2_3_TI2V.ipynb) | ComfyUI-LTX-2.3 for Text/Image to Video with Audio",
            "### Wan3",
            "| Notebooks | Info",
            "| --- | --- |",
            "[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Isi-dev/Google-Colab_Notebooks/blob/main/ComfyUI/NewWan3/ComfyUI_Wan3_Pro.ipynb) | ComfyUI-Wan3 Pro for Video Generation (Tested on the L4)",
            "[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Isi-dev/Google-Colab_Notebooks/blob/main/Contributions/New_Audio_Gen.ipynb) | Audio Generation with NewAudio (T4)",
        ]
    )
    tree_nodes = [
        {"type": "blob", "path": "ComfyUI/ComfyUI_LTX2_3/ComfyUI_LTX2_3_TI2V.ipynb", "sha": "sha_ltx_1", "size": 12000},
        {"type": "blob", "path": "ComfyUI/ComfyUI_LTX2_3/LTX_Extra_Wf.json", "sha": "sha_wf_extra", "size": 500},
        {"type": "blob", "path": "ComfyUI/NewWan3/ComfyUI_Wan3_Pro.ipynb", "sha": "sha_wan3_1", "size": 4000},
        {"type": "blob", "path": "ComfyUI/NewWan3/wan3_workflow.json", "sha": "sha_wan3_wf", "size": 800},
        {"type": "blob", "path": "Contributions/New_Audio_Gen.ipynb", "sha": "sha_aud_1", "size": 2000},
    ]
    blobs = {
        "sha_wan3_1": {
            "cells": [
                {
                    "cell_type": "code",
                    "source": [
                        "hf_token = '' # @param {type:'string'}\n",
                        "offload_models_for_low_VRAM = True # @param {type:'boolean'}\n",
                        "include_manager = False # @param {type:'boolean'}\n",
                        "use_cloudflare = True # @param {type:'boolean'}\n",
                        "# listens on port 8188\n",
                        "!python main.py --dont-print-server\n",
                    ],
                }
            ]
        },
        "sha_aud_1": {
            "cells": [
                {
                    "cell_type": "code",
                    "source": [
                        "positive_prompt = 'calm piano' # @param {type:'string'}\n",
                        "print('Generating audio')\n",
                    ],
                }
            ]
        },
    }
    transport1, calls1 = _make_mock_github_transport(
        tree_sha="tree_sha_aaa111",
        readme_md=readme_v1,
        tree_nodes=tree_nodes,
        blobs=blobs,
    )

    # Trigger manual sync via API (mocking the transport inside sync_recipes_from_upstream)
    orig_sync = sync_recipes_from_upstream

    async def _sync_with_mock(session, **kwargs):
        kwargs.setdefault("transport", transport1)
        return await orig_sync(session, **kwargs)

    monkeypatch.setattr("app.api.v1.recipes.sync_recipes_from_upstream", _sync_with_mock)

    res = client.post("/api/v1/recipes/sync", json={"force": True})
    assert res.status_code == 200
    body = res.json()
    assert body["changed"] is True
    assert body["sync_status"]["status"] == "ok"
    assert body["sync_status"]["last_sync_trigger"] == "manual"
    assert body["sync_status"]["last_tree_sha"] == "tree_sha_aaa111"
    assert body["sync_status"]["using_synced_snapshot"] is True
    assert body["sync_status"]["total_recipes"] == 3
    assert body["sync_status"]["added_count"] == 2
    assert calls1["tree"] == 1
    assert calls1["readme"] == 1
    assert calls1["blob"] == 2  # only the 2 new non-curated notebooks inspected!

    # Verify curated entry retained Chinese title & updated workflows, and new ComfyUI & headless recipes appeared
    cat = client.get("/api/v1/recipes").json()
    assert cat["total"] == 3
    by_path = {item["notebook_path"]: item for item in cat["items"]}
    curated_ltx = by_path["ComfyUI/ComfyUI_LTX2_3/ComfyUI_LTX2_3_TI2V.ipynb"]
    assert curated_ltx["name"] == "ComfyUI · LTX-2.3 音视频生成"
    assert curated_ltx["workflow_files"] == ["ComfyUI/ComfyUI_LTX2_3/LTX_Extra_Wf.json"]

    new_comfy = by_path["ComfyUI/NewWan3/ComfyUI_Wan3_Pro.ipynb"]
    assert new_comfy["launch_mode"] == "comfyui"
    assert new_comfy["kind"] == "SERVICE"
    assert new_comfy["health_port"] == 8188
    assert new_comfy["recommended_accelerator"] == "L4"
    assert new_comfy["supports_hf_token"] is True
    assert new_comfy["is_latest"] is True
    assert new_comfy["workflow_files"] == ["ComfyUI/NewWan3/wan3_workflow.json"]
    assert any(p["key"] == "offload_models_for_low_VRAM" for p in new_comfy["params"])
    assert any(p["key"] == "include_manager" for p in new_comfy["params"])

    new_job = by_path["Contributions/New_Audio_Gen.ipynb"]
    assert new_job["launch_mode"] == "notebook"
    assert new_job["kind"] == "JOB"
    assert any(p["key"] == "positive_prompt" for p in new_job["params"])

    # Newly discovered upstream recipe can be saved/launched immediately!
    launch_new = client.post(
        f"/api/v1/recipes/{new_comfy['id']}/launch",
        json={"deploy_now": False, "hf_token": "hf_synced_recipe_token"},
    )
    assert launch_new.status_code == 200
    assert launch_new.json()["project"]["health_port"] == 8188

    # Enable automatic scheduled sync via admin PATCH endpoint
    cfg_res = client.patch(
        "/api/v1/recipes/sync/config",
        json={"auto_sync_enabled": True, "sync_interval_minutes": 30},
    )
    assert cfg_res.status_code == 200
    assert cfg_res.json()["auto_sync_enabled"] is True
    assert cfg_res.json()["sync_interval_minutes"] == 30
    assert cfg_res.json()["next_sync_at"] is not None

    # Auto-sync pass when NOT yet due does nothing
    ran_early = await run_recipe_auto_sync_pass(transport=transport1)
    assert ran_early is False
    assert calls1["tree"] == 1

    # Fast-forward next_sync_at to past; auto-sync runs with force=False and short-circuits on matching tree SHA!
    with Session(get_engine()) as session:
        st_row = session.get(RecipeSyncState, ISI_SYNC_STATE_ID)
        assert st_row is not None
        st_row.next_sync_at = utcnow() - timedelta(minutes=1)
        session.add(st_row)
        session.commit()

    ran_due = await run_recipe_auto_sync_pass(transport=transport1)
    assert ran_due is True
    assert calls1["tree"] == 2
    assert calls1["readme"] == 1  # Short-circuited! Did NOT re-download README or blobs!

    st_after_auto = client.get("/api/v1/recipes/sync").json()
    assert st_after_auto["last_sync_trigger"] == "auto"
    assert st_after_auto["status"] == "ok"

    # Upstream failure preserves existing synced catalog intact and records error cleanly
    fail_transport, _ = _make_mock_github_transport(
        tree_sha="err",
        readme_md="",
        tree_nodes=[],
        blobs={},
        fail_status=503,
    )

    async def _sync_with_failure(session, **kwargs):
        kwargs.setdefault("transport", fail_transport)
        return await orig_sync(session, **kwargs)

    monkeypatch.setattr("app.api.v1.recipes.sync_recipes_from_upstream", _sync_with_failure)

    fail_res = client.post("/api/v1/recipes/sync", json={"force": True})
    assert fail_res.status_code == 502
    cat_after_fail = client.get("/api/v1/recipes").json()
    assert cat_after_fail["total"] == 3  # Existing synced catalog preserved!
    assert cat_after_fail["sync_status"]["status"] == "error"
    assert cat_after_fail["sync_status"]["last_error"]


def test_recipe_sync_rbac(recipe_app_factory):
    app, _ = recipe_app_factory
    with TestClient(app) as admin_tc:
        assert (
            admin_tc.post(
                "/api/v1/users/auth/setup",
                json={"username": "admin_sync", "display_name": "Admin", "password": "AdminPassword123!"},
            ).status_code
            == 200
        )
        assert (
            admin_tc.post(
                "/api/v1/users",
                json={
                    "username": "op_sync",
                    "display_name": "Op",
                    "password": "OpPassword123!",
                    "role": "operator",
                    "is_active": True,
                },
            ).status_code
            == 200
        )
        assert (
            admin_tc.post(
                "/api/v1/users",
                json={
                    "username": "vw_sync",
                    "display_name": "Viewer",
                    "password": "VwPassword123!",
                    "role": "viewer",
                    "is_active": True,
                },
            ).status_code
            == 200
        )

    # Viewer can read sync status, cannot trigger sync or change auto-sync config
    with TestClient(app) as vw_tc:
        assert (
            vw_tc.post("/api/v1/users/auth/login", json={"username": "vw_sync", "password": "VwPassword123!"}).status_code
            == 200
        )
        assert vw_tc.get("/api/v1/recipes/sync").status_code == 200
        assert vw_tc.post("/api/v1/recipes/sync", json={"force": True}).status_code == 403
        assert vw_tc.patch("/api/v1/recipes/sync/config", json={"auto_sync_enabled": True}).status_code == 403

    # Operator cannot modify admin auto-sync schedule config
    with TestClient(app) as op_tc:
        assert (
            op_tc.post("/api/v1/users/auth/login", json={"username": "op_sync", "password": "OpPassword123!"}).status_code
            == 200
        )
        assert op_tc.get("/api/v1/recipes/sync").status_code == 200
        assert op_tc.patch("/api/v1/recipes/sync/config", json={"auto_sync_enabled": True}).status_code == 403


def test_review_fixes_security_secrets_input_media_xss_and_env_preservation(
    client: TestClient,
    tmp_path: Path,
):
    # 1. Comma-separated path traversal & non-/content absolute paths blocked in input_media
    for bad_media in (
        "/content/a.png,../etc/passwd",
        "/content/a.png,../../etc/passwd",
        "/etc/passwd",
        "/content",
        r"/content\bad.png",
    ):
        r = client.post(
            "/api/v1/recipes/isi-pika-h3-flex-ref2va/launch",
            json={"deploy_now": False, "input_media": bad_media},
        )
        assert r.status_code == 400, f"Expected 400 for input_media={bad_media!r}, got {r.status_code}"

    # Valid comma-separated /content/ paths accepted
    ok_media = client.post(
        "/api/v1/recipes/isi-pika-h3-flex-ref2va/launch",
        json={
            "deploy_now": False,
            "input_media": "/content/ComfyUI/input/a.png, /content/ComfyUI/input/b.wav",
            "extra_env_vars": {"CUSTOM_USER_SECRET": "keep_me_across_reuse"},
        },
    )
    assert ok_media.status_code == 200
    proj_id = ok_media.json()["project"]["id"]

    # 2. Reusing existing project preserves non-managed custom env vars
    reused = client.post(
        "/api/v1/recipes/isi-pika-h3-flex-ref2va/launch",
        json={"deploy_now": False, "reuse_existing_project": True},
    )
    assert reused.status_code == 200
    with Session(get_engine()) as session:
        stored = session.get(Project, proj_id)
        assert stored is not None
        decrypted = get_vault().decrypt_json(stored.enc_env_json)
        assert decrypted["CUSTOM_USER_SECRET"] == "keep_me_across_reuse"
        assert decrypted["COLAB_INPUT_MEDIA"] == "/content/ComfyUI/input/a.png,/content/ComfyUI/input/b.wav"

    # 3. Non-finite floats rejected in _validate_notebook_params & sanitize_overrides
    from app.providers.base import ColabAPIError
    from app.services.recipes import _validate_notebook_params

    for bad_num in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ColabAPIError):
            _validate_notebook_params({"steps": bad_num})
        assert notebook_runner.sanitize_overrides({"steps": bad_num, "ok": 42}) == {"ok": 42}

    # 4. Sandbox HTML preview escapes XSS in project_name
    xss_name = '<img src=x onerror=alert("xss")>'
    srv = client.post(
        "/api/v1/recipes/isi-comfyui-ltx2-3-ti2v/launch",
        json={"deploy_now": True, "project_name": xss_name, "reuse_existing_project": False},
    )
    assert srv.status_code == 200
    dep_id = srv.json()["deployment"]["id"]
    rt_id = srv.json()["deployment"]["runtime_id"]
    try:
        ready = False
        for _ in range(25):
            client.post(f"/api/v1/runtimes/{rt_id}/sample")
            d = client.get(f"/api/v1/deployments/{dep_id}").json()
            if d["status"] == "RUNNING" and d["health_status"] == "healthy":
                ready = True
                break
            time.sleep(0.25)
        assert ready
        resp = httpx.get("http://127.0.0.1:8188/", timeout=5.0)
        assert resp.status_code == 200
        assert "<img src=x" not in resp.text
        assert "&lt;img src=x" in resp.text
    finally:
        client.post(f"/api/v1/deployments/{dep_id}/stop")


def test_review_fixes_notebook_runner_redaction_upload_bytes_and_transpiler(tmp_path: Path):
    # Single-pass shell expansion (no double expansion) + builtin expressions
    expanded = notebook_runner.expand_shell_command(
        "echo {a} {len(items)} $b",
        {"a": "$b", "b": "SHOULD_NOT_DOUBLE_EXPAND", "items": [1, 2, 3]},
        {},
    )
    assert expanded == "echo $b 3 SHOULD_NOT_DOUBLE_EXPAND"

    # Cell magics, if-block line magic, triple-quoted string preservation, shell assignment, %env
    repo_dir = tmp_path / "repo"
    nb_dir = repo_dir / "ComfyUI" / "EdgeTest"
    nb_dir.mkdir(parents=True)
    allowed_media = repo_dir / "ref_img.bin"
    allowed_media.write_bytes(b"\x89PNG\r\n\x1a\nPAYLOAD")
    outside_media = tmp_path / "outside_secret.txt"
    outside_media.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
    marker = tmp_path / "edge_marker.json"

    nb_payload = {
        "cells": [
            {
                "cell_type": "code",
                "source": [
                    "%%capture\n",
                    "captured_var = 'from_capture'\n",
                ],
            },
            {
                "cell_type": "code",
                "source": [
                    "%%writefile written_by_magic.txt\n",
                    "hello from writefile\n",
                ],
            },
            {
                "cell_type": "code",
                "source": [
                    "%%bash\n",
                    "BASH_LOCAL=raw_bash_ok\n",
                    "echo \"$BASH_LOCAL\" > bash_magic_out.txt\n",
                ],
            },
            {
                "cell_type": "code",
                "source": [
                    "import hashlib, json, os\n",
                    "from google.colab import files\n",
                    "hf_token = '' # @param {type:'string'}\n",
                    "civitai_token = '' # @param {type:'string'}\n",
                    "if True:\n",
                    "    %matplotlib inline\n",
                    "multiline_text = '''\n",
                    "!not_a_shell_cmd\n",
                    "%not_a_line_magic\n",
                    "'''\n",
                    "%env CUSTOM_MAGIC_ENV=magic_val_99\n",
                    "sh_lines = !echo CAPTURED_SH_LINE\n",
                    "!python3 -c \"import hashlib, sys; print('HASH=' + hashlib.sha256(sys.argv[1].encode()).hexdigest()[:12])\" {hf_token} $civitai_token\n",
                    "uploaded = files.upload()\n",
                    f"with open({str(marker)!r}, 'w') as f:\n",
                    "    json.dump({\n",
                    "        'captured_var': captured_var,\n",
                    "        'multiline_has_bang': '!not_a_shell_cmd' in multiline_text,\n",
                    "        'multiline_has_pct': '%not_a_line_magic' in multiline_text,\n",
                    "        'magic_env': os.environ.get('CUSTOM_MAGIC_ENV'),\n",
                    "        'sh_lines': sh_lines,\n",
                    "        'uploaded_keys': sorted(uploaded.keys()),\n",
                    "        'uploaded_len': len(uploaded.get('ref_img.bin', b'')),\n",
                    "        'uploaded_match': uploaded.get('ref_img.bin') == b'\\x89PNG\\r\\n\\x1a\\nPAYLOAD',\n",
                    "    }, f)\n",
                ],
            },
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    nb_file = nb_dir / "Edge.ipynb"
    nb_file.write_text(json.dumps(nb_payload), encoding="utf-8")

    env = os.environ.copy()
    env.pop("COLAB_MOCK_ROOT", None)
    env.update(
        {
            "COLAB_RECIPE_ID": "isi-edge",
            "COLAB_RECIPE_NAME": "Edge Recipe",
            "COLAB_NOTEBOOK_PATH": "ComfyUI/EdgeTest/Edge.ipynb",
            "COLAB_RECIPE_LAUNCH_MODE": "notebook",
            "HF_TOKEN": "hf_secret_never_log_12345",
            "CIVITAI_TOKEN": "civ_secret_never_log_67890",
            "COLAB_INPUT_MEDIA": f"{allowed_media},{outside_media}",
        }
    )

    proc = subprocess.run(
        [sys.executable, str(Path(notebook_runner.__file__))],
        cwd=str(repo_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    # Tokens must NEVER appear in runner logs even when expanded in !cmd
    assert "hf_secret_never_log_12345" not in proc.stdout
    assert "civ_secret_never_log_67890" not in proc.stdout
    assert "***" in proc.stdout
    assert (repo_dir / "written_by_magic.txt").read_text(encoding="utf-8") == "hello from writefile\n"
    assert (repo_dir / "bash_magic_out.txt").read_text(encoding="utf-8").strip() == "raw_bash_ok"

    res = json.loads(marker.read_text(encoding="utf-8"))
    assert res["captured_var"] == "from_capture"
    assert res["multiline_has_bang"] is True
    assert res["multiline_has_pct"] is True
    assert res["magic_env"] == "magic_val_99"
    assert res["sh_lines"] == ["CAPTURED_SH_LINE"]
    # Outside media rejected; allowed media copied & returned with real bytes (not b"")
    assert res["uploaded_keys"] == ["ref_img.bin"]
    assert res["uploaded_len"] == len(b"\x89PNG\r\n\x1a\nPAYLOAD")
    assert res["uploaded_match"] is True


def test_review_fixes_runner_daemon_tunnel_with_install_cmd_and_pinned_cloudflared(tmp_path: Path):
    import signal
    import socket
    from app.services.deployer import RUNNER_DAEMON_SCRIPT

    # Verify cloudflared download hardening in script
    assert "_CLOUDFLARED_VERSION = " in RUNNER_DAEMON_SCRIPT
    assert "_CLOUDFLARED_SHA256 = " in RUNNER_DAEMON_SCRIPT
    assert "timeout=30" in RUNNER_DAEMON_SCRIPT
    assert "platform.machine()" in RUNNER_DAEMON_SCRIPT

    # Pick an ephemeral free localhost port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_cf = bin_dir / "cloudflared"
    fake_cf.write_text(
        "#!/bin/sh\n"
        "echo 'INF |  https://install-cmd-tunnel-ok.trycloudflare.com  |'\n"
        "exec sleep 30\n",
        encoding="utf-8",
    )
    fake_cf.chmod(0o755)

    daemon_py = tmp_path / "runner_daemon.py"
    daemon_py.write_text(RUNNER_DAEMON_SCRIPT, encoding="utf-8")
    workdir = tmp_path / "work"
    workdir.mkdir()
    log_file = tmp_path / "dep.log"
    status_file = tmp_path / "dep.status.json"
    cfg_file = tmp_path / "dep.cfg.json"
    cfg_file.write_text(
        json.dumps(
            {
                "deployment_id": "dep-tunnel-install-test",
                "workdir": str(workdir),
                "log_path": str(log_file),
                "status_path": str(status_file),
                "install_cmd": "echo build-phase-done",
                "start_cmd": f"{sys.executable} -m http.server {port} --bind 127.0.0.1",
                "kind": "SERVICE",
                "health_port": port,
                "health_path": "/",
                "enable_tunnel": True,
                "env_vars": {},
            }
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env.pop("COLAB_MOCK_ROOT", None)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

    proc = subprocess.Popen(
        [sys.executable, str(daemon_py), str(cfg_file)],
        env=env,
        start_new_session=True,
    )
    try:
        pub_url = ""
        for _ in range(40):
            if status_file.exists():
                st = json.loads(status_file.read_text(encoding="utf-8"))
                if st.get("public_url"):
                    pub_url = st["public_url"]
                    break
            time.sleep(0.15)
        assert pub_url == "https://install-cmd-tunnel-ok.trycloudflare.com", (
            f"Tunnel did not start after install_cmd! log={log_file.read_text(encoding='utf-8') if log_file.exists() else ''}"
        )
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)


@pytest.mark.asyncio
async def test_review_fixes_sync_truncated_id_collision_cancellation_and_recovery(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    import asyncio
    from sqlalchemy.exc import IntegrityError
    from app.providers.base import ColabAPIError
    from app.services.recipes import get_or_create_sync_state, recover_stale_recipe_sync_state

    # 1. Truncated Git tree aborts cleanly without overwriting catalog
    def _trunc_handler(request: httpx.Request) -> httpx.Response:
        if "/git/trees/" in request.url.path:
            return httpx.Response(200, json={"sha": "trunc_sha", "truncated": True, "tree": []})
        return httpx.Response(404)

    with Session(get_engine()) as session:
        with pytest.raises(ColabAPIError) as exc_info:
            await sync_recipes_from_upstream(
                session,
                trigger="manual",
                force=True,
                transport=httpx.MockTransport(_trunc_handler),
            )
        assert exc_info.value.reason == "GITHUB_TREE_TRUNCATED"

    # 2. New upstream recipe with same stem appearing BEFORE curated recipe does not cause duplicate IDs
    # and subsequent blob_sha updates preserve the synthesized recipe's ID
    readme_collision = "\n".join(
        [
            "### LTX",
            "| Notebooks | Info",
            "| --- | --- |",
            "[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Isi-dev/Google-Colab_Notebooks/blob/main/Contributions/ComfyUI_LTX2_3_TI2V.ipynb) | Community Fork LTX",
            "[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Isi-dev/Google-Colab_Notebooks/blob/main/ComfyUI/ComfyUI_LTX2_3/ComfyUI_LTX2_3_TI2V.ipynb) | Official ComfyUI-LTX-2.3",
        ]
    )
    tree_v1 = [
        {"type": "blob", "path": "Contributions/ComfyUI_LTX2_3_TI2V.ipynb", "sha": "sha_fork_1", "size": 500},
        {"type": "blob", "path": "ComfyUI/ComfyUI_LTX2_3/ComfyUI_LTX2_3_TI2V.ipynb", "sha": "sha_off_1", "size": 500},
    ]
    blobs_v1 = {"sha_fork_1": {"cells": [{"cell_type": "code", "source": ["print('v1')"]}]}}
    tr1, _ = _make_mock_github_transport(tree_sha="tree_col_1", readme_md=readme_collision, tree_nodes=tree_v1, blobs=blobs_v1)

    with Session(get_engine()) as session:
        await sync_recipes_from_upstream(session, trigger="manual", force=True, transport=tr1)

    cat1 = client.get("/api/v1/recipes").json()
    ids1 = [i["id"] for i in cat1["items"]]
    assert len(ids1) == len(set(ids1)) == 2
    by_path1 = {i["notebook_path"]: i["id"] for i in cat1["items"]}
    assert by_path1["ComfyUI/ComfyUI_LTX2_3/ComfyUI_LTX2_3_TI2V.ipynb"] == "isi-comfyui-ltx2-3-ti2v"
    fork_id_v1 = by_path1["Contributions/ComfyUI_LTX2_3_TI2V.ipynb"]
    assert fork_id_v1 != "isi-comfyui-ltx2-3-ti2v"

    # Update fork blob_sha -> ID must stay stable (no drift)
    tree_v2 = [
        {"type": "blob", "path": "Contributions/ComfyUI_LTX2_3_TI2V.ipynb", "sha": "sha_fork_2", "size": 600},
        {"type": "blob", "path": "ComfyUI/ComfyUI_LTX2_3/ComfyUI_LTX2_3_TI2V.ipynb", "sha": "sha_off_1", "size": 500},
    ]
    blobs_v2 = {"sha_fork_2": {"cells": [{"cell_type": "code", "source": ["print('v2')"]}]}}
    tr2, _ = _make_mock_github_transport(tree_sha="tree_col_2", readme_md=readme_collision, tree_nodes=tree_v2, blobs=blobs_v2)

    with Session(get_engine()) as session:
        await sync_recipes_from_upstream(session, trigger="manual", force=True, transport=tr2)

    cat2 = client.get("/api/v1/recipes").json()
    by_path2 = {i["notebook_path"]: i["id"] for i in cat2["items"]}
    assert by_path2["Contributions/ComfyUI_LTX2_3_TI2V.ipynb"] == fork_id_v1

    # 3. CancelledError mid-sync must not leave state stuck in 'syncing'
    async def _cancel_get(*_args, **_kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr("app.services.recipes._github_get_json", _cancel_get)
    with Session(get_engine()) as session:
        with pytest.raises(asyncio.CancelledError):
            await sync_recipes_from_upstream(session, trigger="manual", force=True, transport=tr2)
        st_after_cancel = session.get(RecipeSyncState, ISI_SYNC_STATE_ID)
        assert st_after_cancel is not None
        assert st_after_cancel.status != "syncing"

    # 4. Stale 'syncing' left by SIGKILL is recovered cleanly
    with Session(get_engine()) as session:
        st = session.get(RecipeSyncState, ISI_SYNC_STATE_ID)
        assert st is not None
        st.status = "syncing"
        st.updated_at = utcnow() - timedelta(minutes=20)
        session.add(st)
        session.commit()

    # Auto-recovered on read via API
    st_api = client.get("/api/v1/recipes/sync").json()
    assert st_api["status"] != "syncing"

    # Also test immediate startup recovery helper
    with Session(get_engine()) as session:
        st = session.get(RecipeSyncState, ISI_SYNC_STATE_ID)
        assert st is not None
        st.status = "syncing"
        st.updated_at = utcnow()
        session.add(st)
        session.commit()
        assert recover_stale_recipe_sync_state(session) is True
        assert session.get(RecipeSyncState, ISI_SYNC_STATE_ID).status != "syncing"

    # 5. Concurrent get_or_create_sync_state IntegrityError recovery
    with Session(get_engine()) as session:
        real_row = session.get(RecipeSyncState, ISI_SYNC_STATE_ID)
        assert real_row is not None
        orig_get = session.get
        orig_commit = session.commit
        calls = {"get": 0}

        def _racy_get(entity, ident, *a, **kw):
            if entity is RecipeSyncState and ident == ISI_SYNC_STATE_ID and calls["get"] == 0:
                calls["get"] += 1
                return None
            return orig_get(entity, ident, *a, **kw)

        def _racy_commit():
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))

        monkeypatch.setattr(session, "get", _racy_get)
        monkeypatch.setattr(session, "commit", _racy_commit)
        recovered = get_or_create_sync_state(session)
        assert recovered.id == ISI_SYNC_STATE_ID


