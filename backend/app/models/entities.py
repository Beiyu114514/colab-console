from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String, TypeDecorator
from sqlmodel import Field, SQLModel


class UTCDateTime(TypeDecorator):
    """Normalizes datetimes to UTC in SQLite/SQL and always restores UTC-aware datetimes on read."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], _dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: Optional[datetime], _dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class OAuthAccount(SQLModel, table=True):
    __tablename__ = "oauth_accounts"

    id: str = Field(default_factory=lambda: new_id("acc"), primary_key=True)
    email: str = Field(index=True, unique=True)
    display_name: str = ""
    subscription_tier: str = Field(default="SUBSCRIPTION_TIER_FREE")
    mode: str = Field(default="mock")  # mock | live
    enc_access_token: str = ""
    enc_refresh_token: str = ""
    scopes: str = ""
    expires_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class RuntimeRecord(SQLModel, table=True):
    __tablename__ = "runtimes"

    id: str = Field(default_factory=lambda: new_id("rt"), primary_key=True)
    resource_name: str = Field(index=True, unique=True)  # e.g. runtimes/abc123
    display_name: str = ""
    provider_mode: str = Field(default="mock")  # mock | live
    variant: str = Field(default="VARIANT_GPU")  # VARIANT_CPU | VARIANT_GPU | VARIANT_TPU
    accelerator: str = Field(default="T4")
    shape: str = Field(default="SHAPE_STANDARD")  # SHAPE_STANDARD | SHAPE_HIGHMEM
    runtime_version: str = ""
    enc_proxy_url: str = ""
    enc_proxy_token: str = ""
    token_expire_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    status: str = Field(default="PROVISIONING")  # PROVISIONING | READY | UNREACHABLE | DELETED
    operation_name: str = ""
    monitor_session_id: str = ""
    last_error: str = ""
    last_seen_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class Project(SQLModel, table=True):
    __tablename__ = "projects"

    id: str = Field(default_factory=lambda: new_id("prj"), primary_key=True)
    name: str = Field(index=True)
    slug: str = Field(index=True, unique=True)
    description: str = ""
    kind: str = Field(default="JOB")  # JOB | SERVICE
    source_type: str = Field(default="GIT")  # GIT | UPLOAD | INLINE
    repo_url: str = ""
    branch: str = Field(default="main")
    inline_script: str = ""
    install_cmd: str = ""
    start_cmd: str = ""
    preferred_variant: str = Field(default="VARIANT_GPU")
    preferred_accelerator: str = Field(default="T4")
    preferred_shape: str = Field(default="SHAPE_STANDARD")
    exclusive_runtime: bool = Field(default=False)
    min_free_vram_mb: int = Field(default=2048)
    health_port: Optional[int] = None
    health_path: str = Field(default="/health")
    enable_tunnel: bool = Field(default=False)
    checkpoint_dir: str = ""
    checkpoint_target_uri: str = ""
    enc_env_json: str = ""
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class Deployment(SQLModel, table=True):
    __tablename__ = "deployments"

    id: str = Field(default_factory=lambda: new_id("dep"), primary_key=True)
    project_id: str = Field(foreign_key="projects.id", index=True)
    runtime_id: str = Field(foreign_key="runtimes.id", index=True)
    status: str = Field(
        default="PENDING"
    )  # PENDING | SYNCING | BUILDING | RUNNING | SUCCEEDED | FAILED | STOPPED | LOST
    trigger_reason: str = Field(default="manual")
    pid: Optional[int] = None
    workdir: str = ""
    log_path: str = ""
    public_url: str = ""
    health_status: str = Field(default="unknown")  # unknown | healthy | unhealthy
    exit_code: Optional[int] = None
    error_message: str = ""
    checkpoint_synced_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    started_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    finished_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class MetricSample(SQLModel, table=True):
    __tablename__ = "metric_samples"

    id: Optional[int] = Field(default=None, primary_key=True)
    runtime_id: str = Field(foreign_key="runtimes.id", index=True)
    ts: datetime = Field(default_factory=utcnow, index=True, sa_type=UTCDateTime)
    gpu_name: str = ""
    gpu_util_pct: float = 0.0
    gpu_mem_used_mb: float = 0.0
    gpu_mem_total_mb: float = 0.0
    gpu_temp_c: float = 0.0
    cpu_pct: float = 0.0
    ram_used_mb: float = 0.0
    ram_total_mb: float = 0.0
    disk_used_gb: float = 0.0
    disk_total_gb: float = 0.0
    active_kernels: int = 0


class AlertRule(SQLModel, table=True):
    __tablename__ = "alert_rules"

    id: str = Field(default_factory=lambda: new_id("alr"), primary_key=True)
    name: str
    rule_type: str  # RUNTIME_LOST | GPU_MEM_HIGH | JOB_FAILED | HEALTH_FAILED | CCU_BALANCE_LOW | CCU_BURN_RATE_HIGH | CCU_DAILY_USAGE_HIGH
    threshold: float = 90.0
    webhook_url: str = ""
    enabled: bool = Field(default=True)
    last_triggered_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class AlertEvent(SQLModel, table=True):
    __tablename__ = "alert_events"

    id: str = Field(default_factory=lambda: new_id("evt"), primary_key=True)
    rule_id: Optional[str] = Field(
        default=None,
        sa_column=Column(String, ForeignKey("alert_rules.id", ondelete="SET NULL"), nullable=True),
    )
    severity: str = Field(default="warn")  # info | warn | critical
    rule_type: str
    title: str
    detail: str = ""
    runtime_id: Optional[str] = None
    deployment_id: Optional[str] = None
    delivered: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow, index=True, sa_type=UTCDateTime)


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: str = Field(default_factory=lambda: new_id("usr"), primary_key=True)
    username: str = Field(index=True, unique=True)
    display_name: str = ""
    password_hash: str
    role: str = Field(default="viewer")  # admin | operator | viewer
    is_active: bool = Field(default=True)
    created_by: str = ""
    last_login_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class UserSession(SQLModel, table=True):
    __tablename__ = "user_sessions"

    id: str = Field(default_factory=lambda: new_id("ses"), primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True)
    token_hash: str = Field(index=True, unique=True)
    ip_address: str = ""
    user_agent: str = ""
    expires_at: datetime = Field(index=True, sa_type=UTCDateTime)
    revoked: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    last_used_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class RecipeSyncState(SQLModel, table=True):
    __tablename__ = "recipe_sync_states"

    id: str = Field(default="isi-dev-notebooks", primary_key=True)
    repo_owner: str = Field(default="Isi-dev")
    repo_name: str = Field(default="Google-Colab_Notebooks")
    branch: str = Field(default="main")
    auto_sync_enabled: bool = Field(default=False)
    sync_interval_minutes: int = Field(default=360)
    status: str = Field(default="idle")  # idle | syncing | ok | error
    last_sync_trigger: str = Field(default="")  # manual | auto | ""
    last_synced_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    last_attempt_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    next_sync_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    last_tree_sha: str = Field(default="")
    last_error: str = Field(default="")
    total_recipes: int = Field(default=0)
    added_count: int = Field(default=0)
    updated_count: int = Field(default=0)
    removed_count: int = Field(default=0)
    synced_catalog_json: str = Field(default="")
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class ComputeUnitSample(SQLModel, table=True):
    __tablename__ = "compute_unit_samples"

    id: Optional[int] = Field(default=None, primary_key=True)
    ts: datetime = Field(default_factory=utcnow, index=True, sa_type=UTCDateTime)
    provider_mode: str = Field(default="mock", index=True)  # mock | live
    account_email: str = Field(default="")
    subscription_tier: str = Field(default="SUBSCRIPTION_TIER_FREE")
    source: str = Field(default="estimated")  # live_api | estimated | mock
    balance: Optional[float] = Field(default=None)
    consumption_rate_hourly: float = Field(default=0.0)
    estimated_rate_hourly: float = Field(default=0.0)
    active_assignments: int = Field(default=0)
    consumed_cu: float = Field(default=0.0)
    free_quota_remaining: Optional[float] = Field(default=None)
    free_quota_next_refill_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    eligible_gpus_json: str = Field(default="[]")
    ineligible_gpus_json: str = Field(default="[]")
    eligible_tpus_json: str = Field(default="[]")
    ineligible_tpus_json: str = Field(default="[]")
    api_error: str = Field(default="")


class RuntimeComputeUsage(SQLModel, table=True):
    __tablename__ = "compute_unit_runtime_usage"

    runtime_id: str = Field(primary_key=True)
    resource_name: str = Field(default="")
    runtime_display_name: str = Field(default="")
    provider_mode: str = Field(default="mock", index=True)  # mock | live
    variant: str = Field(default="VARIANT_GPU")
    accelerator: str = Field(default="")
    shape: str = Field(default="SHAPE_STANDARD")
    status: str = Field(default="READY")  # READY | UNREACHABLE | DELETED
    estimated_rate_hourly: float = Field(default=0.0)
    total_consumed_cu: float = Field(default=0.0)
    active_seconds: float = Field(default=0.0)
    started_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    last_accounted_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    ended_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class ComputeUnitConfig(SQLModel, table=True):
    __tablename__ = "compute_unit_configs"

    mode: str = Field(primary_key=True)  # mock | live
    poll_interval_seconds: int = Field(default=60)
    daily_budget_cu: Optional[float] = Field(default=None)
    monthly_budget_cu: Optional[float] = Field(default=None)
    manual_balance_cu: Optional[float] = Field(default=None)
    manual_balance_updated_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    unit_price_usd: float = Field(default=0.10)
    custom_rates_json: str = Field(default="{}")
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class AppSetting(SQLModel, table=True):
    __tablename__ = "app_settings"

    key: str = Field(primary_key=True)
    value: str = Field(default="")
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
