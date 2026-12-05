from datetime import datetime, timezone
from typing import Annotated, Literal, Optional, Union

from pydantic import AfterValidator, BaseModel, Field, PlainSerializer, field_validator


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _serialize_utc(value: datetime) -> str:
    return _ensure_utc(value).isoformat().replace("+00:00", "Z")


UTCDatetime = Annotated[
    datetime,
    AfterValidator(_ensure_utc),
    PlainSerializer(_serialize_utc, return_type=str, when_used="json"),
]


class SystemStatusOut(BaseModel):
    mode: Literal["mock", "live"]
    has_google_oauth_config: bool
    authenticated: bool
    account_email: Optional[str] = None
    subscription_tier: str = "SUBSCRIPTION_TIER_FREE"
    colab_api_base_url: str
    monitor_interval_seconds: int
    token_refresh_lead_seconds: int


class RuntimeSpecOut(BaseModel):
    variant: str
    accelerator: str
    shape: str
    eligible: bool
    vram_gb: Optional[int] = None
    ram_gb: Optional[int] = None
    label: str


class RuntimeCreateIn(BaseModel):
    display_name: str = ""
    variant: str = "VARIANT_GPU"
    accelerator: str = "T4"
    shape: str = "SHAPE_STANDARD"
    runtime_id: Optional[str] = None


class LatestMetricOut(BaseModel):
    ts: UTCDatetime
    gpu_name: str
    gpu_util_pct: float
    gpu_mem_used_mb: float
    gpu_mem_total_mb: float
    gpu_temp_c: float
    cpu_pct: float
    ram_used_mb: float
    ram_total_mb: float
    disk_used_gb: float
    disk_total_gb: float
    active_kernels: int


class RuntimeOut(BaseModel):
    id: str
    resource_name: str
    display_name: str
    provider_mode: str
    variant: str
    accelerator: str
    shape: str
    runtime_version: str
    status: str
    token_expire_at: Optional[UTCDatetime] = None
    token_ttl_seconds: Optional[int] = None
    last_error: str
    last_seen_at: Optional[UTCDatetime] = None
    created_at: UTCDatetime
    latest_metric: Optional[LatestMetricOut] = None
    active_deployments: int = 0


class ProjectCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    slug: Optional[str] = None
    description: str = ""
    kind: Literal["JOB", "SERVICE"] = "JOB"
    source_type: Literal["GIT", "UPLOAD", "INLINE"] = "INLINE"
    repo_url: str = ""
    branch: str = "main"
    inline_script: str = ""
    install_cmd: str = ""
    start_cmd: str = Field(min_length=1)
    preferred_variant: str = "VARIANT_GPU"
    preferred_accelerator: str = "T4"
    preferred_shape: str = "SHAPE_STANDARD"
    exclusive_runtime: bool = False
    min_free_vram_mb: int = 2048
    health_port: Optional[int] = Field(default=None, ge=1, le=65535)
    health_path: str = "/health"
    enable_tunnel: bool = False
    checkpoint_dir: str = ""
    checkpoint_target_uri: str = ""
    env_vars: dict[str, str] = Field(default_factory=dict)

    @field_validator("name", "start_cmd")
    @classmethod
    def _reject_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Field must not be blank.")
        return value.strip()


class ProjectUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    description: Optional[str] = None
    kind: Optional[Literal["JOB", "SERVICE"]] = None
    source_type: Optional[Literal["GIT", "UPLOAD", "INLINE"]] = None
    repo_url: Optional[str] = None
    branch: Optional[str] = None
    inline_script: Optional[str] = None
    install_cmd: Optional[str] = None
    start_cmd: Optional[str] = Field(default=None, min_length=1)
    preferred_variant: Optional[str] = None
    preferred_accelerator: Optional[str] = None
    preferred_shape: Optional[str] = None
    exclusive_runtime: Optional[bool] = None
    min_free_vram_mb: Optional[int] = None
    health_port: Optional[int] = Field(default=None, ge=1, le=65535)
    health_path: Optional[str] = None
    enable_tunnel: Optional[bool] = None
    checkpoint_dir: Optional[str] = None
    checkpoint_target_uri: Optional[str] = None
    env_vars: Optional[dict[str, str]] = None

    @field_validator("name", "start_cmd")
    @classmethod
    def _reject_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not value.strip():
            raise ValueError("Field must not be blank.")
        return value.strip() if value is not None else None


class ProjectOut(BaseModel):
    id: str
    name: str
    slug: str
    description: str
    kind: str
    source_type: str
    repo_url: str
    branch: str
    inline_script: str
    install_cmd: str
    start_cmd: str
    preferred_variant: str
    preferred_accelerator: str
    preferred_shape: str
    exclusive_runtime: bool
    min_free_vram_mb: int
    health_port: Optional[int]
    health_path: str
    enable_tunnel: bool
    checkpoint_dir: str
    checkpoint_target_uri: str
    env_keys: list[str]
    env_masked: dict[str, str]
    created_at: UTCDatetime
    updated_at: UTCDatetime
    latest_deployment: Optional["DeploymentOut"] = None


class DeployRequestIn(BaseModel):
    runtime_id: Optional[str] = None
    force_new_runtime: bool = False
    trigger_reason: str = "manual"
    restore_checkpoint: bool = False


class DeploymentOut(BaseModel):
    id: str
    project_id: str
    project_name: str = ""
    project_kind: str = "JOB"
    runtime_id: str
    runtime_label: str = ""
    status: str
    trigger_reason: str
    pid: Optional[int]
    workdir: str
    log_path: str
    public_url: str
    health_status: str
    exit_code: Optional[int]
    error_message: str
    checkpoint_synced_at: Optional[UTCDatetime]
    started_at: UTCDatetime
    finished_at: Optional[UTCDatetime]
    updated_at: UTCDatetime


class KernelOut(BaseModel):
    id: str
    name: str
    execution_state: str
    last_activity: Optional[str] = None
    connections: int = 0


class FileEntryOut(BaseModel):
    name: str
    path: str
    type: Literal["file", "directory"]
    size: Optional[int] = None
    last_modified: Optional[str] = None
    mimetype: Optional[str] = None


class AlertRuleCreateIn(BaseModel):
    name: str
    rule_type: Literal["RUNTIME_LOST", "GPU_MEM_HIGH", "JOB_FAILED", "HEALTH_FAILED"]
    threshold: float = 90.0
    webhook_url: str = ""
    enabled: bool = True


class AlertRuleOut(BaseModel):
    id: str
    name: str
    rule_type: str
    threshold: float
    webhook_url: str
    enabled: bool
    last_triggered_at: Optional[UTCDatetime]
    created_at: UTCDatetime


class AlertEventOut(BaseModel):
    id: str
    rule_id: Optional[str]
    severity: str
    rule_type: str
    title: str
    detail: str
    runtime_id: Optional[str]
    deployment_id: Optional[str]
    delivered: bool
    created_at: UTCDatetime


class DashboardSummaryOut(BaseModel):
    total_runtimes: int
    ready_runtimes: int
    total_projects: int
    running_deployments: int
    active_alerts_24h: int
    avg_gpu_util_pct: float
    total_vram_used_mb: float
    total_vram_total_mb: float


class ModeSwitchIn(BaseModel):
    mode: Literal["mock", "live"]


UserRole = Literal["admin", "operator", "viewer"]


class UserOut(BaseModel):
    id: str
    username: str
    display_name: str
    role: UserRole
    is_active: bool
    created_by: str
    last_login_at: Optional[UTCDatetime] = None
    created_at: UTCDatetime


class ConsoleAuthStatusOut(BaseModel):
    setup_required: bool
    authenticated: bool
    user: Optional[UserOut] = None


class SetupAdminIn(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    display_name: str = ""
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class LoginOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: UTCDatetime
    user: UserOut


class UserCreateIn(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    display_name: str = ""
    password: str = Field(min_length=8, max_length=128)
    role: UserRole = "operator"
    is_active: bool = True


class UserUpdateIn(BaseModel):
    display_name: Optional[str] = None
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None
    new_password: Optional[str] = Field(default=None, min_length=8, max_length=128)


class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


RecipeLaunchMode = Literal["comfyui", "gradio", "notebook"]
RecipeParamType = Literal["boolean", "string", "textarea", "number"]


class RecipeParamOut(BaseModel):
    key: str
    label: str
    type: RecipeParamType = "string"
    default: Union[bool, int, float, str] = ""
    description: str = ""


class RecipeOut(BaseModel):
    id: str
    name: str
    description: str
    upstream_info: str
    category: str
    category_label: str
    featured: bool = False
    is_latest: bool = False
    launch_mode: RecipeLaunchMode
    kind: Literal["JOB", "SERVICE"]
    source_repo: str
    source_branch: str
    notebook_path: str
    source_url: str
    colab_url: str
    workflow_files: list[str] = Field(default_factory=list)
    recommended_variant: str = "VARIANT_GPU"
    recommended_accelerator: str = "T4"
    recommended_shape: str = "SHAPE_STANDARD"
    min_free_vram_mb: int = 10240
    exclusive_runtime: bool = True
    health_port: Optional[int] = None
    health_path: str = "/health"
    enable_tunnel: bool = False
    supports_hf_token: bool = False
    supports_civitai_token: bool = False
    requires_input_media: bool = False
    tags: list[str] = Field(default_factory=list)
    params: list[RecipeParamOut] = Field(default_factory=list)
    notes: str = ""
    imported_project_id: Optional[str] = None
    imported_project_name: Optional[str] = None


class RecipeCategorySummaryOut(BaseModel):
    key: str
    label: str
    count: int


class RecipeSyncStatusOut(BaseModel):
    repo_url: str
    branch: str
    auto_sync_enabled: bool
    sync_interval_minutes: int
    status: Literal["idle", "syncing", "ok", "error"]
    last_sync_trigger: str = ""
    last_synced_at: Optional[UTCDatetime] = None
    last_attempt_at: Optional[UTCDatetime] = None
    next_sync_at: Optional[UTCDatetime] = None
    last_tree_sha: str = ""
    last_error: str = ""
    total_recipes: int
    added_count: int = 0
    updated_count: int = 0
    removed_count: int = 0
    using_synced_snapshot: bool = False


class RecipeSyncConfigIn(BaseModel):
    auto_sync_enabled: Optional[bool] = None
    sync_interval_minutes: Optional[int] = Field(default=None, ge=15, le=10080)


class RecipeSyncTriggerIn(BaseModel):
    force: bool = True


class RecipeSyncResultOut(BaseModel):
    changed: bool
    sync_status: RecipeSyncStatusOut


class RecipeCatalogOut(BaseModel):
    source_repo_url: str
    total: int
    filtered: int
    service_count: int
    job_count: int
    featured_count: int
    categories: list[RecipeCategorySummaryOut]
    sync_status: RecipeSyncStatusOut
    items: list[RecipeOut]


class RecipeLaunchIn(BaseModel):
    project_name: Optional[str] = Field(default=None, max_length=120)
    preferred_accelerator: Optional[str] = None
    preferred_shape: Optional[Literal["SHAPE_STANDARD", "SHAPE_HIGHMEM"]] = None
    exclusive_runtime: Optional[bool] = None
    enable_tunnel: Optional[bool] = None
    runtime_id: Optional[str] = None
    force_new_runtime: bool = False
    deploy_now: bool = True
    reuse_existing_project: bool = True
    hf_token: Optional[str] = Field(default=None, max_length=512)
    civitai_token: Optional[str] = Field(default=None, max_length=512)
    input_media: Optional[str] = Field(default=None, max_length=2048)
    notebook_params: dict[str, Union[bool, int, float, str]] = Field(default_factory=dict)
    extra_env_vars: dict[str, str] = Field(default_factory=dict)


class RecipeLaunchOut(BaseModel):
    recipe_id: str
    project: ProjectOut
    deployment: Optional[DeploymentOut] = None
    reused_project: bool = False


ProjectOut.model_rebuild()
