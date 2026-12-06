import type {
  AlertEvent,
  AlertRule,
  ComputeUnitConfig,
  ComputeUnitConfigUpdate,
  ComputeUnitsHistory,
  ComputeUnitsOverview,
  ConsoleAuthStatus,
  ConsoleUser,
  DashboardSummary,
  DeploymentItem,
  FileEntry,
  KernelItem,
  LoginResponse,
  MetricSample,
  ProjectItem,
  RecipeCatalog,
  RecipeItem,
  RecipeLaunchRequest,
  RecipeLaunchResponse,
  RecipeSyncResult,
  RecipeSyncStatus,
  RuntimeItem,
  RuntimeSpec,
  SystemStatus,
  UserRole,
} from "./types";

export const API_BASE =
  process.env.NEXT_PUBLIC_API_BASE_URL?.replace(/\/$/, "") || "http://localhost:8000";

const LEGACY_TOKEN_STORAGE_KEY = "colab_console_session_token";
let onUnauthorizedHandler: (() => void) | null = null;

function clearLegacyStoredToken(): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.removeItem(LEGACY_TOKEN_STORAGE_KEY);
  } catch {
    // ignore storage errors
  }
}

clearLegacyStoredToken();

export function setUnauthorizedHandler(fn: (() => void) | null): void {
  onUnauthorizedHandler = fn;
}

export function sseUrl(path: string): string {
  return `${API_BASE}${path}`;
}

export function wsBaseUrl(): string {
  if (API_BASE.startsWith("https://")) {
    return "wss://" + API_BASE.slice("https://".length);
  }
  if (API_BASE.startsWith("http://")) {
    return "ws://" + API_BASE.slice("http://".length);
  }
  return API_BASE;
}

export function wsAuthUrl(path: string): string {
  return `${wsBaseUrl()}${path}`;
}

export function safeExternalHttpUrl(rawUrl: string | null | undefined): string | null {
  if (!rawUrl) return null;
  const trimmed = rawUrl.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.href;
    }
    return null;
  } catch {
    return null;
  }
}

function formatValidationDetail(detail: unknown): string {
  if (typeof detail === "string") {
    return detail;
  }
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const rec = item as { loc?: unknown; msg?: unknown };
          const msg = typeof rec.msg === "string" ? rec.msg : JSON.stringify(item);
          if (Array.isArray(rec.loc) && rec.loc.length > 0) {
            const locParts =
              rec.loc.length > 1 && ["body", "query", "path"].includes(String(rec.loc[0]))
                ? rec.loc.slice(1)
                : rec.loc;
            return `${locParts.map(String).join(".")}: ${msg}`;
          }
          return msg;
        }
        return String(item);
      })
      .filter(Boolean);
    return parts.join("; ");
  }
  if (detail && typeof detail === "object") {
    return JSON.stringify(detail);
  }
  return "";
}

function extractErrorMessage(rawText: string, fallback: string): string {
  const trimmed = rawText.trim();
  if (!trimmed) return fallback;
  try {
    const parsed = JSON.parse(trimmed) as { error?: unknown; detail?: unknown };
    if (parsed && typeof parsed === "object") {
      if (typeof parsed.error === "string" && parsed.error.trim()) {
        return parsed.error;
      }
      if (parsed.detail !== undefined && parsed.detail !== null) {
        const formatted = formatValidationDetail(parsed.detail);
        if (formatted) return formatted;
      }
    }
  } catch {
    // Non-JSON response body (e.g. reverse proxy 502/504 HTML or plain text)
  }
  return trimmed.slice(0, 300) || fallback;
}

function isConsoleSessionUnauthorized(res: Response, rawText: string): boolean {
  const scope = (res.headers.get("X-Auth-Scope") || "").trim().toLowerCase();
  if (scope === "console") {
    return true;
  }
  const trimmed = rawText.trim();
  if (!trimmed) {
    return false;
  }
  try {
    const parsed = JSON.parse(trimmed) as Record<string, unknown>;
    if (parsed && typeof parsed === "object") {
      // Upstream ColabAPIError responses return { error, reason, details } and must NOT log out the Console user
      if (typeof parsed.error === "string" && "reason" in parsed) {
        return false;
      }
      if ("detail" in parsed) {
        return true;
      }
    }
  } catch {
    // Non-JSON proxy 401 should not blindly drop the Console session
  }
  return false;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: "include",
    headers: {
      "X-Requested-With": "XMLHttpRequest",
      ...(init?.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...(init?.headers || {}),
    },
    cache: "no-store",
  });
  const rawText = await res.text();
  if (!res.ok) {
    if (
      res.status === 401 &&
      !path.startsWith("/api/v1/users/auth/") &&
      isConsoleSessionUnauthorized(res, rawText)
    ) {
      clearLegacyStoredToken();
      onUnauthorizedHandler?.();
    }
    throw new Error(extractErrorMessage(rawText, `HTTP ${res.status}`));
  }
  if (!rawText) {
    return undefined as T;
  }
  return JSON.parse(rawText) as T;
}

export const api = {
  // Console multi-user authentication & RBAC (HttpOnly cookie sessions)
  getConsoleAuthStatus: () => request<ConsoleAuthStatus>("/api/v1/users/auth/status"),
  setupInitialAdmin: async (body: {
    username: string;
    display_name: string;
    password: string;
  }) => {
    clearLegacyStoredToken();
    return request<LoginResponse>("/api/v1/users/auth/setup", {
      method: "POST",
      body: JSON.stringify(body),
    });
  },
  loginConsole: async (body: { username: string; password: string }) => {
    clearLegacyStoredToken();
    return request<LoginResponse>("/api/v1/users/auth/login", {
      method: "POST",
      body: JSON.stringify(body),
    });
  },
  logoutConsole: async () => {
    try {
      await request<{ status: string }>("/api/v1/users/auth/logout", { method: "POST" });
    } finally {
      clearLegacyStoredToken();
    }
  },
  changePassword: async (body: { current_password: string; new_password: string }) => {
    clearLegacyStoredToken();
    return request<LoginResponse>("/api/v1/users/auth/change-password", {
      method: "POST",
      body: JSON.stringify(body),
    });
  },
  listUsers: () => request<ConsoleUser[]>("/api/v1/users"),
  createUser: (body: {
    username: string;
    display_name: string;
    password: string;
    role: UserRole;
    is_active: boolean;
  }) =>
    request<ConsoleUser>("/api/v1/users", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateUser: (
    userId: string,
    body: {
      display_name?: string;
      role?: UserRole;
      is_active?: boolean;
      new_password?: string;
    }
  ) =>
    request<ConsoleUser>(`/api/v1/users/${userId}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteUser: (userId: string) =>
    request<{ status: string }>(`/api/v1/users/${userId}`, { method: "DELETE" }),

  // Auth & system (Colab API)
  getAuthStatus: () => request<SystemStatus>("/api/v1/auth/status"),
  switchMode: (mode: "mock" | "live") =>
    request<SystemStatus>("/api/v1/auth/mode", {
      method: "POST",
      body: JSON.stringify({ mode }),
    }),
  getGoogleLoginUrl: () => request<{ authorize_url: string }>("/api/v1/auth/google/login"),
  logout: () => request<{ status: string }>("/api/v1/auth/logout", { method: "POST" }),

  // Dashboard & alerts
  getDashboardSummary: () => request<DashboardSummary>("/api/v1/dashboard/summary"),
  // Compute units usage monitoring
  getComputeUnitsOverview: () => request<ComputeUnitsOverview>("/api/v1/compute-units/overview"),
  getComputeUnitsHistory: (hours = 24, limit = 360) => {
    const tzOffsetMinutes = -new Date().getTimezoneOffset();
    return request<ComputeUnitsHistory>(
      `/api/v1/compute-units/history?hours=${hours}&limit=${limit}&tz_offset_minutes=${tzOffsetMinutes}`
    );
  },
  sampleComputeUnits: () =>
    request<ComputeUnitsOverview>("/api/v1/compute-units/sample", { method: "POST" }),
  getComputeUnitsConfig: () => request<ComputeUnitConfig>("/api/v1/compute-units/config"),
  updateComputeUnitsConfig: (body: ComputeUnitConfigUpdate) =>
    request<ComputeUnitConfig>("/api/v1/compute-units/config", {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  listAlertRules: () => request<AlertRule[]>("/api/v1/alerts/rules"),
  createAlertRule: (body: {
    name: string;
    rule_type: AlertRule["rule_type"];
    threshold: number;
    webhook_url: string;
    enabled: boolean;
  }) =>
    request<AlertRule>("/api/v1/alerts/rules", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateAlertRule: (
    ruleId: string,
    body: { enabled: boolean; threshold?: number; webhook_url?: string }
  ) =>
    request<AlertRule>(`/api/v1/alerts/rules/${ruleId}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteAlertRule: (ruleId: string) =>
    request<{ status: string }>(`/api/v1/alerts/rules/${ruleId}`, { method: "DELETE" }),
  listAlertEvents: (limit = 30) => request<AlertEvent[]>(`/api/v1/alerts/events?limit=${limit}`),

  // Runtimes
  listSpecs: () => request<RuntimeSpec[]>("/api/v1/specs"),
  listRuntimes: () => request<RuntimeItem[]>("/api/v1/runtimes"),
  syncRuntimes: () => request<RuntimeItem[]>("/api/v1/runtimes/sync", { method: "POST" }),
  createRuntime: (body: {
    display_name: string;
    variant: string;
    accelerator: string;
    shape: string;
  }) =>
    request<RuntimeItem>("/api/v1/runtimes?wait=true", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  deleteRuntime: (runtimeId: string) =>
    request<{ status: string }>(`/api/v1/runtimes/${runtimeId}`, { method: "DELETE" }),
  refreshRuntimeToken: (runtimeId: string) =>
    request<RuntimeItem>(`/api/v1/runtimes/${runtimeId}/refresh-token`, { method: "POST" }),
  sampleRuntime: (runtimeId: string) =>
    request<MetricSample | null>(`/api/v1/runtimes/${runtimeId}/sample`, { method: "POST" }),
  getRuntimeMetrics: (runtimeId: string, minutes = 60) =>
    request<MetricSample[]>(`/api/v1/runtimes/${runtimeId}/metrics?minutes=${minutes}`),
  listKernels: (runtimeId: string) =>
    request<KernelItem[]>(`/api/v1/runtimes/${runtimeId}/kernels`),
  killKernel: (runtimeId: string, kernelId: string) =>
    request<{ status: string }>(`/api/v1/runtimes/${runtimeId}/kernels/${kernelId}`, {
      method: "DELETE",
    }),
  executeCode: (runtimeId: string, code: string) =>
    request<{
      stdout: string;
      stderr: string;
      result: string;
      error_name: string;
      error_value: string;
      exit_code: number;
    }>(`/api/v1/runtimes/${runtimeId}/execute`, {
      method: "POST",
      body: JSON.stringify({ code }),
    }),

  // Projects & deployments
  listProjects: () => request<ProjectItem[]>("/api/v1/projects"),
  getProject: (id: string) => request<ProjectItem>(`/api/v1/projects/${id}`),
  createProject: (body: Record<string, unknown>) =>
    request<ProjectItem>("/api/v1/projects", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateProject: (id: string, body: Record<string, unknown>) =>
    request<ProjectItem>(`/api/v1/projects/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteProject: (id: string) =>
    request<{ status: string }>(`/api/v1/projects/${id}`, { method: "DELETE" }),
  deployProject: (
    id: string,
    body: {
      runtime_id?: string | null;
      force_new_runtime?: boolean;
      restore_checkpoint?: boolean;
      trigger_reason?: string;
    } = {}
  ) =>
    request<DeploymentItem>(`/api/v1/projects/${id}/deploy`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  listDeployments: (params?: { project_id?: string; runtime_id?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (params?.project_id) q.set("project_id", params.project_id);
    if (params?.runtime_id) q.set("runtime_id", params.runtime_id);
    if (params?.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return request<DeploymentItem[]>(`/api/v1/deployments${qs ? `?${qs}` : ""}`);
  },
  getDeployment: (id: string) => request<DeploymentItem>(`/api/v1/deployments/${id}`),
  stopDeployment: (id: string) =>
    request<DeploymentItem>(`/api/v1/deployments/${id}/stop`, { method: "POST" }),
  redeployDeployment: (id: string, forceNew = true, restoreCkpt = true) =>
    request<DeploymentItem>(
      `/api/v1/deployments/${id}/redeploy?force_new_runtime=${forceNew}&restore_checkpoint=${restoreCkpt}`,
      { method: "POST" }
    ),
  syncCheckpoint: (id: string) =>
    request<{ message: string; target: string }>(`/api/v1/deployments/${id}/checkpoint`, {
      method: "POST",
    }),
  getDeploymentLogs: (id: string, offset = 0) =>
    request<{ deployment_id: string; content: string; next_offset: number; status: string }>(
      `/api/v1/deployments/${id}/logs?offset=${offset}`
    ),

  // One-click recipes catalog
  listRecipes: (params?: {
    category?: string;
    launch_mode?: string;
    kind?: string;
    accelerator?: string;
    featured?: boolean;
    q?: string;
  }) => {
    const q = new URLSearchParams();
    if (params?.category) q.set("category", params.category);
    if (params?.launch_mode) q.set("launch_mode", params.launch_mode);
    if (params?.kind) q.set("kind", params.kind);
    if (params?.accelerator) q.set("accelerator", params.accelerator);
    if (params?.featured !== undefined) q.set("featured", String(params.featured));
    if (params?.q) q.set("q", params.q);
    const qs = q.toString();
    return request<RecipeCatalog>(`/api/v1/recipes${qs ? `?${qs}` : ""}`);
  },
  getRecipe: (recipeId: string) => request<RecipeItem>(`/api/v1/recipes/${encodeURIComponent(recipeId)}`),
  getRecipeSyncStatus: () => request<RecipeSyncStatus>("/api/v1/recipes/sync"),
  syncRecipes: (force = true) =>
    request<RecipeSyncResult>("/api/v1/recipes/sync", {
      method: "POST",
      body: JSON.stringify({ force }),
    }),
  updateRecipeSyncConfig: (body: {
    auto_sync_enabled?: boolean;
    sync_interval_minutes?: number;
  }) =>
    request<RecipeSyncStatus>("/api/v1/recipes/sync/config", {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  launchRecipe: (recipeId: string, body: RecipeLaunchRequest = {}) =>
    request<RecipeLaunchResponse>(`/api/v1/recipes/${encodeURIComponent(recipeId)}/launch`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // Files
  listFiles: (runtimeId: string, path = "content") =>
    request<FileEntry[]>(
      `/api/v1/runtimes/${runtimeId}/files?path=${encodeURIComponent(path)}`
    ),
  mkdir: (runtimeId: string, path: string) =>
    request<{ status: string }>(`/api/v1/runtimes/${runtimeId}/files/mkdir`, {
      method: "POST",
      body: JSON.stringify({ path }),
    }),
  uploadFile: (runtimeId: string, directory: string, file: File) => {
    const fd = new FormData();
    fd.append("directory", directory);
    fd.append("file", file);
    return request<{ status: string; path: string; size: number }>(
      `/api/v1/runtimes/${runtimeId}/files/upload`,
      { method: "POST", body: fd }
    );
  },
  deleteFile: (runtimeId: string, path: string) =>
    request<{ status: string }>(
      `/api/v1/runtimes/${runtimeId}/files?path=${encodeURIComponent(path)}`,
      { method: "DELETE" }
    ),
  downloadUrl: (runtimeId: string, path: string) =>
    `${API_BASE}/api/v1/runtimes/${runtimeId}/files/download?path=${encodeURIComponent(path)}`,
};

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
}

export function formatTtl(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds <= 0) return "已过期";
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${m}m ${s}s`;
}

export function formatTier(tier: string): string {
  if (tier.includes("PRO_PLUS")) return "Colab Pro+";
  if (tier.includes("PRO")) return "Colab Pro";
  return "Colab Free";
}

export function formatComputeUnits(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return value.toFixed(digits);
}

export function formatDurationHours(hours: number | null | undefined): string {
  if (hours === null || hours === undefined || !Number.isFinite(hours)) return "—";
  if (hours <= 0) return "0 小时";
  if (hours < 1) {
    return `${Math.max(1, Math.round(hours * 60))} 分钟`;
  }
  if (hours < 48) {
    return `${hours.toFixed(1)} 小时`;
  }
  const days = hours / 24;
  return `${hours.toFixed(1)} 小时 (≈ ${days.toFixed(1)} 天)`;
}

export function formatActiveSeconds(seconds: number | null | undefined): string {
  if (!seconds || seconds <= 0) return "0m";
  const totalMin = Math.floor(seconds / 60);
  const h = Math.floor(totalMin / 60);
  const m = totalMin % 60;
  if (h <= 0) return `${Math.max(1, m)}m`;
  return `${h}h ${m}m`;
}

export function formatCcuSource(source: string): {
  label: string;
  variant: "success" | "warning" | "info" | "secondary";
} {
  if (source === "live_api") {
    return { label: "Colab 实时 API", variant: "success" };
  }
  if (source === "mock") {
    return { label: "Sandbox 模拟", variant: "warning" };
  }
  return { label: "本地速率估算", variant: "info" };
}
