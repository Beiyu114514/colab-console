"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  AlertCircle,
  ArrowRight,
  BookmarkPlus,
  CheckCircle2,
  Clock,
  CloudDownload,
  Cpu,
  ExternalLink,
  FileCode2,
  FolderInput,
  GitBranch,
  Globe,
  KeyRound,
  Layers,
  Play,
  RefreshCw,
  Rocket,
  Search,
  Sparkles,
  Workflow,
} from "lucide-react";
import { toast } from "sonner";
import { api, safeExternalHttpUrl } from "@/lib/api";
import type { RecipeCatalog, RecipeItem, RuntimeItem } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useConsoleEvents } from "@/components/AppShell";
import { useAuth } from "@/components/AuthProvider";
import { EmptyState } from "@/components/EmptyState";
import { PageHeader } from "@/components/PageHeader";
import { StatusBadge } from "@/components/StatusBadge";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";

type ModeTab = "FEATURED" | "ALL" | "SERVICE" | "JOB";

function launchModeLabel(mode: RecipeItem["launch_mode"]): string {
  if (mode === "comfyui") return "ComfyUI WebUI";
  if (mode === "gradio") return "Gradio Studio";
  return "无头 Notebook";
}

const SYNC_INTERVAL_OPTIONS = [
  { value: "30", label: "每 30 分钟" },
  { value: "60", label: "每 1 小时" },
  { value: "360", label: "每 6 小时" },
  { value: "720", label: "每 12 小时" },
  { value: "1440", label: "每 24 小时" },
];

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "尚未同步";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatIntervalLabel(minutes: number): string {
  if (minutes < 60) return `每 ${minutes} 分钟`;
  if (minutes % 60 === 0) return `每 ${minutes / 60} 小时`;
  return `每 ${minutes} 分钟`;
}

export default function RecipesPage() {
  const router = useRouter();
  const { hasRole } = useAuth();
  const { subscribeEvents } = useConsoleEvents();
  const canOperate = hasRole("operator");
  const isAdmin = hasRole("admin");

  const [catalog, setCatalog] = useState<RecipeCatalog | null>(null);
  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [syncingUpstream, setSyncingUpstream] = useState(false);
  const [savingSyncConfig, setSavingSyncConfig] = useState(false);
  const [error, setError] = useState("");

  // Filters
  const [modeTab, setModeTab] = useState<ModeTab>("FEATURED");
  const [categoryFilter, setCategoryFilter] = useState<string>("all");
  const [gpuFilter, setGpuFilter] = useState<string>("ALL");
  const [searchQuery, setSearchQuery] = useState("");

  // Launch modal state
  const [activeRecipe, setActiveRecipe] = useState<RecipeItem | null>(null);
  const [projectName, setProjectName] = useState("");
  const [targetRuntime, setTargetRuntime] = useState("auto");
  const [preferredAccelerator, setPreferredAccelerator] = useState("T4");
  const [exclusiveRuntime, setExclusiveRuntime] = useState(true);
  const [enableTunnel, setEnableTunnel] = useState(true);
  const [reuseExisting, setReuseExisting] = useState(true);
  const [hfToken, setHfToken] = useState("");
  const [civitaiToken, setCivitaiToken] = useState("");
  const [inputMedia, setInputMedia] = useState("");
  const [paramValues, setParamValues] = useState<Record<string, boolean | number | string>>({});
  const [modalError, setModalError] = useState("");
  const [launchingMode, setLaunchingMode] = useState<"" | "save" | "deploy">("");
  const [quickImportingId, setQuickImportingId] = useState("");
  const localSyncActionRef = useRef(false);
  const suppressSseUntilRef = useRef(0);

  const load = useCallback(async (manual = false) => {
    if (manual) setRefreshing(true);
    try {
      const [cat, rts] = await Promise.all([api.listRecipes(), api.listRuntimes()]);
      setCatalog(cat);
      setRuntimes(rts.filter((r) => r.status === "READY"));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载一键配方库失败");
    } finally {
      setLoading(false);
      if (manual) setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    load();
    const unsub = subscribeEvents(["recipes_synced"], () => {
      if (localSyncActionRef.current || Date.now() < suppressSseUntilRef.current) {
        return;
      }
      void load();
    });
    return () => unsub();
  }, [load, subscribeEvents]);

  const handleManualSync = async () => {
    setSyncingUpstream(true);
    localSyncActionRef.current = true;
    setError("");
    try {
      const res = await api.syncRecipes(true);
      const st = res.sync_status;
      if (st.added_count > 0 || st.updated_count > 0 || st.removed_count > 0) {
        toast.success(
          `上游仓库同步完成：共 ${st.total_recipes} 个配方（新增 ${st.added_count} · 更新 ${st.updated_count}${
            st.removed_count > 0 ? ` · 移除 ${st.removed_count}` : ""
          }）`
        );
      } else {
        toast.success(`上游仓库已是最新（共 ${st.total_recipes} 个配方）`);
      }
      await load();
    } catch (e) {
      const msg = e instanceof Error ? e.message : "同步上游仓库失败";
      setError(msg);
      toast.error(msg);
      await load();
    } finally {
      suppressSseUntilRef.current = Date.now() + 800;
      localSyncActionRef.current = false;
      setSyncingUpstream(false);
    }
  };

  const handleUpdateSyncConfig = async (patch: {
    auto_sync_enabled?: boolean;
    sync_interval_minutes?: number;
  }) => {
    setSavingSyncConfig(true);
    localSyncActionRef.current = true;
    setError("");
    try {
      const st = await api.updateRecipeSyncConfig(patch);
      setCatalog((prev) => (prev ? { ...prev, sync_status: st } : prev));
      toast.success(
        st.auto_sync_enabled
          ? `已开启自动同步（${formatIntervalLabel(st.sync_interval_minutes)}）`
          : "已关闭上游仓库自动同步"
      );
    } catch (e) {
      const msg = e instanceof Error ? e.message : "更新自动同步设置失败";
      setError(msg);
      toast.error(msg);
    } finally {
      suppressSseUntilRef.current = Date.now() + 800;
      localSyncActionRef.current = false;
      setSavingSyncConfig(false);
    }
  };

  const openLaunchDialog = (recipe: RecipeItem) => {
    const initialAccel = recipe.recommended_accelerator || "T4";
    setActiveRecipe(recipe);
    setProjectName(recipe.name);
    setTargetRuntime("auto");
    setPreferredAccelerator(initialAccel);
    setExclusiveRuntime(recipe.exclusive_runtime);
    setEnableTunnel(recipe.enable_tunnel);
    setReuseExisting(true);
    setHfToken("");
    setCivitaiToken("");
    setInputMedia("");
    const defaults: Record<string, boolean | number | string> = {};
    for (const p of recipe.params) {
      if (p.key === "using_T4_GPU" && p.type === "boolean") {
        defaults[p.key] = initialAccel === "T4" ? Boolean(p.default) : false;
      } else if (p.type === "number") {
        defaults[p.key] = p.default !== undefined && p.default !== null ? String(p.default) : "";
      } else {
        defaults[p.key] = p.default;
      }
    }
    setParamValues(defaults);
    setModalError("");
  };

  const handleQuickImport = async (recipe: RecipeItem) => {
    if (recipe.imported_project_id) {
      router.push(`/projects/${recipe.imported_project_id}`);
      return;
    }
    setQuickImportingId(recipe.id);
    setError("");
    try {
      const res = await api.launchRecipe(recipe.id, {
        deploy_now: false,
        reuse_existing_project: true,
      });
      toast.success(`已将「${res.project.name}」导入项目库`);
      await load();
    } catch (e) {
      const msg = e instanceof Error ? e.message : "导入配方失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setQuickImportingId("");
    }
  };

  const handleSubmitLaunch = async (deployNow: boolean) => {
    if (!activeRecipe) return;
    setModalError("");
    setLaunchingMode(deployNow ? "deploy" : "save");
    try {
      const cleanParams: Record<string, boolean | number | string> = {};
      for (const p of activeRecipe.params) {
        const val = paramValues[p.key];
        if (val === undefined) continue;
        if (p.type === "number") {
          const rawStr = String(val).trim();
          if (!rawStr) continue;
          const parsed = Number(rawStr);
          if (!Number.isFinite(parsed)) {
            setModalError(`参数「${p.label}」必须是有效数字`);
            setLaunchingMode("");
            return;
          }
          cleanParams[p.key] = parsed;
          continue;
        }
        if (typeof val === "string" && !val.trim()) continue;
        cleanParams[p.key] = val;
      }

      const res = await api.launchRecipe(activeRecipe.id, {
        project_name: projectName.trim() || activeRecipe.name,
        preferred_accelerator: preferredAccelerator,
        exclusive_runtime: exclusiveRuntime,
        enable_tunnel: activeRecipe.kind === "SERVICE" ? enableTunnel : false,
        runtime_id: targetRuntime === "auto" || targetRuntime === "new" ? null : targetRuntime,
        force_new_runtime: targetRuntime === "new",
        deploy_now: deployNow,
        reuse_existing_project: reuseExisting,
        hf_token: hfToken.trim() || null,
        civitai_token: civitaiToken.trim() || null,
        input_media: inputMedia.trim() || null,
        notebook_params: cleanParams,
      });

      if (deployNow && res.deployment) {
        toast.success(`已一键启动「${res.project.name}」，正在跳转实时日志控制室`);
        setActiveRecipe(null);
        router.push(`/projects/${res.project.id}?dep=${res.deployment.id}`);
      } else {
        toast.success(`项目配方「${res.project.name}」已保存至项目库`);
        setActiveRecipe(null);
        await load();
      }
    } catch (e) {
      setModalError(e instanceof Error ? e.message : "启动配方失败");
    } finally {
      setLaunchingMode("");
    }
  };

  const filteredItems = useMemo(() => {
    const items = catalog?.items ?? [];
    const q = searchQuery.trim().toLowerCase();
    return items.filter((item) => {
      if (modeTab === "FEATURED" && !item.featured) return false;
      if (modeTab === "SERVICE" && item.kind !== "SERVICE") return false;
      if (modeTab === "JOB" && item.kind !== "JOB") return false;
      if (categoryFilter !== "all" && item.category !== categoryFilter) return false;
      if (gpuFilter !== "ALL" && item.recommended_accelerator !== gpuFilter) return false;
      if (q) {
        const haystack = [
          item.id,
          item.name,
          item.description,
          item.upstream_info,
          item.notebook_path,
          item.category_label,
          ...item.tags,
        ]
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(q)) return false;
      }
      return true;
    });
  }, [catalog, modeTab, categoryFilter, gpuFilter, searchQuery]);

  const repoSafeUrl = safeExternalHttpUrl(catalog?.source_repo_url);
  const syncStatus = catalog?.sync_status ?? null;
  const busyModal = launchingMode !== "";

  return (
    <div className="space-y-6">
      <PageHeader
        title="一键启动配方库"
        badge={
          <Badge variant="info" className="font-mono text-[11px]">
            Isi-dev/Google-Colab_Notebooks
          </Badge>
        }
        description="收录 Isi-dev 开源 Colab 配方全集，支持手动与自动定时同步上游仓库，自动预装官方 ComfyUI Workflow JSON、加密注入 Token 并回填 Cloudflare 公网地址"
        actions={
          <>
            {canOperate && (
              <Button
                size="sm"
                onClick={handleManualSync}
                disabled={syncingUpstream || syncStatus?.status === "syncing"}
              >
                <CloudDownload
                  className={cn(
                    "size-3.5",
                    (syncingUpstream || syncStatus?.status === "syncing") &&
                      "animate-pulse motion-reduce:animate-none"
                  )}
                />
                {syncingUpstream || syncStatus?.status === "syncing"
                  ? "同步上游中…"
                  : "同步上游仓库"}
              </Button>
            )}
            {repoSafeUrl && (
              <Button variant="outline" size="sm" asChild>
                <a href={repoSafeUrl} target="_blank" rel="noopener noreferrer">
                  <ExternalLink className="size-3.5" />
                  上游仓库
                </a>
              </Button>
            )}
            <Button variant="outline" size="sm" asChild>
              <Link href="/projects">
                <Rocket className="size-3.5" />
                我的项目库
              </Link>
            </Button>
            <Button
              variant="outline"
              size="sm"
              onClick={() => load(true)}
              disabled={refreshing}
            >
              <RefreshCw
                className={cn(
                  "size-3.5",
                  refreshing && "animate-spin motion-reduce:animate-none"
                )}
              />
              刷新
            </Button>
          </>
        }
      />

      {error && (
        <Alert variant="destructive">
          <AlertCircle className="size-4" />
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      {/* Upstream Repository Sync Status & Auto-Sync Control Bar */}
      {syncStatus && (
        <Card>
          <CardContent className="flex flex-col gap-4 p-4 lg:flex-row lg:items-center lg:justify-between">
            <div className="min-w-0 space-y-1.5">
              <div className="flex flex-wrap items-center gap-2">
                <GitBranch className="size-4 shrink-0 text-muted-foreground" />
                <span className="text-xs font-semibold text-foreground">
                  上游仓库目录同步
                </span>
                <Badge
                  variant={
                    syncStatus.status === "ok"
                      ? "success"
                      : syncStatus.status === "error"
                      ? "destructive"
                      : syncStatus.status === "syncing"
                      ? "warning"
                      : "secondary"
                  }
                  className="text-[10px]"
                >
                  {syncStatus.status === "ok"
                    ? "已同步"
                    : syncStatus.status === "error"
                    ? "同步异常"
                    : syncStatus.status === "syncing"
                    ? "同步中"
                    : "内置快照"}
                </Badge>
                {syncStatus.last_tree_sha && (
                  <Badge variant="outline" className="font-mono text-[10px]">
                    tree {syncStatus.last_tree_sha.slice(0, 7)}
                  </Badge>
                )}
                {syncStatus.added_count > 0 && (
                  <Badge variant="success" className="font-mono text-[10px]">
                    +{syncStatus.added_count} 新增
                  </Badge>
                )}
                {syncStatus.updated_count > 0 && (
                  <Badge variant="info" className="font-mono text-[10px]">
                    ~{syncStatus.updated_count} 更新
                  </Badge>
                )}
                {syncStatus.removed_count > 0 && (
                  <Badge variant="secondary" className="font-mono text-[10px]">
                    -{syncStatus.removed_count} 移除
                  </Badge>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
                <span className="inline-flex items-center gap-1">
                  <Clock className="size-3" />
                  上次同步：{formatDateTime(syncStatus.last_synced_at)}
                  {syncStatus.last_sync_trigger
                    ? `（${syncStatus.last_sync_trigger === "auto" ? "自动" : "手动"}）`
                    : ""}
                </span>
                {syncStatus.auto_sync_enabled && syncStatus.next_sync_at && (
                  <span>下次自动同步：{formatDateTime(syncStatus.next_sync_at)}</span>
                )}
                <span>
                  来源：{syncStatus.using_synced_snapshot ? "上游实时快照" : "内置精选快照"} · 分支{" "}
                  <code className="font-mono text-foreground">{syncStatus.branch}</code>
                </span>
              </div>

              {syncStatus.status === "error" && syncStatus.last_error && (
                <p className="text-[11px] text-red-400">
                  最近同步失败（已保留现有可用目录）：{syncStatus.last_error}
                </p>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-3">
              <div className="flex items-center gap-2 rounded-md border bg-background/60 px-3 py-1.5">
                <Switch
                  id="recipe-auto-sync-toggle"
                  checked={syncStatus.auto_sync_enabled}
                  disabled={!isAdmin || savingSyncConfig}
                  onCheckedChange={(checked) =>
                    handleUpdateSyncConfig({ auto_sync_enabled: checked })
                  }
                />
                <Label
                  htmlFor="recipe-auto-sync-toggle"
                  className={cn(
                    "text-xs",
                    isAdmin ? "cursor-pointer text-foreground" : "text-muted-foreground"
                  )}
                >
                  自动定时同步
                </Label>
              </div>

              <Select
                value={String(syncStatus.sync_interval_minutes)}
                disabled={!isAdmin || savingSyncConfig}
                onValueChange={(val) =>
                  handleUpdateSyncConfig({ sync_interval_minutes: Number(val) })
                }
              >
                <SelectTrigger
                  aria-label="选择自动同步周期"
                  className="h-8 w-[124px] text-xs"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {!SYNC_INTERVAL_OPTIONS.some(
                    (o) => Number(o.value) === syncStatus.sync_interval_minutes
                  ) && (
                    <SelectItem value={String(syncStatus.sync_interval_minutes)}>
                      {formatIntervalLabel(syncStatus.sync_interval_minutes)}
                    </SelectItem>
                  )}
                  {SYNC_INTERVAL_OPTIONS.map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>

              {!isAdmin && (
                <span className="text-[11px] text-muted-foreground">定时策略需 Admin 修改</span>
              )}
            </div>
          </CardContent>
        </Card>
      )}

      {/* Compact Summary Strip */}
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <Card>
          <CardContent className="flex items-center justify-between p-4">
            <div>
              <div className="text-xs text-muted-foreground">收录配方总数</div>
              <div className="mt-1 text-xl font-semibold tabular-nums">
                {catalog ? catalog.total : "—"}
              </div>
            </div>
            <Layers className="size-4 text-muted-foreground" />
          </CardContent>
        </Card>
        <Card>
          <CardContent className="flex items-center justify-between p-4">
            <div>
              <div className="text-xs text-muted-foreground">WebUI 在线服务</div>
              <div className="mt-1 text-xl font-semibold tabular-nums text-sky-400">
                {catalog ? catalog.service_count : "—"}
              </div>
            </div>
            <Globe className="size-4 text-sky-400" />
          </CardContent>
        </Card>
        <Card>
          <CardContent className="flex items-center justify-between p-4">
            <div>
              <div className="text-xs text-muted-foreground">无头推理脚本</div>
              <div className="mt-1 text-xl font-semibold tabular-nums">
                {catalog ? catalog.job_count : "—"}
              </div>
            </div>
            <FileCode2 className="size-4 text-muted-foreground" />
          </CardContent>
        </Card>
        <Card>
          <CardContent className="flex items-center justify-between p-4">
            <div>
              <div className="text-xs text-muted-foreground">精选 / 最新推荐</div>
              <div className="mt-1 text-xl font-semibold tabular-nums text-emerald-400">
                {catalog ? catalog.featured_count : "—"}
              </div>
            </div>
            <Sparkles className="size-4 text-emerald-400" />
          </CardContent>
        </Card>
      </div>

      {/* Filter Bar */}
      <div className="space-y-3">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex flex-1 flex-col gap-2.5 sm:flex-row sm:items-center">
            <div className="relative w-full sm:max-w-sm">
              <Search className="pointer-events-none absolute left-3 top-2.5 size-4 text-muted-foreground" />
              <Input
                value={searchQuery}
                onChange={(e) => {
                  const next = e.target.value;
                  setSearchQuery(next);
                  if (next.trim() && modeTab === "FEATURED") {
                    setModeTab("ALL");
                  }
                }}
                placeholder="搜索模型或配方（如 LTX-2.3、MiniMax、Qwen、Wan、TTS）…"
                aria-label="搜索一键启动配方"
                className="pl-9 text-xs"
              />
            </div>

            <Select value={gpuFilter} onValueChange={setGpuFilter}>
              <SelectTrigger aria-label="按推荐 GPU 筛选" className="h-9 w-full text-xs sm:w-[152px]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="ALL">全部推荐 GPU</SelectItem>
                <SelectItem value="T4">T4 友好 (16GB)</SelectItem>
                <SelectItem value="L4">推荐 L4 (24GB)</SelectItem>
              </SelectContent>
            </Select>
          </div>

          <Tabs value={modeTab} onValueChange={(v) => setModeTab(v as ModeTab)}>
            <TabsList>
              <TabsTrigger value="FEATURED" className="tabular-nums">
                精选 ({catalog?.featured_count ?? 0})
              </TabsTrigger>
              <TabsTrigger value="ALL" className="tabular-nums">
                全部 ({catalog?.total ?? 0})
              </TabsTrigger>
              <TabsTrigger value="SERVICE" className="tabular-nums">
                WebUI ({catalog?.service_count ?? 0})
              </TabsTrigger>
              <TabsTrigger value="JOB" className="tabular-nums">
                无头脚本 ({catalog?.job_count ?? 0})
              </TabsTrigger>
            </TabsList>
          </Tabs>
        </div>

        {/* Category Pills */}
        {catalog && (
          <div className="flex flex-wrap items-center gap-1.5">
            <Button
              variant={categoryFilter === "all" ? "default" : "outline"}
              size="sm"
              className="h-7 px-2.5 text-xs"
              onClick={() => setCategoryFilter("all")}
            >
              全部分类
            </Button>
            {catalog.categories.map((cat) => (
              <Button
                key={cat.key}
                variant={categoryFilter === cat.key ? "default" : "outline"}
                size="sm"
                className="h-7 px-2.5 text-xs tabular-nums"
                onClick={() => {
                  setCategoryFilter(cat.key);
                  if (modeTab === "FEATURED") setModeTab("ALL");
                }}
              >
                {cat.label} ({cat.count})
              </Button>
            ))}
          </div>
        )}
      </div>

      {/* Recipes Grid */}
      {loading ? (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {Array.from({ length: 6 }).map((_, i) => (
            <Card key={i}>
              <CardHeader>
                <Skeleton className="h-5 w-48" />
                <Skeleton className="h-4 w-full" />
              </CardHeader>
              <CardContent>
                <Skeleton className="h-20 w-full" />
              </CardContent>
              <CardFooter>
                <Skeleton className="h-8 w-full" />
              </CardFooter>
            </Card>
          ))}
        </div>
      ) : filteredItems.length === 0 ? (
        <EmptyState
          icon={<Sparkles className="size-5" />}
          title="没有匹配的配方"
          description="尝试清空搜索词，或切换到「全部」视图与「全部分类」浏览完整配方库。"
          action={
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                setSearchQuery("");
                setCategoryFilter("all");
                setGpuFilter("ALL");
                setModeTab("ALL");
              }}
            >
              重置筛选条件
            </Button>
          }
        />
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {filteredItems.map((recipe) => {
            const safeSourceUrl = safeExternalHttpUrl(recipe.source_url);
            return (
              <Card key={recipe.id} className="flex flex-col justify-between">
                <div>
                  <CardHeader className="pb-3">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <CardTitle className="text-sm leading-snug">{recipe.name}</CardTitle>
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                          <StatusBadge value={recipe.kind} showDot={false} className="text-[10px]" />
                          <Badge
                            variant={recipe.launch_mode === "notebook" ? "secondary" : "info"}
                            className="text-[10px]"
                          >
                            {launchModeLabel(recipe.launch_mode)}
                          </Badge>
                          <Badge
                            variant={recipe.recommended_accelerator === "L4" ? "warning" : "outline"}
                            className="font-mono text-[10px]"
                          >
                            <Cpu className="size-3" />
                            {recipe.recommended_accelerator}
                          </Badge>
                          {recipe.is_latest && (
                            <Badge variant="success" className="text-[10px]">
                              Latest
                            </Badge>
                          )}
                          {recipe.imported_project_id && (
                            <Badge variant="secondary" className="text-[10px]">
                              <CheckCircle2 className="size-3 text-emerald-400" />
                              已导入
                            </Badge>
                          )}
                        </div>
                      </div>
                    </div>
                    <CardDescription className="line-clamp-2 pt-1 text-xs leading-relaxed">
                      {recipe.description}
                    </CardDescription>
                  </CardHeader>

                  <CardContent className="space-y-2.5 pb-3">
                    <div className="space-y-1.5 rounded-md border bg-background/60 p-2.5 text-[11px]">
                      <div className="flex items-center justify-between gap-2">
                        <span className="shrink-0 text-muted-foreground">Notebook</span>
                        <span
                          className="truncate font-mono text-foreground"
                          title={recipe.notebook_path}
                        >
                          {recipe.notebook_path}
                        </span>
                      </div>

                      {recipe.kind === "SERVICE" && recipe.health_port && (
                        <div className="flex items-center justify-between gap-2">
                          <span className="shrink-0 text-muted-foreground">访问入口</span>
                          <span className="font-mono text-sky-400">
                            :{recipe.health_port} · Cloudflare Tunnel
                          </span>
                        </div>
                      )}

                      {recipe.workflow_files.length > 0 && (
                        <div className="flex items-center justify-between gap-2">
                          <span className="shrink-0 text-muted-foreground">官方工作流</span>
                          <span className="inline-flex items-center gap-1 font-mono text-emerald-400">
                            <Workflow className="size-3" />
                            自动预装 {recipe.workflow_files.length} 个 JSON
                          </span>
                        </div>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-1.5">
                      <Badge variant="outline" className="text-[10px] font-normal text-muted-foreground">
                        {recipe.category_label}
                      </Badge>
                      {recipe.supports_hf_token && (
                        <Badge variant="outline" className="text-[10px] font-normal text-muted-foreground">
                          <KeyRound className="size-2.5" />
                          支持 HF_TOKEN
                        </Badge>
                      )}
                      {recipe.supports_civitai_token && (
                        <Badge variant="outline" className="text-[10px] font-normal text-muted-foreground">
                          <KeyRound className="size-2.5" />
                          支持 CivitAI Token
                        </Badge>
                      )}
                      {recipe.requires_input_media && recipe.kind === "JOB" && (
                        <Badge variant="outline" className="text-[10px] font-normal text-muted-foreground">
                          <FolderInput className="size-2.5" />
                          支持输入素材
                        </Badge>
                      )}
                    </div>
                  </CardContent>
                </div>

                <div>
                  <Separator />
                  <CardFooter className="flex items-center justify-between gap-2 pt-3">
                    <div className="flex items-center gap-1.5">
                      {safeSourceUrl && (
                        <Button variant="ghost" size="sm" className="h-8 px-2 text-xs" asChild>
                          <a href={safeSourceUrl} target="_blank" rel="noopener noreferrer">
                            <ExternalLink className="size-3.5" />
                            源码
                          </a>
                        </Button>
                      )}
                      {recipe.imported_project_id && (
                        <Button variant="ghost" size="sm" className="h-8 px-2 text-xs" asChild>
                          <Link href={`/projects/${recipe.imported_project_id}`}>
                            控制室
                            <ArrowRight className="size-3" />
                          </Link>
                        </Button>
                      )}
                    </div>

                    {canOperate ? (
                      <div className="flex items-center gap-1.5">
                        {!recipe.imported_project_id && (
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-8 text-xs"
                            disabled={quickImportingId === recipe.id}
                            onClick={() => handleQuickImport(recipe)}
                          >
                            <BookmarkPlus className="size-3.5" />
                            {quickImportingId === recipe.id ? "导入中…" : "导入"}
                          </Button>
                        )}
                        <Button
                          size="sm"
                          className="h-8 text-xs"
                          onClick={() => openLaunchDialog(recipe)}
                        >
                          <Play className="size-3.5" />
                          一键启动
                        </Button>
                      </div>
                    ) : (
                      <span className="text-[11px] text-muted-foreground">需 Operator 权限</span>
                    )}
                  </CardFooter>
                </div>
              </Card>
            );
          })}
        </div>
      )}

      {/* One-Click Launch Dialog */}
      <Dialog
        open={!!activeRecipe}
        onOpenChange={(open) => {
          if (busyModal && !open) return;
          if (!open) {
            setActiveRecipe(null);
            setModalError("");
          }
        }}
      >
        <DialogContent className="max-h-[90vh] max-w-2xl overflow-y-auto" preventClose={busyModal}>
          {activeRecipe && (
            <>
              <DialogHeader>
                <DialogTitle className="flex flex-wrap items-center gap-2">
                  <span>{activeRecipe.name}</span>
                  <StatusBadge value={activeRecipe.kind} showDot={false} />
                  <Badge variant="outline" className="font-mono text-[11px]">
                    推荐 {activeRecipe.recommended_accelerator}
                  </Badge>
                </DialogTitle>
                <DialogDescription>{activeRecipe.description}</DialogDescription>
              </DialogHeader>

              {modalError && (
                <Alert variant="destructive">
                  <AlertCircle className="size-4" />
                  <AlertDescription>{modalError}</AlertDescription>
                </Alert>
              )}

              <div className="space-y-4">
                <div className="rounded-md border bg-background/60 p-3 text-xs leading-relaxed text-muted-foreground">
                  <div className="font-mono text-[11px] text-foreground">
                    Isi-dev/Google-Colab_Notebooks · {activeRecipe.notebook_path}
                  </div>
                  <p className="mt-1.5">{activeRecipe.notes}</p>
                  {activeRecipe.workflow_files.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {activeRecipe.workflow_files.map((wf) => (
                        <Badge
                          key={wf}
                          variant="secondary"
                          className="font-mono text-[10px]"
                        >
                          {wf.split("/").pop()}
                        </Badge>
                      ))}
                    </div>
                  )}
                </div>

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <Label htmlFor="recipe-proj-name">项目名称</Label>
                    <Input
                      id="recipe-proj-name"
                      value={projectName}
                      onChange={(e) => setProjectName(e.target.value)}
                      placeholder={activeRecipe.name}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="recipe-target-rt">算力调度目标</Label>
                    <Select value={targetRuntime} onValueChange={setTargetRuntime}>
                      <SelectTrigger id="recipe-target-rt" className="text-xs">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="auto">智能调度（复用同规格空闲节点）</SelectItem>
                        <SelectItem value="new">强制申请全新 Colab 运行时</SelectItem>
                        {runtimes.map((r) => (
                          <SelectItem key={r.id} value={r.id}>
                            指定：{r.display_name} ({r.accelerator || "CPU"})
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <Label htmlFor="recipe-accel">偏好 GPU 规格</Label>
                    <Select
                      value={preferredAccelerator}
                      onValueChange={(nextAccel) => {
                        setPreferredAccelerator(nextAccel);
                        if (activeRecipe.params.some((p) => p.key === "using_T4_GPU")) {
                          setParamValues((prev) => ({
                            ...prev,
                            using_T4_GPU: nextAccel === "T4",
                          }));
                        }
                      }}
                    >
                      <SelectTrigger id="recipe-accel" className="text-xs">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="T4">NVIDIA T4 (16GB VRAM)</SelectItem>
                        <SelectItem value="L4">NVIDIA L4 (24GB VRAM · 推荐视频模型)</SelectItem>
                        <SelectItem value="A100">NVIDIA A100 (40GB VRAM · High-RAM)</SelectItem>
                        <SelectItem value="H100">NVIDIA H100 (80GB VRAM · High-RAM)</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>

                  <div className="flex items-center justify-between rounded-md border bg-background/60 px-3.5 py-2.5">
                    <div className="space-y-0.5 pr-2">
                      <Label htmlFor="recipe-exclusive">独占运行时</Label>
                      <p className="text-[11px] text-muted-foreground">
                        避免多模型混部导致显存 OOM
                      </p>
                    </div>
                    <Switch
                      id="recipe-exclusive"
                      checked={exclusiveRuntime}
                      onCheckedChange={setExclusiveRuntime}
                    />
                  </div>
                </div>

                {activeRecipe.kind === "SERVICE" && (
                  <div className="flex items-center justify-between rounded-md border bg-background/60 px-3.5 py-2.5">
                    <div className="space-y-0.5 pr-2">
                      <Label htmlFor="recipe-tunnel">
                        自动开启 Cloudflare Tunnel（:{activeRecipe.health_port}）
                      </Label>
                      <p className="text-[11px] text-muted-foreground">
                        端口就绪后自动拉起公网 HTTPS 隧道并在控制室展示直达链接
                      </p>
                    </div>
                    <Switch
                      id="recipe-tunnel"
                      checked={enableTunnel}
                      onCheckedChange={setEnableTunnel}
                    />
                  </div>
                )}

                {activeRecipe.imported_project_id && (
                  <div className="flex items-center justify-between rounded-md border bg-background/60 px-3.5 py-2.5">
                    <div className="space-y-0.5 pr-2">
                      <Label htmlFor="recipe-reuse">复用已有项目配方</Label>
                      <p className="text-[11px] text-muted-foreground">
                        更新已有项目「{activeRecipe.imported_project_name}」并保留已保存的加密 Token；关闭则创建独立副本
                      </p>
                    </div>
                    <Switch
                      id="recipe-reuse"
                      checked={reuseExisting}
                      onCheckedChange={setReuseExisting}
                    />
                  </div>
                )}

                {(activeRecipe.supports_hf_token || activeRecipe.supports_civitai_token) && (
                  <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    {activeRecipe.supports_hf_token && (
                      <div className="space-y-1.5">
                        <Label htmlFor="recipe-hf-token">
                          HuggingFace Token（可选，Fernet 加密）
                        </Label>
                        <Input
                          id="recipe-hf-token"
                          type="password"
                          value={hfToken}
                          onChange={(e) => setHfToken(e.target.value)}
                          placeholder="hf_xxxx（留空则不覆盖）"
                          className="font-mono text-xs"
                        />
                      </div>
                    )}
                    {activeRecipe.supports_civitai_token && (
                      <div className="space-y-1.5">
                        <Label htmlFor="recipe-civ-token">
                          CivitAI API Token（可选，Fernet 加密）
                        </Label>
                        <Input
                          id="recipe-civ-token"
                          type="password"
                          value={civitaiToken}
                          onChange={(e) => setCivitaiToken(e.target.value)}
                          placeholder="可选（下载受限 LoRA 时使用）"
                          className="font-mono text-xs"
                        />
                      </div>
                    )}
                  </div>
                )}

                {activeRecipe.requires_input_media && activeRecipe.kind === "JOB" && (
                  <div className="space-y-1.5">
                    <Label htmlFor="recipe-input-media">
                      预上传输入素材路径（可选，逗号分隔）
                    </Label>
                    <Input
                      id="recipe-input-media"
                      value={inputMedia}
                      onChange={(e) => setInputMedia(e.target.value)}
                      placeholder="/content/ComfyUI/input/ref.png"
                      className="font-mono text-xs"
                    />
                    <p className="text-[11px] text-muted-foreground">
                      可先在「远程文件」上传素材到节点 `/content/ComfyUI/input`，无头运行时会自动读取
                    </p>
                  </div>
                )}

                {activeRecipe.params.length > 0 && (
                  <>
                    <Separator />
                    <div className="space-y-3">
                      <div className="text-xs font-medium text-foreground">
                        Notebook 表单参数配置
                      </div>
                      {activeRecipe.params.map((param) => {
                        const val = paramValues[param.key];
                        if (param.type === "boolean") {
                          return (
                            <div
                              key={param.key}
                              className="flex items-center justify-between rounded-md border bg-background/60 px-3.5 py-2.5"
                            >
                              <div className="space-y-0.5 pr-2">
                                <Label htmlFor={`param-${param.key}`}>{param.label}</Label>
                                {param.description && (
                                  <p className="text-[11px] text-muted-foreground">
                                    {param.description}
                                  </p>
                                )}
                              </div>
                              <Switch
                                id={`param-${param.key}`}
                                checked={Boolean(val)}
                                onCheckedChange={(checked) =>
                                  setParamValues((prev) => ({ ...prev, [param.key]: checked }))
                                }
                              />
                            </div>
                          );
                        }
                        if (param.type === "textarea") {
                          return (
                            <div key={param.key} className="space-y-1.5">
                              <Label htmlFor={`param-${param.key}`}>{param.label}</Label>
                              <Textarea
                                id={`param-${param.key}`}
                                rows={3}
                                value={String(val ?? "")}
                                onChange={(e) =>
                                  setParamValues((prev) => ({
                                    ...prev,
                                    [param.key]: e.target.value,
                                  }))
                                }
                                placeholder={param.description || "留空使用 Notebook 默认值"}
                                className="text-xs"
                              />
                            </div>
                          );
                        }
                        return (
                          <div key={param.key} className="space-y-1.5">
                            <Label htmlFor={`param-${param.key}`}>{param.label}</Label>
                            <Input
                              id={`param-${param.key}`}
                              type={param.type === "number" ? "number" : "text"}
                              value={String(val ?? "")}
                              onChange={(e) =>
                                setParamValues((prev) => ({
                                  ...prev,
                                  [param.key]: e.target.value,
                                }))
                              }
                              placeholder={param.description}
                              className="font-mono text-xs"
                            />
                          </div>
                        );
                      })}
                    </div>
                  </>
                )}
              </div>

              <DialogFooter className="gap-2 pt-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={busyModal}
                  onClick={() => setActiveRecipe(null)}
                >
                  取消
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  disabled={busyModal}
                  onClick={() => handleSubmitLaunch(false)}
                >
                  <BookmarkPlus className="size-3.5" />
                  {launchingMode === "save" ? "保存中…" : "仅保存为项目"}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={busyModal}
                  onClick={() => handleSubmitLaunch(true)}
                >
                  <Play className="size-3.5" />
                  {launchingMode === "deploy" ? "调度启动中…" : "一键启动并部署"}
                </Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}
