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

export interface AlertRule {
  id: string;
  name: string;
  rule_type: "RUNTIME_LOST" | "GPU_MEM_HIGH" | "JOB_FAILED" | "HEALTH_FAILED";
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

export interface DashboardSummary {
  total_runtimes: number;
  ready_runtimes: number;
  total_projects: number;
  running_deployments: number;
  active_alerts_24h: number;
  avg_gpu_util_pct: number;
  total_vram_used_mb: number;
  total_vram_total_mb: number;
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
