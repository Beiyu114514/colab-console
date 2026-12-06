export interface SystemStatus {
  mode: "mock" | "live";
  has_google_oauth_config: boolean;
  authenticated: boolean;
  account_email: string | null;
  subscription_tier: string;
  colab_api_base_url: string;
  monitor_interval_seconds: number;
  token_refresh_lead_seconds: number;
}

export interface RuntimeSpec {
  variant: string;
  accelerator: string;
  shape: string;
  eligible: boolean;
  vram_gb: number | null;
  ram_gb: number | null;
  estimated_cu_per_hour: number;
  label: string;
}

export interface MetricSample {
  ts: string;
  gpu_name: string;
  gpu_util_pct: number;
  gpu_mem_used_mb: number;
  gpu_mem_total_mb: number;
  gpu_temp_c: number;
  cpu_pct: number;
  ram_used_mb: number;
  ram_total_mb: number;
  disk_used_gb: number;
  disk_total_gb: number;
  active_kernels: number;
}

export interface RuntimeItem {
  id: string;
  resource_name: string;
  display_name: string;
  provider_mode: string;
  variant: string;
  accelerator: string;
  shape: string;
  runtime_version: string;
  status: string;
  token_expire_at: string | null;
  token_ttl_seconds: number | null;
  last_error: string;
  last_seen_at: string | null;
  created_at: string;
  latest_metric: MetricSample | null;
  active_deployments: number;
  estimated_cu_per_hour: number;
  consumed_cu: number;
}

export interface DeploymentItem {
  id: string;
  project_id: string;
  project_name: string;
  project_kind: "JOB" | "SERVICE" | string;
  runtime_id: string;
  runtime_label: string;
  status: string;
  trigger_reason: string;
  pid: number | null;
  workdir: string;
  log_path: string;
  public_url: string;
  health_status: string;
  exit_code: number | null;
  error_message: string;
  checkpoint_synced_at: string | null;
  started_at: string;
  finished_at: string | null;
  updated_at: string;
}

export interface ProjectItem {
  id: string;
  name: string;
  slug: string;
  description: string;
  kind: "JOB" | "SERVICE";
  source_type: "GIT" | "UPLOAD" | "INLINE";
  repo_url: string;
  branch: string;
  inline_script: string;
  install_cmd: string;
  start_cmd: string;
  preferred_variant: string;
  preferred_accelerator: string;
  preferred_shape: string;
  exclusive_runtime: boolean;
  min_free_vram_mb: number;
  health_port: number | null;
  health_path: string;
  enable_tunnel: boolean;
  checkpoint_dir: string;
  checkpoint_target_uri: string;
  env_keys: string[];
  env_masked: Record<string, string>;
  created_at: string;
  updated_at: string;
  latest_deployment: DeploymentItem | null;
}

export interface KernelItem {
  id: string;
  name: string;
  execution_state: string;
  last_activity: string | null;
  connections: number;
}

export interface FileEntry {
  name: string;
  path: string;
  type: "file" | "directory";
  size: number | null;
  last_modified: string | null;
  mimetype: string | null;
}

export type AlertRuleType =
  | "RUNTIME_LOST"
  | "GPU_MEM_HIGH"
  | "JOB_FAILED"
  | "HEALTH_FAILED"
  | "CCU_BALANCE_LOW"
  | "CCU_BURN_RATE_HIGH"
  | "CCU_DAILY_USAGE_HIGH";

export interface AlertRule {
  id: string;
  name: string;
  rule_type: AlertRuleType;
  threshold: number;
  webhook_url: string;
  enabled: boolean;
  last_triggered_at: string | null;
  created_at: string;
}

export interface AlertEvent {
  id: string;
  rule_id: string | null;
  severity: string;
  rule_type: string;
  title: string;
  detail: string;
  runtime_id: string | null;
  deployment_id: string | null;
  delivered: boolean;
  created_at: string;
}

export type ComputeUnitSource = "live_api" | "estimated" | "mock";

export interface DashboardSummary {
  total_runtimes: number;
  ready_runtimes: number;
  total_projects: number;
  running_deployments: number;
  active_alerts_24h: number;
  avg_gpu_util_pct: number;
  total_vram_used_mb: number;
  total_vram_total_mb: number;
  compute_units_balance: number | null;
  compute_units_rate_hourly: number;
  compute_units_consumed_24h: number;
  compute_units_estimated_remaining_hours: number | null;
  compute_units_source: ComputeUnitSource | string;
}

export type UserRole = "admin" | "operator" | "viewer";

export interface ConsoleUser {
  id: string;
  username: string;
  display_name: string;
  role: UserRole;
  is_active: boolean;
  created_by: string;
  last_login_at: string | null;
  created_at: string;
}

export interface ConsoleAuthStatus {
  setup_required: boolean;
  authenticated: boolean;
  user: ConsoleUser | null;
}

export interface LoginResponse {
  access_token: string;
  token_type: string;
  expires_at: string;
  user: ConsoleUser;
}

export type RecipeLaunchMode = "comfyui" | "gradio" | "notebook";

export interface RecipeParam {
  key: string;
  label: string;
  type: "boolean" | "string" | "textarea" | "number";
  default: boolean | number | string;
  description: string;
}

export interface RecipeItem {
  id: string;
  name: string;
  description: string;
  upstream_info: string;
  category: string;
  category_label: string;
  featured: boolean;
  is_latest: boolean;
  launch_mode: RecipeLaunchMode;
  kind: "JOB" | "SERVICE";
  source_repo: string;
  source_branch: string;
  notebook_path: string;
  source_url: string;
  colab_url: string;
  workflow_files: string[];
  recommended_variant: string;
  recommended_accelerator: string;
  recommended_shape: string;
  min_free_vram_mb: number;
  exclusive_runtime: boolean;
  health_port: number | null;
  health_path: string;
  enable_tunnel: boolean;
  supports_hf_token: boolean;
  supports_civitai_token: boolean;
  requires_input_media: boolean;
  tags: string[];
  params: RecipeParam[];
  notes: string;
  imported_project_id: string | null;
  imported_project_name: string | null;
}

export interface RecipeCategorySummary {
  key: string;
  label: string;
  count: number;
}

export interface RecipeSyncStatus {
  repo_url: string;
  branch: string;
  auto_sync_enabled: boolean;
  sync_interval_minutes: number;
  status: "idle" | "syncing" | "ok" | "error";
  last_sync_trigger: string;
  last_synced_at: string | null;
  last_attempt_at: string | null;
  next_sync_at: string | null;
  last_tree_sha: string;
  last_error: string;
  total_recipes: number;
  added_count: number;
  updated_count: number;
  removed_count: number;
  using_synced_snapshot: boolean;
}

export interface RecipeSyncResult {
  changed: boolean;
  sync_status: RecipeSyncStatus;
}

export interface RecipeCatalog {
  source_repo_url: string;
  total: number;
  filtered: number;
  service_count: number;
  job_count: number;
  featured_count: number;
  categories: RecipeCategorySummary[];
  sync_status: RecipeSyncStatus;
  items: RecipeItem[];
}

export interface RecipeLaunchRequest {
  project_name?: string | null;
  preferred_accelerator?: string | null;
  preferred_shape?: "SHAPE_STANDARD" | "SHAPE_HIGHMEM" | null;
  exclusive_runtime?: boolean | null;
  enable_tunnel?: boolean | null;
  runtime_id?: string | null;
  force_new_runtime?: boolean;
  deploy_now?: boolean;
  reuse_existing_project?: boolean;
  hf_token?: string | null;
  civitai_token?: string | null;
  input_media?: string | null;
  notebook_params?: Record<string, boolean | number | string>;
  extra_env_vars?: Record<string, string>;
}

export interface RecipeLaunchResponse {
  recipe_id: string;
  project: ProjectItem;
  deployment: DeploymentItem | null;
  reused_project: boolean;
}

export interface ComputeUnitConfig {
  mode: "mock" | "live";
  poll_interval_seconds: number;
  daily_budget_cu: number | null;
  monthly_budget_cu: number | null;
  manual_balance_cu: number | null;
  manual_balance_updated_at: string | null;
  unit_price_usd: number;
  custom_rates: Record<string, number>;
  updated_at: string;
}

export interface ComputeUnitConfigUpdate {
  poll_interval_seconds?: number;
  daily_budget_cu?: number | null;
  monthly_budget_cu?: number | null;
  manual_balance_cu?: number | null;
  unit_price_usd?: number;
  custom_rates?: Record<string, number>;
}

export interface ComputeUnitSample {
  ts: string;
  source: ComputeUnitSource;
  balance: number | null;
  consumption_rate_hourly: number;
  estimated_rate_hourly: number;
  active_assignments: number;
  consumed_cu: number;
  free_quota_remaining: number | null;
  api_error: string;
}

export interface ComputeUnitBucket {
  bucket_start: string;
  label: string;
  consumed_cu: number;
  avg_rate_hourly: number;
  end_balance: number | null;
  sample_count: number;
}

export interface RuntimeComputeUsage {
  runtime_id: string;
  resource_name: string;
  display_name: string;
  variant: string;
  accelerator: string;
  shape: string;
  status: string;
  estimated_rate_hourly: number;
  total_consumed_cu: number;
  estimated_cost_usd: number;
  active_seconds: number;
  share_pct: number;
  started_at: string;
  ended_at: string | null;
  last_accounted_at: string;
}

export interface HardwareRateItem {
  rate_key: string;
  variant: string;
  accelerator: string;
  shape: string;
  label: string;
  default_cu_per_hour: number;
  effective_cu_per_hour: number;
  is_overridden: boolean;
  estimated_usd_per_hour: number;
  eligible: boolean | null;
}

export interface ComputeUnitsOverview {
  mode: "mock" | "live";
  account_email: string | null;
  subscription_tier: string;
  source: ComputeUnitSource;
  balance: number | null;
  consumption_rate_hourly: number;
  estimated_rate_hourly: number;
  active_assignments: number;
  estimated_remaining_hours: number | null;
  consumed_1h: number;
  consumed_24h: number;
  consumed_7d: number;
  consumed_30d: number;
  estimated_cost_24h_usd: number;
  estimated_cost_30d_usd: number;
  daily_budget_cu: number | null;
  monthly_budget_cu: number | null;
  daily_budget_used_pct: number | null;
  monthly_budget_used_pct: number | null;
  unit_price_usd: number;
  free_quota_remaining: number | null;
  free_quota_next_refill_at: string | null;
  eligible_gpus: string[];
  ineligible_gpus: string[];
  eligible_tpus: string[];
  ineligible_tpus: string[];
  last_sampled_at: string | null;
  api_error: string;
  config: ComputeUnitConfig;
  runtime_breakdown: RuntimeComputeUsage[];
  rate_catalog: HardwareRateItem[];
}

export interface ComputeUnitsHistory {
  hours: number;
  samples: ComputeUnitSample[];
  buckets: ComputeUnitBucket[];
}
