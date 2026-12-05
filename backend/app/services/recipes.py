import asyncio
import base64
from datetime import timedelta
from functools import lru_cache
import json
import keyword
import logging
import math
from pathlib import Path, PurePosixPath
import re
from typing import Any, Optional, Union
from urllib.parse import quote, unquote
import weakref

import httpx
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.crypto import get_vault
from app.core.db import get_engine
from app.core.events import event_bus
from app.models.entities import Project, RecipeSyncState, utcnow
from app.models.schemas import (
    DeployRequestIn,
    RecipeCatalogOut,
    RecipeCategorySummaryOut,
    RecipeLaunchIn,
    RecipeLaunchOut,
    RecipeOut,
    RecipeParamOut,
    RecipeSyncConfigIn,
    RecipeSyncResultOut,
    RecipeSyncStatusOut,
)
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.deployer import (
    deploy_project,
    deployment_to_out,
    validate_git_branch,
    validate_git_repo_url,
    validate_health_path,
    validate_health_port,
)
from app.services.runtime_service import slugify

logger = logging.getLogger(__name__)

ISI_REPO_OWNER = "Isi-dev"
ISI_REPO_NAME = "Google-Colab_Notebooks"
ISI_REPO_BRANCH = "main"
ISI_REPO_WEB_URL = f"https://github.com/{ISI_REPO_OWNER}/{ISI_REPO_NAME}"
ISI_REPO_GIT_URL = f"{ISI_REPO_WEB_URL}.git"
ISI_SYNC_STATE_ID = "isi-dev-notebooks"

_CATALOG_FILE = Path(__file__).with_name("isi_recipes_catalog.json")
_GITHUB_API_BASE = "https://api.github.com"
_MAX_BLOB_INSPECT_COUNT = 15
_MAX_BLOB_INSPECT_BYTES = 2 * 1024 * 1024

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_PARAM_RE = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)[ \t]*#\s*@param(.*)$", re.M)
_README_LINK_RE = re.compile(
    r"(?:colab\.research\.google\.com/github|github\.com)/Isi-dev/Google-Colab_Notebooks/blob/[^/]+/(.+?\.ipynb)\)\s*\|\s*(.+)$",
    re.I,
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")

_ALLOWED_ACCELERATORS = frozenset({"", "CPU", "T4", "L4", "A100", "H100", "V2_8", "V6E_1"})
_RESERVED_ENV_KEYS = frozenset(
    {
        "COLAB_NOTEBOOK_RUNNER",
        "COLAB_MOCK_ROOT",
        "COLAB_RECIPE_ID",
        "COLAB_RECIPE_NAME",
        "COLAB_NOTEBOOK_PATH",
        "COLAB_RECIPE_LAUNCH_MODE",
        "COLAB_WORKFLOW_FILES",
        "COLAB_NB_OVERRIDES",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PATH",
    }
)
_MANAGED_RECIPE_ENV_KEYS = frozenset(
    {
        "COLAB_RECIPE_ID",
        "COLAB_RECIPE_NAME",
        "COLAB_NOTEBOOK_PATH",
        "COLAB_RECIPE_LAUNCH_MODE",
        "COLAB_WORKFLOW_FILES",
        "COLAB_NB_OVERRIDES",
        "PORT",
        "GRADIO_SERVER_NAME",
        "GRADIO_SERVER_PORT",
    }
)

_SECTION_CATEGORY_MAP: dict[str, tuple[str, str]] = {
    "minimax": ("minimax", "MiniMax"),
    "ltx": ("ltx", "LTX 视频"),
    "wan": ("wan", "Wan 2.1/2.2"),
    "other video notebooks": ("video", "其他视频"),
    "qwen-image": ("qwen-image", "Qwen-Image"),
    "other image notebooks": ("image", "其他图像"),
    "miscellaneous": ("audio-tools", "音频与工具"),
}

_SYNC_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _get_sync_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _SYNC_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _SYNC_LOCKS[loop] = lock
    return lock


def _is_any_sync_lock_locked() -> bool:
    return any(lock.locked() for lock in list(_SYNC_LOCKS.values()))


def recover_stale_recipe_sync_state(session: Session, *, max_age_seconds: int = 0) -> bool:
    """Resets a persisted 'syncing' state left behind by an unclean shutdown or cancellation."""
    if _is_any_sync_lock_locked():
        return False
    state = session.get(RecipeSyncState, ISI_SYNC_STATE_ID)
    if state is None or state.status != "syncing":
        return False
    now = utcnow()
    if max_age_seconds > 0 and state.updated_at is not None:
        if (now - state.updated_at).total_seconds() < max_age_seconds:
            return False
    state.status = "error" if state.last_synced_at else "idle"
    state.last_error = "Previous upstream sync was interrupted before completion."
    if state.auto_sync_enabled and state.next_sync_at is None:
        state.next_sync_at = now + timedelta(minutes=state.sync_interval_minutes)
    state.updated_at = now
    session.add(state)
    session.commit()
    session.refresh(state)
    return True


def _has_control_chars(value: str, *, allow_newlines: bool = False) -> bool:
    for ch in value:
        code = ord(ch)
        if allow_newlines and ch in ("\n", "\r", "\t"):
            continue
        if code < 32 or code == 127:
            return True
    return False


def _is_safe_repo_rel_path(rel_path: str) -> bool:
    raw = (rel_path or "").strip()
    if not raw or raw.startswith(("/", "\\", "-")) or "\\" in raw or _has_control_chars(raw):
        return False
    parts = PurePosixPath(raw).parts
    return bool(parts) and not any(seg in ("..", "/", "") for seg in parts)


def _encode_repo_path(rel_path: str) -> str:
    return "/".join(quote(seg, safe="") for seg in rel_path.split("/"))


def _enrich_recipe_row(item: dict[str, Any]) -> dict[str, Any]:
    row = dict(item)
    nb_path = row["notebook_path"]
    branch = row.get("source_branch") or ISI_REPO_BRANCH
    encoded = _encode_repo_path(nb_path)
    row["source_repo"] = row.get("source_repo") or ISI_REPO_GIT_URL
    row["source_branch"] = branch
    row["source_url"] = f"{ISI_REPO_WEB_URL}/blob/{branch}/{encoded}"
    row["colab_url"] = (
        f"https://colab.research.google.com/github/{ISI_REPO_OWNER}/{ISI_REPO_NAME}/blob/{branch}/{encoded}"
    )
    return row


@lru_cache(maxsize=1)
def _load_raw_catalog() -> tuple[dict[str, Any], ...]:
    """Loads the bundled curated catalog snapshot shipped with the codebase."""
    data = json.loads(_CATALOG_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise RuntimeError("Invalid recipes catalog JSON format.")
    return tuple(_enrich_recipe_row(item) for item in data)


def get_or_create_sync_state(session: Session) -> RecipeSyncState:
    state = session.get(RecipeSyncState, ISI_SYNC_STATE_ID)
    if state is not None:
        return state
    settings = get_settings()
    interval = max(15, min(10080, int(settings.recipe_auto_sync_interval_minutes)))
    auto_enabled = bool(settings.recipe_auto_sync_enabled)
    now = utcnow()
    state = RecipeSyncState(
        id=ISI_SYNC_STATE_ID,
        repo_owner=ISI_REPO_OWNER,
        repo_name=ISI_REPO_NAME,
        branch=ISI_REPO_BRANCH,
        auto_sync_enabled=auto_enabled,
        sync_interval_minutes=interval,
        status="idle",
        next_sync_at=(now + timedelta(minutes=interval)) if auto_enabled else None,
        total_recipes=len(_load_raw_catalog()),
    )
    try:
        session.add(state)
        session.commit()
        session.refresh(state)
        return state
    except IntegrityError:
        session.rollback()
        existing = session.get(RecipeSyncState, ISI_SYNC_STATE_ID)
        if existing is not None:
            return existing
        raise


def _load_active_catalog(session: Session) -> tuple[list[dict[str, Any]], RecipeSyncState]:
    state = get_or_create_sync_state(session)
    if state.status == "syncing" and recover_stale_recipe_sync_state(session, max_age_seconds=900):
        session.refresh(state)
    if state.synced_catalog_json:
        try:
            parsed = json.loads(state.synced_catalog_json)
            if isinstance(parsed, list) and parsed:
                return [_enrich_recipe_row(item) for item in parsed if isinstance(item, dict)], state
        except json.JSONDecodeError:
            logger.warning("Failed to parse persisted synced_catalog_json; falling back to bundled catalog.")
    return list(_load_raw_catalog()), state


def sync_state_to_out(state: RecipeSyncState, active_count: Optional[int] = None) -> RecipeSyncStatusOut:
    valid_status = state.status if state.status in ("idle", "syncing", "ok", "error") else "idle"
    total = active_count if active_count is not None else (state.total_recipes or len(_load_raw_catalog()))
    return RecipeSyncStatusOut(
        repo_url=f"https://github.com/{state.repo_owner}/{state.repo_name}",
        branch=state.branch,
        auto_sync_enabled=state.auto_sync_enabled,
        sync_interval_minutes=state.sync_interval_minutes,
        status=valid_status,  # type: ignore[arg-type]
        last_sync_trigger=state.last_sync_trigger,
        last_synced_at=state.last_synced_at,
        last_attempt_at=state.last_attempt_at,
        next_sync_at=state.next_sync_at,
        last_tree_sha=state.last_tree_sha,
        last_error=state.last_error,
        total_recipes=total,
        added_count=state.added_count,
        updated_count=state.updated_count,
        removed_count=state.removed_count,
        using_synced_snapshot=bool(state.synced_catalog_json),
    )


def get_recipe_sync_status(session: Session) -> RecipeSyncStatusOut:
    catalog, state = _load_active_catalog(session)
    return sync_state_to_out(state, active_count=len(catalog))


async def update_recipe_sync_config(session: Session, body: RecipeSyncConfigIn) -> RecipeSyncStatusOut:
    state = get_or_create_sync_state(session)
    if body.auto_sync_enabled is not None:
        state.auto_sync_enabled = body.auto_sync_enabled
    if body.sync_interval_minutes is not None:
        state.sync_interval_minutes = body.sync_interval_minutes

    now = utcnow()
    if state.auto_sync_enabled:
        state.next_sync_at = now + timedelta(minutes=state.sync_interval_minutes)
    else:
        state.next_sync_at = None
    state.updated_at = now
    session.add(state)
    session.commit()
    session.refresh(state)

    catalog, state = _load_active_catalog(session)
    out = sync_state_to_out(state, active_count=len(catalog))
    await event_bus.publish_global(
        "recipes_synced",
        {
            "action": "config_updated",
            "auto_sync_enabled": out.auto_sync_enabled,
            "sync_interval_minutes": out.sync_interval_minutes,
            "total_recipes": out.total_recipes,
        },
    )
    return out


def _map_section_to_category(section: str) -> tuple[str, str]:
    key = (section or "").strip().lower()
    if key in _SECTION_CATEGORY_MAP:
        return _SECTION_CATEGORY_MAP[key]
    clean_label = (section or "").strip() or "其他配方"
    clean_slug = slugify(clean_label)[:32]
    return clean_slug, clean_label


def _parse_upstream_readme(readme_text: str) -> tuple[set[str], list[tuple[str, str, str]]]:
    section = "Miscellaneous"
    latest_paths: set[str] = set()
    entries: list[tuple[str, str, str]] = []
    seen: set[str] = set()

    for line in readme_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("### "):
            section = stripped[4:].strip()
            continue
        match = _README_LINK_RE.search(line)
        if not match:
            continue
        nb_path = unquote(match.group(1)).strip()
        if not _is_safe_repo_rel_path(nb_path):
            continue
        info = _MD_LINK_RE.sub(r"\1", match.group(2).strip())
        if section.lower() == "latest notebooks":
            latest_paths.add(nb_path)
            continue
        if nb_path not in seen:
            seen.add(nb_path)
            entries.append((section, nb_path, info))

    # Include any Latest Notebooks entries that aren't repeated in another section
    if latest_paths:
        latest_info_by_path: dict[str, str] = {}
        cur_sec = ""
        for line in readme_text.splitlines():
            s = line.strip()
            if s.startswith("### "):
                cur_sec = s[4:].strip()
                continue
            if cur_sec.lower() != "latest notebooks":
                continue
            m = _README_LINK_RE.search(line)
            if m:
                p = unquote(m.group(1)).strip()
                if _is_safe_repo_rel_path(p):
                    latest_info_by_path[p] = _MD_LINK_RE.sub(r"\1", m.group(2).strip())
        for nb_path in sorted(latest_paths):
            if nb_path not in seen:
                seen.add(nb_path)
                entries.insert(0, ("Miscellaneous", nb_path, latest_info_by_path.get(nb_path, Path(nb_path).stem)))

    return latest_paths, entries


def _inspect_notebook_code(nb_json: dict[str, Any]) -> dict[str, Any]:
    code_cells = ["".join(c.get("source", [])) for c in nb_json.get("cells", []) if c.get("cell_type") == "code"]
    code = "\n".join(code_cells)

    is_comfy = "8188" in code
    is_gradio = "gradio" in code and (".launch(" in code or "gr.Blocks" in code or "gr.Interface" in code)
    launch_mode = "comfyui" if is_comfy else ("gradio" if is_gradio else "notebook")

    params: dict[str, tuple[str, str]] = {}
    for var_name, raw_val, spec in _PARAM_RE.findall(code):
        if var_name not in params:
            params[var_name] = (raw_val.strip(), spec.strip())

    low_vram_key = None
    low_vram_default = True
    for k in ("offload_models_for_low_VRAM", "using_T4_GPU"):
        if k in params:
            low_vram_key = k
            low_vram_default = params[k][0] == "True"
            break

    prompt_key = None
    for cand in ("positive_prompt", "prompt", "your_prompt", "text_to_read", "PROMPT", "text"):
        if cand in params:
            prompt_key = cand
            break

    return {
        "launch_mode": launch_mode,
        "has_hf": "hf_token" in params or "HF_TOKEN" in code,
        "has_civitai": "civitai_token" in params or "token_if_civitai_url" in params,
        "low_vram_key": low_vram_key,
        "low_vram_default": low_vram_default,
        "has_manager": "include_manager" in params,
        "prompt_key": prompt_key,
        "requires_input": "files.upload" in code,
    }


def _synthesize_upstream_recipe(
    *,
    section: str,
    nb_path: str,
    info: str,
    is_latest: bool,
    workflow_files: list[str],
    blob_sha: str,
    inspected: Optional[dict[str, Any]],
    used_ids: set[str],
    preferred_id: Optional[str] = None,
) -> dict[str, Any]:
    cat_key, cat_label = _map_section_to_category(section)
    stem = PurePosixPath(nb_path).stem
    if preferred_id:
        rid = preferred_id
        used_ids.add(rid)
    else:
        base_id = f"isi-{slugify(stem)[:48]}"
        rid = base_id
        idx = 1
        while rid in used_ids:
            idx += 1
            rid = f"{base_id}-{idx}"
        used_ids.add(rid)

    if inspected is not None:
        launch_mode = inspected["launch_mode"]
        has_hf = bool(inspected["has_hf"])
        has_civitai = bool(inspected["has_civitai"])
        low_vram_key = inspected["low_vram_key"]
        low_vram_default = bool(inspected["low_vram_default"])
        has_manager = bool(inspected["has_manager"])
        prompt_key = inspected["prompt_key"]
        requires_input = bool(inspected["requires_input"])
    else:
        low_info = f"{nb_path} {info}".lower()
        if "comfyui" in low_info and (nb_path.startswith("ComfyUI/") or "comfyui-" in info.lower()):
            launch_mode = "comfyui"
        elif "gradio" in low_info:
            launch_mode = "gradio"
        else:
            launch_mode = "notebook"
        has_hf = "hf" in low_info or "huggingface" in low_info or "minimax" in low_info
        has_civitai = "lora" in low_info or "civitai" in low_info
        low_vram_key = None
        low_vram_default = True
        has_manager = False
        prompt_key = None
        requires_input = launch_mode == "notebook"

    kind = "SERVICE" if launch_mode in ("comfyui", "gradio") else "JOB"
    gpu = "L4" if ("L4" in info or "Compute units" in info or is_latest) else "T4"

    pretty_stem = stem.replace("_", " ").strip()
    if launch_mode == "comfyui" and not pretty_stem.lower().startswith("comfyui"):
        name = f"ComfyUI · {pretty_stem}"
    elif launch_mode == "gradio" and not pretty_stem.lower().startswith("gradio"):
        name = f"Gradio · {pretty_stem}"
    else:
        name = pretty_stem

    params: list[dict[str, Any]] = []
    if low_vram_key == "offload_models_for_low_VRAM":
        params.append(
            {
                "key": "offload_models_for_low_VRAM",
                "label": "低显存模型卸载模式",
                "type": "boolean",
                "default": low_vram_default,
                "description": "启用 --cache-none 与低显存卸载策略，避免 16GB T4 显存溢出",
            }
        )
    elif low_vram_key == "using_T4_GPU":
        params.append(
            {
                "key": "using_T4_GPU",
                "label": "T4 GPU 显存优化",
                "type": "boolean",
                "default": low_vram_default,
                "description": "针对 T4 16GB 显存自动启用 --cache-none 缓存回收",
            }
        )
    if has_manager:
        params.append(
            {
                "key": "include_manager",
                "label": "安装 ComfyUI-Manager 插件",
                "type": "boolean",
                "default": False,
                "description": "勾选后自动安装 ComfyUI-Manager 以便在界面内管理自定义节点",
            }
        )
    if prompt_key and launch_mode == "notebook":
        params.append(
            {
                "key": prompt_key,
                "label": "生成提示词 / 输入文本（留空使用 Notebook 默认值）",
                "type": "textarea",
                "default": "",
                "description": f"覆盖 Notebook 中的 {prompt_key} 表单参数",
            }
        )

    tags = [cat_label]
    if launch_mode == "comfyui":
        tags.extend(["ComfyUI", "WebUI"])
    elif launch_mode == "gradio":
        tags.extend(["Gradio", "WebUI"])
    else:
        tags.append("无头脚本")
    if is_latest:
        tags.append("最新")
    tags.append("上游同步")

    if launch_mode == "comfyui":
        wf_note = (
            f"启动前自动同步 {len(workflow_files)} 个官方 Workflow JSON 到 ComfyUI Workflows 面板；"
            if workflow_files
            else ""
        )
        notes = f"{wf_note}首次启动需下载模型权重（约 3~10 分钟），端口 8188 就绪后自动回填 Cloudflare 公网访问地址。"
    elif launch_mode == "gradio":
        notes = "自动以 Gradio Web UI 模式在 7860 端口启动，并自动配置 Cloudflare 公网访问隧道。"
    else:
        input_note = (
            "如需输入参考图/视频/音频，请先通过「远程文件」上传至 /content/ComfyUI/input（或通过环境变量 COLAB_INPUT_MEDIA 指定路径）。"
            if requires_input
            else "无需预先上传素材，直接一键运行即可在 /content/ComfyUI/output 查看生成结果。"
        )
        notes = f"从上游仓库自动同步的无头 Notebook 配方。{input_note}"

    return _enrich_recipe_row(
        {
            "id": rid,
            "name": name[:100],
            "description": info or f"上游同步自 Isi-dev/Google-Colab_Notebooks ({nb_path})",
            "upstream_info": info,
            "category": cat_key,
            "category_label": cat_label,
            "featured": bool(is_latest or launch_mode in ("comfyui", "gradio")),
            "is_latest": is_latest,
            "launch_mode": launch_mode,
            "kind": kind,
            "source_repo": ISI_REPO_GIT_URL,
            "source_branch": ISI_REPO_BRANCH,
            "notebook_path": nb_path,
            "workflow_files": workflow_files,
            "recommended_variant": "VARIANT_GPU",
            "recommended_accelerator": gpu,
            "recommended_shape": "SHAPE_STANDARD",
            "min_free_vram_mb": 18000 if gpu == "L4" else 10240,
            "exclusive_runtime": True,
            "health_port": 8188 if launch_mode == "comfyui" else (7860 if launch_mode == "gradio" else None),
            "health_path": "/system_stats" if launch_mode == "comfyui" else ("/" if launch_mode == "gradio" else "/health"),
            "enable_tunnel": kind == "SERVICE",
            "supports_hf_token": has_hf,
            "supports_civitai_token": has_civitai,
            "requires_input_media": requires_input,
            "tags": tags,
            "params": params,
            "notes": notes,
            "blob_sha": blob_sha,
        }
    )


async def _github_get_json(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
) -> dict[str, Any]:
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            resp = await client.get(url, headers=headers, timeout=25.0)
            if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
                raise ColabAPIError(
                    "GitHub API rate limit exceeded. Configure RECIPE_SYNC_GITHUB_TOKEN to increase quota.",
                    status_code=502,
                    reason="GITHUB_RATE_LIMITED",
                )
            if resp.status_code >= 500 and attempt < 2:
                await asyncio.sleep(0.4 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise ColabAPIError(
                    f"GitHub API request failed ({resp.status_code}): {resp.text[:240]}",
                    status_code=502,
                    reason="GITHUB_API_ERROR",
                )
            data = resp.json()
            if not isinstance(data, dict):
                raise ColabAPIError("Unexpected non-object JSON from GitHub API.", status_code=502)
            return data
        except ColabAPIError:
            raise
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt < 2:
                await asyncio.sleep(0.4 * (attempt + 1))
                continue
            raise ColabAPIError(
                f"Failed to contact GitHub API: {exc}",
                status_code=502,
                reason="GITHUB_NETWORK_ERROR",
            ) from exc
    raise ColabAPIError(f"Failed to contact GitHub API: {last_exc}", status_code=502, reason="GITHUB_NETWORK_ERROR")


async def sync_recipes_from_upstream(
    session: Session,
    *,
    trigger: str = "manual",
    force: bool = True,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> RecipeSyncResultOut:
    """
    Syncs the Isi-dev/Google-Colab_Notebooks repository metadata (tree, README, workflows,
    and newly added notebooks) into SQLite while preserving curated Chinese entries.
    """
    lock = _get_sync_lock()
    if lock.locked():
        if trigger == "manual":
            raise ColabAPIError(
                "Upstream recipe repository sync is already in progress.",
                status_code=409,
                reason="RECIPE_SYNC_IN_PROGRESS",
            )
        state = get_or_create_sync_state(session)
        return RecipeSyncResultOut(changed=False, sync_status=sync_state_to_out(state))

    async with lock:
        state = get_or_create_sync_state(session)
        prev_catalog, state = _load_active_catalog(session)
        prev_by_path = {item["notebook_path"]: item for item in prev_catalog}
        bundled_by_path = {item["notebook_path"]: item for item in _load_raw_catalog()}

        now = utcnow()
        state.status = "syncing"
        state.last_sync_trigger = trigger
        state.last_attempt_at = now
        state.updated_at = now
        session.add(state)
        session.commit()

        settings = get_settings()
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "colab-console-recipe-sync",
        }
        gh_token = settings.recipe_sync_github_token.strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"

        tree_url = f"{_GITHUB_API_BASE}/repos/{state.repo_owner}/{state.repo_name}/git/trees/{quote(state.branch, safe='')}?recursive=1"
        readme_url = f"{_GITHUB_API_BASE}/repos/{state.repo_owner}/{state.repo_name}/readme?ref={quote(state.branch, safe='')}"

        try:
            async with httpx.AsyncClient(transport=transport) as client:
                tree_resp = await _github_get_json(client, tree_url, headers)
                if tree_resp.get("truncated"):
                    raise ColabAPIError(
                        "Upstream GitHub tree response was truncated; retaining existing catalog.",
                        status_code=502,
                        reason="GITHUB_TREE_TRUNCATED",
                    )
                tree_sha = str(tree_resp.get("sha") or "").strip()
                tree_items = tree_resp.get("tree") or []

                # Short-circuit when tree SHA hasn't changed and sync isn't forced
                if not force and tree_sha and state.last_tree_sha == tree_sha and state.synced_catalog_json:
                    done_at = utcnow()
                    state.status = "ok"
                    state.last_synced_at = done_at
                    state.next_sync_at = (
                        done_at + timedelta(minutes=state.sync_interval_minutes)
                        if state.auto_sync_enabled
                        else None
                    )
                    state.last_error = ""
                    state.added_count = 0
                    state.updated_count = 0
                    state.removed_count = 0
                    state.total_recipes = len(prev_catalog)
                    state.updated_at = done_at
                    session.add(state)
                    session.commit()
                    session.refresh(state)
                    out = sync_state_to_out(state, active_count=len(prev_catalog))
                    return RecipeSyncResultOut(changed=False, sync_status=out)

                tree_blobs_by_path: dict[str, dict[str, Any]] = {}
                wf_by_dir: dict[str, list[str]] = {}
                for node in tree_items:
                    if not isinstance(node, dict) or node.get("type") != "blob":
                        continue
                    rel = str(node.get("path") or "").strip()
                    if not _is_safe_repo_rel_path(rel):
                        continue
                    tree_blobs_by_path[rel] = node
                    if rel.lower().endswith(".json"):
                        parent = PurePosixPath(rel).parent.as_posix()
                        wf_by_dir.setdefault(parent, []).append(rel)
                for wf_list in wf_by_dir.values():
                    wf_list.sort()

                readme_resp = await _github_get_json(client, readme_url, headers)
                raw_b64 = str(readme_resp.get("content") or "")
                try:
                    readme_text = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
                except Exception as exc:
                    raise ColabAPIError(
                        f"Failed to decode upstream README content: {exc}",
                        status_code=502,
                        reason="GITHUB_DECODE_ERROR",
                    ) from exc

                latest_paths, ordered_entries = _parse_upstream_readme(readme_text)
                if not ordered_entries:
                    raise ColabAPIError(
                        "Upstream README yielded no valid notebook entries; retaining existing catalog.",
                        status_code=502,
                        reason="UPSTREAM_EMPTY_CATALOG",
                    )

                # Reserve stable IDs for all curated and surviving existing recipes upfront
                # so newly synthesized upstream notebooks can never collide with them.
                used_ids: set[str] = set()
                for _sec, nb_path, _info in ordered_entries:
                    if nb_path not in tree_blobs_by_path:
                        continue
                    curated_check = bundled_by_path.get(nb_path)
                    if curated_check is not None and curated_check.get("id"):
                        used_ids.add(str(curated_check["id"]))
                        continue
                    prev_check = prev_by_path.get(nb_path)
                    if prev_check is not None and prev_check.get("id"):
                        used_ids.add(str(prev_check["id"]))

                merged: list[dict[str, Any]] = []
                emitted_ids: set[str] = set()
                new_paths: set[str] = set()
                added = 0
                updated = 0
                blob_fetches = 0

                def _ensure_unique_id(candidate_id: str) -> str:
                    rid = candidate_id
                    if rid in emitted_ids:
                        idx = 2
                        while f"{candidate_id}-{idx}" in used_ids or f"{candidate_id}-{idx}" in emitted_ids:
                            idx += 1
                        rid = f"{candidate_id}-{idx}"
                    used_ids.add(rid)
                    emitted_ids.add(rid)
                    return rid

                for section, nb_path, info in ordered_entries:
                    blob = tree_blobs_by_path.get(nb_path)
                    if blob is None:
                        continue
                    blob_sha = str(blob.get("sha") or "")
                    blob_size = int(blob.get("size") or 0)
                    is_latest = nb_path in latest_paths
                    new_paths.add(nb_path)

                    parent_dir = PurePosixPath(nb_path).parent.as_posix()
                    wfs = list(wf_by_dir.get(parent_dir, [])) if parent_dir.startswith("ComfyUI/") else []
                    if (
                        nb_path == "Contributions/LorasRef2vaHf_Minimax_H3_0_2.ipynb"
                        and "Contributions/MiniMax_H3_ref2va_turbo_loras.json" in wf_by_dir.get("Contributions", [])
                    ):
                        wfs = ["Contributions/MiniMax_H3_ref2va_turbo_loras.json"]

                    prev_item = prev_by_path.get(nb_path)
                    curated = bundled_by_path.get(nb_path)

                    if curated is not None:
                        entry = dict(curated)
                        entry["id"] = _ensure_unique_id(str(entry["id"]))
                        entry["is_latest"] = is_latest
                        entry["upstream_info"] = info
                        entry["workflow_files"] = wfs
                        entry["blob_sha"] = blob_sha
                        if is_latest:
                            entry["featured"] = True
                        entry = _enrich_recipe_row(entry)
                        if prev_item is None:
                            added += 1
                        elif (
                            (prev_item.get("blob_sha") and prev_item.get("blob_sha") != blob_sha)
                            or prev_item.get("workflow_files") != wfs
                            or bool(prev_item.get("is_latest")) != is_latest
                            or prev_item.get("upstream_info") != info
                        ):
                            updated += 1
                        merged.append(entry)
                    elif prev_item is not None and prev_item.get("blob_sha") == blob_sha:
                        entry = dict(prev_item)
                        entry["id"] = _ensure_unique_id(str(entry["id"]))
                        entry["is_latest"] = is_latest
                        entry["upstream_info"] = info
                        entry["workflow_files"] = wfs
                        if is_latest:
                            entry["featured"] = True
                        entry = _enrich_recipe_row(entry)
                        if (
                            prev_item.get("workflow_files") != wfs
                            or bool(prev_item.get("is_latest")) != is_latest
                            or prev_item.get("upstream_info") != info
                        ):
                            updated += 1
                        merged.append(entry)
                    else:
                        inspected: Optional[dict[str, Any]] = None
                        if (
                            blob_sha
                            and blob_size <= _MAX_BLOB_INSPECT_BYTES
                            and blob_fetches < _MAX_BLOB_INSPECT_COUNT
                        ):
                            blob_url = (
                                f"{_GITHUB_API_BASE}/repos/{state.repo_owner}/{state.repo_name}/git/blobs/{blob_sha}"
                            )
                            try:
                                blob_fetches += 1
                                blob_data = await _github_get_json(client, blob_url, headers)
                                nb_raw = base64.b64decode(str(blob_data.get("content") or "")).decode(
                                    "utf-8", errors="replace"
                                )
                                inspected = _inspect_notebook_code(json.loads(nb_raw))
                            except Exception as exc:
                                logger.debug("Skipping deep inspection for %s: %s", nb_path, exc)

                        preserved_id = (
                            str(prev_item["id"])
                            if (prev_item is not None and prev_item.get("id") and str(prev_item["id"]) not in emitted_ids)
                            else None
                        )
                        entry = _synthesize_upstream_recipe(
                            section=section,
                            nb_path=nb_path,
                            info=info,
                            is_latest=is_latest,
                            workflow_files=wfs,
                            blob_sha=blob_sha,
                            inspected=inspected,
                            used_ids=used_ids,
                            preferred_id=preserved_id,
                        )
                        emitted_ids.add(entry["id"])
                        if prev_item is None:
                            added += 1
                        else:
                            updated += 1
                        merged.append(entry)

                if not merged:
                    raise ColabAPIError(
                        "No valid upstream notebooks matched repository tree; retaining existing catalog.",
                        status_code=502,
                        reason="UPSTREAM_EMPTY_CATALOG",
                    )

                removed = sum(1 for old_path in prev_by_path if old_path not in new_paths)
                changed = (
                    added > 0
                    or updated > 0
                    or removed > 0
                    or (bool(tree_sha) and state.last_tree_sha != tree_sha)
                    or not state.synced_catalog_json
                )

                done_at = utcnow()
                state.status = "ok"
                state.last_synced_at = done_at
                state.next_sync_at = (
                    done_at + timedelta(minutes=state.sync_interval_minutes)
                    if state.auto_sync_enabled
                    else None
                )
                state.last_tree_sha = tree_sha
                state.last_error = ""
                state.total_recipes = len(merged)
                state.added_count = added
                state.updated_count = updated
                state.removed_count = removed
                state.synced_catalog_json = json.dumps(merged, ensure_ascii=False)
                state.updated_at = done_at
                session.add(state)
                session.commit()
                session.refresh(state)

                out = sync_state_to_out(state, active_count=len(merged))
                await event_bus.publish_global(
                    "recipes_synced",
                    {
                        "action": "synced",
                        "trigger": trigger,
                        "changed": changed,
                        "total_recipes": out.total_recipes,
                        "added_count": out.added_count,
                        "updated_count": out.updated_count,
                        "removed_count": out.removed_count,
                        "tree_sha": out.last_tree_sha,
                    },
                )
                return RecipeSyncResultOut(changed=changed, sync_status=out)
        except asyncio.CancelledError:
            fail_at = utcnow()
            state.status = "error" if state.last_synced_at else "idle"
            state.last_error = "Upstream recipe sync was cancelled before completion."
            state.next_sync_at = (
                fail_at + timedelta(minutes=state.sync_interval_minutes)
                if state.auto_sync_enabled
                else None
            )
            state.updated_at = fail_at
            session.add(state)
            session.commit()
            raise
        except Exception as exc:
            fail_at = utcnow()
            state.status = "error"
            state.last_error = str(exc)[:500]
            state.next_sync_at = (
                fail_at + timedelta(minutes=state.sync_interval_minutes)
                if state.auto_sync_enabled
                else None
            )
            state.updated_at = fail_at
            session.add(state)
            session.commit()
            session.refresh(state)
            await event_bus.publish_global(
                "recipes_synced",
                {
                    "action": "error",
                    "trigger": trigger,
                    "error": state.last_error,
                },
            )
            if isinstance(exc, ColabAPIError):
                raise
            raise ColabAPIError(
                f"Upstream recipe sync failed: {exc}",
                status_code=502,
                reason="RECIPE_SYNC_FAILED",
            ) from exc


async def run_recipe_auto_sync_pass(transport: Optional[httpx.AsyncBaseTransport] = None) -> bool:
    """Checks whether automatic recipe sync is due and runs a non-forced upstream sync."""
    with Session(get_engine()) as session:
        state = get_or_create_sync_state(session)
        if not state.auto_sync_enabled:
            return False
        now = utcnow()
        if state.next_sync_at is None:
            state.next_sync_at = now + timedelta(minutes=state.sync_interval_minutes)
            state.updated_at = now
            session.add(state)
            session.commit()
            return False
        if now < state.next_sync_at:
            return False
        try:
            await sync_recipes_from_upstream(session, trigger="auto", force=False, transport=transport)
            return True
        except Exception:
            logger.exception("Scheduled recipe repository auto-sync failed")
            return False


def _to_recipe_out(
    raw: dict[str, Any],
    imported_by_slug: dict[str, Project],
) -> RecipeOut:
    proj = imported_by_slug.get(raw["id"])
    return RecipeOut(
        id=raw["id"],
        name=raw["name"],
        description=raw["description"],
        upstream_info=raw.get("upstream_info", ""),
        category=raw["category"],
        category_label=raw["category_label"],
        featured=bool(raw.get("featured", False)),
        is_latest=bool(raw.get("is_latest", False)),
        launch_mode=raw["launch_mode"],
        kind=raw["kind"],
        source_repo=raw["source_repo"],
        source_branch=raw.get("source_branch", ISI_REPO_BRANCH),
        notebook_path=raw["notebook_path"],
        source_url=raw["source_url"],
        colab_url=raw["colab_url"],
        workflow_files=list(raw.get("workflow_files") or []),
        recommended_variant=raw.get("recommended_variant", "VARIANT_GPU"),
        recommended_accelerator=raw.get("recommended_accelerator", "T4"),
        recommended_shape=raw.get("recommended_shape", "SHAPE_STANDARD"),
        min_free_vram_mb=int(raw.get("min_free_vram_mb", 10240)),
        exclusive_runtime=bool(raw.get("exclusive_runtime", True)),
        health_port=raw.get("health_port"),
        health_path=raw.get("health_path", "/health"),
        enable_tunnel=bool(raw.get("enable_tunnel", False)),
        supports_hf_token=bool(raw.get("supports_hf_token", False)),
        supports_civitai_token=bool(raw.get("supports_civitai_token", False)),
        requires_input_media=bool(raw.get("requires_input_media", False)),
        tags=list(raw.get("tags") or []),
        params=[RecipeParamOut(**p) for p in (raw.get("params") or [])],
        notes=raw.get("notes", ""),
        imported_project_id=proj.id if proj else None,
        imported_project_name=proj.name if proj else None,
    )


def _fetch_imported_projects(session: Session, recipe_ids: list[str]) -> dict[str, Project]:
    if not recipe_ids:
        return {}
    rows = session.exec(select(Project).where(Project.slug.in_(recipe_ids))).all()  # type: ignore[attr-defined]
    return {p.slug: p for p in rows}


def list_recipes_catalog(
    session: Session,
    *,
    category: Optional[str] = None,
    launch_mode: Optional[str] = None,
    kind: Optional[str] = None,
    accelerator: Optional[str] = None,
    featured: Optional[bool] = None,
    q: Optional[str] = None,
) -> RecipeCatalogOut:
    all_raw, sync_state = _load_active_catalog(session)
    imported_by_slug = _fetch_imported_projects(session, [item["id"] for item in all_raw])

    cat_counts: dict[str, tuple[str, int]] = {}
    service_count = 0
    job_count = 0
    featured_count = 0

    for item in all_raw:
        c_key = item["category"]
        c_label = item["category_label"]
        prev = cat_counts.get(c_key)
        cat_counts[c_key] = (c_label, (prev[1] if prev else 0) + 1)
        if item["kind"] == "SERVICE":
            service_count += 1
        else:
            job_count += 1
        if item.get("featured"):
            featured_count += 1

    q_norm = (q or "").strip().lower()
    cat_norm = (category or "").strip().lower()
    mode_norm = (launch_mode or "").strip().lower()
    kind_norm = (kind or "").strip().upper()
    accel_norm = (accelerator or "").strip().upper()

    filtered: list[RecipeOut] = []
    for item in all_raw:
        if cat_norm and cat_norm != "all" and item["category"].lower() != cat_norm:
            continue
        if mode_norm and mode_norm != "all" and item["launch_mode"].lower() != mode_norm:
            continue
        if kind_norm and kind_norm != "ALL" and item["kind"].upper() != kind_norm:
            continue
        if accel_norm and accel_norm != "ALL" and item["recommended_accelerator"].upper() != accel_norm:
            continue
        if featured is not None and bool(item.get("featured", False)) != featured:
            continue
        if q_norm:
            haystack = " ".join(
                [
                    item["id"],
                    item["name"],
                    item["description"],
                    item.get("upstream_info", ""),
                    item["notebook_path"],
                    item["category_label"],
                    " ".join(item.get("tags") or []),
                ]
            ).lower()
            if q_norm not in haystack:
                continue
        filtered.append(_to_recipe_out(item, imported_by_slug))

    return RecipeCatalogOut(
        source_repo_url=ISI_REPO_WEB_URL,
        total=len(all_raw),
        filtered=len(filtered),
        service_count=service_count,
        job_count=job_count,
        featured_count=featured_count,
        categories=[
            RecipeCategorySummaryOut(key=k, label=label, count=cnt)
            for k, (label, cnt) in cat_counts.items()
        ],
        sync_status=sync_state_to_out(sync_state, active_count=len(all_raw)),
        items=filtered,
    )


def get_recipe_detail(session: Session, recipe_id: str) -> RecipeOut:
    all_raw, _ = _load_active_catalog(session)
    raw = next((item for item in all_raw if item["id"] == recipe_id), None)
    if raw is None:
        raise ColabAPIError(f"Recipe '{recipe_id}' not found.", status_code=404, reason="RECIPE_NOT_FOUND")
    imported_by_slug = _fetch_imported_projects(session, [recipe_id])
    return _to_recipe_out(raw, imported_by_slug)


def _resolve_accelerator_spec(
    recipe: dict[str, Any],
    preferred_accelerator: Optional[str],
    preferred_shape: Optional[str],
) -> tuple[str, str, str, int]:
    raw_acc = (
        recipe["recommended_accelerator"]
        if preferred_accelerator is None
        else preferred_accelerator.strip().upper()
    )
    if raw_acc not in _ALLOWED_ACCELERATORS:
        raise ColabAPIError(
            f"Unsupported preferred_accelerator '{raw_acc}'.",
            status_code=400,
            reason="INVALID_ACCELERATOR",
        )
    if raw_acc in ("", "CPU"):
        variant = "VARIANT_CPU"
        acc = ""
        shape = preferred_shape or "SHAPE_STANDARD"
        min_vram = 0
    elif raw_acc in ("V2_8", "V6E_1"):
        variant = "VARIANT_TPU"
        acc = raw_acc
        shape = preferred_shape or ("SHAPE_HIGHMEM" if raw_acc == "V6E_1" else "SHAPE_STANDARD")
        min_vram = 16384
    else:
        variant = "VARIANT_GPU"
        acc = raw_acc
        default_shape = (
            "SHAPE_HIGHMEM" if acc in ("A100", "H100") else recipe.get("recommended_shape", "SHAPE_STANDARD")
        )
        shape = preferred_shape or default_shape
        if acc == "T4":
            min_vram = min(int(recipe.get("min_free_vram_mb", 10240)), 12288)
        elif acc == "L4":
            min_vram = max(int(recipe.get("min_free_vram_mb", 18000)), 14000)
        else:
            min_vram = int(recipe.get("min_free_vram_mb", 18000))
    return variant, acc, shape, min_vram


def _validate_notebook_params(
    raw_params: dict[str, Union[bool, int, float, str]],
) -> dict[str, Union[bool, int, float, str]]:
    clean: dict[str, Union[bool, int, float, str]] = {}
    for k, v in raw_params.items():
        key = str(k).strip()
        if not _IDENT_RE.match(key) or key.startswith("__") or keyword.iskeyword(key):
            raise ColabAPIError(
                f"Invalid notebook parameter name '{key}'.",
                status_code=400,
                reason="INVALID_RECIPE_PARAM",
            )
        if isinstance(v, str):
            if len(v) > 8000 or _has_control_chars(v, allow_newlines=True):
                raise ColabAPIError(
                    f"Invalid value for notebook parameter '{key}'.",
                    status_code=400,
                    reason="INVALID_RECIPE_PARAM",
                )
            if v == "":
                continue
            clean[key] = v
        elif isinstance(v, float):
            if not math.isfinite(v):
                raise ColabAPIError(
                    f"Non-finite numeric value for notebook parameter '{key}'.",
                    status_code=400,
                    reason="INVALID_RECIPE_PARAM",
                )
            clean[key] = v
        elif isinstance(v, (bool, int)):
            clean[key] = v
        else:
            raise ColabAPIError(
                f"Unsupported type for notebook parameter '{key}'.",
                status_code=400,
                reason="INVALID_RECIPE_PARAM",
            )
    return clean


def _validate_extra_env(extra_env: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for k, v in extra_env.items():
        key = str(k).strip()
        if not _IDENT_RE.match(key):
            raise ColabAPIError(
                f"Invalid environment variable key '{key}'.",
                status_code=400,
                reason="INVALID_ENV_KEY",
            )
        if key.upper() in _RESERVED_ENV_KEYS:
            raise ColabAPIError(
                f"Environment variable '{key}' is reserved by Colab Console.",
                status_code=400,
                reason="RESERVED_ENV_KEY",
            )
        val = str(v)
        if len(val) > 4096 or _has_control_chars(val, allow_newlines=False):
            raise ColabAPIError(
                f"Invalid value for environment variable '{key}'.",
                status_code=400,
                reason="INVALID_ENV_VALUE",
            )
        clean[key] = val
    return clean


def _validate_input_media(raw_media: Optional[str]) -> str:
    clean = (raw_media or "").strip()
    if not clean:
        return ""
    if _has_control_chars(clean, allow_newlines=False):
        raise ColabAPIError("Invalid input_media path.", status_code=400, reason="INVALID_INPUT_MEDIA")
    normalized: list[str] = []
    for raw_seg in clean.split(","):
        seg = raw_seg.strip()
        if not seg:
            continue
        if "\\" in seg or seg.startswith("-"):
            raise ColabAPIError("Invalid input_media path.", status_code=400, reason="INVALID_INPUT_MEDIA")
        parts = PurePosixPath(seg).parts
        if not parts or any(p == ".." for p in parts) or parts == (".",):
            raise ColabAPIError(
                "input_media path must not contain path traversal segments ('..').",
                status_code=400,
                reason="INVALID_INPUT_MEDIA",
            )
        if seg.startswith("/"):
            if parts[:2] != ("/", "content") or len(parts) < 3:
                raise ColabAPIError(
                    "Absolute input_media paths must point to a file inside /content/.",
                    status_code=400,
                    reason="INVALID_INPUT_MEDIA",
                )
        normalized.append(PurePosixPath(*parts).as_posix())
    return ",".join(normalized)


async def launch_recipe(
    session: Session,
    recipe_id: str,
    body: RecipeLaunchIn,
    project_serializer,
) -> RecipeLaunchOut:
    all_raw, _ = _load_active_catalog(session)
    raw = next((item for item in all_raw if item["id"] == recipe_id), None)
    if raw is None:
        raise ColabAPIError(f"Recipe '{recipe_id}' not found.", status_code=404, reason="RECIPE_NOT_FOUND")

    if body.deploy_now and registry.mode == "mock" and not get_settings().allow_mock_local_exec:
        raise ColabAPIError(
            "Local workload deployment in mock mode is disabled. "
            "Set ALLOW_MOCK_LOCAL_EXEC=true only in trusted local development environments.",
            status_code=403,
            reason="MOCK_LOCAL_EXEC_DISABLED",
        )

    variant, accelerator, shape, min_vram = _resolve_accelerator_spec(
        raw,
        body.preferred_accelerator,
        body.preferred_shape,
    )
    validated_nb_params = _validate_notebook_params(body.notebook_params)
    validated_extra_env = _validate_extra_env(body.extra_env_vars)

    for token_label, token_val in (("hf_token", body.hf_token), ("civitai_token", body.civitai_token)):
        if token_val is not None and _has_control_chars(token_val, allow_newlines=False):
            raise ColabAPIError(f"Invalid {token_label}.", status_code=400, reason="INVALID_TOKEN")

    clean_input_media = _validate_input_media(body.input_media)

    nb_overrides: dict[str, Any] = {}
    for p in raw.get("params") or []:
        if p.get("type") == "boolean":
            nb_overrides[p["key"]] = bool(p.get("default", False))
    if raw["launch_mode"] == "comfyui":
        nb_overrides["use_cloudflare"] = False
        nb_overrides["use_interface_in_cell"] = False
        nb_overrides["use_ngrok"] = False
        if accelerator in ("L4", "A100", "H100"):
            if "using_T4_GPU" in nb_overrides and "using_T4_GPU" not in validated_nb_params:
                nb_overrides["using_T4_GPU"] = False
    elif raw["launch_mode"] == "gradio":
        nb_overrides["ui_mode"] = "Gradio Web UI"
    nb_overrides.update(validated_nb_params)

    repo_url = validate_git_repo_url(raw["source_repo"])
    branch = validate_git_branch(raw.get("source_branch", ISI_REPO_BRANCH))
    health_port = validate_health_port(raw.get("health_port"))
    health_path = validate_health_path(raw.get("health_path", "/health"))
    enable_tunnel = bool(raw["enable_tunnel"] if body.enable_tunnel is None else body.enable_tunnel)
    if raw["kind"] != "SERVICE":
        enable_tunnel = False
    exclusive = bool(raw["exclusive_runtime"] if body.exclusive_runtime is None else body.exclusive_runtime)
    proj_name = (body.project_name or "").strip() or raw["name"]

    vault = get_vault()
    reused = False
    existing_project: Optional[Project] = None
    if body.reuse_existing_project:
        existing_project = session.exec(select(Project).where(Project.slug == raw["id"])).first()

    existing_env: dict[str, str] = {}
    if existing_project and existing_project.enc_env_json:
        existing_env = vault.decrypt_json(existing_project.enc_env_json)

    # Preserve non-managed custom env vars/secrets saved on the reused project
    env_vars: dict[str, str] = {
        k: v for k, v in existing_env.items() if k not in _MANAGED_RECIPE_ENV_KEYS
    }
    env_vars.update(validated_extra_env)
    env_vars["COLAB_RECIPE_ID"] = raw["id"]
    env_vars["COLAB_RECIPE_NAME"] = proj_name
    env_vars["COLAB_NOTEBOOK_PATH"] = raw["notebook_path"]
    env_vars["COLAB_RECIPE_LAUNCH_MODE"] = raw["launch_mode"]
    if raw.get("workflow_files"):
        env_vars["COLAB_WORKFLOW_FILES"] = json.dumps(raw["workflow_files"], ensure_ascii=False)
    env_vars["COLAB_NB_OVERRIDES"] = json.dumps(nb_overrides, ensure_ascii=False)
    if health_port is not None:
        env_vars["PORT"] = str(health_port)
    if raw["launch_mode"] == "gradio":
        env_vars["GRADIO_SERVER_NAME"] = "0.0.0.0"
        env_vars["GRADIO_SERVER_PORT"] = str(health_port or 7860)

    if clean_input_media:
        env_vars["COLAB_INPUT_MEDIA"] = clean_input_media
    elif existing_env.get("COLAB_INPUT_MEDIA"):
        env_vars["COLAB_INPUT_MEDIA"] = existing_env["COLAB_INPUT_MEDIA"]

    hf_clean = (body.hf_token or "").strip()
    if hf_clean and not (hf_clean.startswith("••") or "••••" in hf_clean):
        env_vars["HF_TOKEN"] = hf_clean
    elif existing_env.get("HF_TOKEN"):
        env_vars["HF_TOKEN"] = existing_env["HF_TOKEN"]

    civ_clean = (body.civitai_token or "").strip()
    if civ_clean and not (civ_clean.startswith("••") or "••••" in civ_clean):
        env_vars["CIVITAI_TOKEN"] = civ_clean
    elif existing_env.get("CIVITAI_TOKEN"):
        env_vars["CIVITAI_TOKEN"] = existing_env["CIVITAI_TOKEN"]

    start_cmd = 'python3 -u "$COLAB_NOTEBOOK_RUNNER"'

    if existing_project is not None:
        reused = True
        project = existing_project
        project.name = proj_name
        project.description = raw["description"]
        project.kind = raw["kind"]
        project.source_type = "GIT"
        project.repo_url = repo_url
        project.branch = branch
        project.inline_script = ""
        project.install_cmd = ""
        project.start_cmd = start_cmd
        project.preferred_variant = variant
        project.preferred_accelerator = accelerator
        project.preferred_shape = shape
        project.exclusive_runtime = exclusive
        project.min_free_vram_mb = min_vram
        project.health_port = health_port
        project.health_path = health_path
        project.enable_tunnel = enable_tunnel
        project.enc_env_json = vault.encrypt_json(env_vars)
        project.updated_at = utcnow()
        session.add(project)
        session.commit()
        session.refresh(project)
    else:
        base_slug = (
            raw["id"]
            if not session.exec(select(Project).where(Project.slug == raw["id"])).first()
            else slugify(proj_name)
        )
        slug = base_slug
        idx = 1
        while session.exec(select(Project).where(Project.slug == slug)).first():
            idx += 1
            slug = f"{base_slug}-{idx}"

        project = Project(
            name=proj_name,
            slug=slug,
            description=raw["description"],
            kind=raw["kind"],
            source_type="GIT",
            repo_url=repo_url,
            branch=branch,
            inline_script="",
            install_cmd="",
            start_cmd=start_cmd,
            preferred_variant=variant,
            preferred_accelerator=accelerator,
            preferred_shape=shape,
            exclusive_runtime=exclusive,
            min_free_vram_mb=min_vram,
            health_port=health_port,
            health_path=health_path,
            enable_tunnel=enable_tunnel,
            checkpoint_dir="",
            checkpoint_target_uri="",
            enc_env_json=vault.encrypt_json(env_vars),
        )
        session.add(project)
        session.commit()
        session.refresh(project)

    dep_out = None
    if body.deploy_now:
        dep = await deploy_project(
            session,
            project,
            DeployRequestIn(
                runtime_id=body.runtime_id,
                force_new_runtime=body.force_new_runtime,
                trigger_reason=f"recipe:{raw['id']}",
            ),
        )
        dep_out = deployment_to_out(session, dep)

    return RecipeLaunchOut(
        recipe_id=raw["id"],
        project=project_serializer(session, project),
        deployment=dep_out,
        reused_project=reused,
    )
