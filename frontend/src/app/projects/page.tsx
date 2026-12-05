"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  AlertCircle,
  ArrowRight,
  Copy,
  ExternalLink,
  Play,
  Plus,
  RefreshCw,
  Rocket,
  Search,
  Sparkles,
  Trash2,
} from "lucide-react";
import { toast } from "sonner";
import { api, safeExternalHttpUrl } from "@/lib/api";
import type { ProjectItem, RuntimeItem } from "@/lib/types";
import { cn, copyToClipboard } from "@/lib/utils";
import { useAuth } from "@/components/AuthProvider";
import { ConfirmDialog } from "@/components/ConfirmDialog";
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

export default function ProjectsPage() {
  const router = useRouter();
  const { hasRole } = useAuth();
  const canOperate = hasRole("operator");

  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [deployTargetByProj, setDeployTargetByProj] = useState<Record<string, string>>({});
  const [deployingId, setDeployingId] = useState("");
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [showCreate, setShowCreate] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<ProjectItem | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");
  const [modalError, setModalError] = useState("");

  // Filters
  const [searchQuery, setSearchQuery] = useState("");
  const [kindFilter, setKindFilter] = useState<"ALL" | "JOB" | "SERVICE">("ALL");

  // Create form fields
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [kind, setKind] = useState<"JOB" | "SERVICE">("JOB");
  const [sourceType, setSourceType] = useState<"INLINE" | "GIT" | "UPLOAD">("INLINE");
  const [repoUrl, setRepoUrl] = useState("");
  const [branch, setBranch] = useState("main");
  const [inlineScript, setInlineScript] = useState(
    "import time\nfor i in range(1, 6):\n    print(f'[STEP {i}/5] Running workload...', flush=True)\n    time.sleep(1)\nprint('Done!', flush=True)\n"
  );
  const [installCmd, setInstallCmd] = useState("");
  const [startCmd, setStartCmd] = useState("python3 -u main.py");
  const [preferredAccelerator, setPreferredAccelerator] = useState("T4");
  const [exclusiveRuntime, setExclusiveRuntime] = useState(false);
  const [healthPort, setHealthPort] = useState("8080");
  const [enableTunnel, setEnableTunnel] = useState(true);
  const [checkpointDir, setCheckpointDir] = useState("");
  const [checkpointUri, setCheckpointUri] = useState("");
  const [envText, setEnvText] = useState("");

  const load = useCallback(async (manual = false) => {
    if (manual) setRefreshing(true);
    try {
      const [ps, rts] = await Promise.all([api.listProjects(), api.listRuntimes()]);
      setProjects(ps);
      setRuntimes(rts.filter((r) => r.status === "READY"));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载项目失败");
    } finally {
      setLoading(false);
      if (manual) setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const handleDeploy = async (proj: ProjectItem) => {
    setDeployingId(proj.id);
    setError("");
    try {
      const sel = deployTargetByProj[proj.id] || "auto";
      const dep = await api.deployProject(proj.id, {
        runtime_id: sel === "auto" || sel === "new" ? null : sel,
        force_new_runtime: sel === "new",
        trigger_reason: "manual",
      });
      toast.success(`已为「${proj.name}」发起部署`);
      router.push(`/projects/${proj.id}?dep=${dep.id}`);
    } catch (e) {
      const msg = e instanceof Error ? e.message : "触发部署失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setDeployingId("");
    }
  };

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    setModalError("");
    setSubmitting(true);
    const envVars: Record<string, string> = {};
    for (const line of envText.split("\n")) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith("#")) continue;
      const eq = trimmed.indexOf("=");
      if (eq > 0) {
        envVars[trimmed.slice(0, eq).trim()] = trimmed.slice(eq + 1).trim();
      }
    }

    try {
      await api.createProject({
        name,
        description,
        kind,
        source_type: sourceType,
        repo_url: sourceType === "GIT" ? repoUrl : "",
        branch,
        inline_script: sourceType === "INLINE" ? inlineScript : "",
        install_cmd: installCmd,
        start_cmd: startCmd,
        preferred_variant: preferredAccelerator === "CPU" ? "VARIANT_CPU" : "VARIANT_GPU",
        preferred_accelerator: preferredAccelerator === "CPU" ? "" : preferredAccelerator,
        preferred_shape: ["A100", "H100"].includes(preferredAccelerator)
          ? "SHAPE_HIGHMEM"
          : "SHAPE_STANDARD",
        exclusive_runtime: exclusiveRuntime,
        health_port: kind === "SERVICE" && healthPort ? Number(healthPort) : null,
        health_path: "/health",
        enable_tunnel: kind === "SERVICE" && enableTunnel,
        checkpoint_dir: kind === "JOB" ? checkpointDir : "",
        checkpoint_target_uri: kind === "JOB" ? checkpointUri : "",
        env_vars: envVars,
      });
      toast.success(`项目配方「${name}」已保存`);
      setName("");
      setDescription("");
      setRepoUrl("");
      setCheckpointDir("");
      setCheckpointUri("");
      setEnvText("");
      setModalError("");
      setShowCreate(false);
      await load();
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "创建项目失败");
    } finally {
      setSubmitting(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await api.deleteProject(deleteTarget.id);
      toast.success(`已删除项目「${deleteTarget.name}」`);
      setDeleteTarget(null);
      await load();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "删除项目失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setDeleting(false);
    }
  };

  const filteredProjects = projects.filter((p) => {
    if (kindFilter !== "ALL" && p.kind !== kindFilter) return false;
    if (searchQuery.trim()) {
      const q = searchQuery.trim().toLowerCase();
      return (
        p.name.toLowerCase().includes(q) ||
        p.description.toLowerCase().includes(q) ||
        p.start_cmd.toLowerCase().includes(q)
      );
    }
    return true;
  });

  return (
    <div className="space-y-6">
      <PageHeader
        title="项目库与部署流水线"
        description="支持训练/批处理（JOB）与推理 Web API（SERVICE）双模式托管，自动复用空闲算力或按需扩容"
        actions={
          <>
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
            <Button variant="outline" size="sm" asChild>
              <Link href="/recipes">
                <Sparkles className="size-3.5" />
                一键配方库
              </Link>
            </Button>
            {canOperate && (
              <Button
                size="sm"
                onClick={() => {
                  setModalError("");
                  setShowCreate(true);
                }}
              >
                <Plus className="size-3.5" />
                新建项目配方
              </Button>
            )}
          </>
        }
      />

      {error && (
        <Alert variant="destructive">
          <AlertCircle className="size-4" />
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      {/* Filter Toolbar */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="relative w-full sm:max-w-xs">
          <Search className="pointer-events-none absolute left-3 top-2.5 size-4 text-muted-foreground" />
          <Input
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="搜索项目名称、简介或启动命令…"
            aria-label="搜索项目"
            className="pl-9 text-xs"
          />
        </div>
        <Tabs
          value={kindFilter}
          onValueChange={(v) => setKindFilter(v as "ALL" | "JOB" | "SERVICE")}
        >
          <TabsList>
            <TabsTrigger value="ALL" className="tabular-nums">
              全部 ({projects.length})
            </TabsTrigger>
            <TabsTrigger value="JOB" className="tabular-nums">
              JOB ({projects.filter((p) => p.kind === "JOB").length})
            </TabsTrigger>
            <TabsTrigger value="SERVICE" className="tabular-nums">
              SERVICE ({projects.filter((p) => p.kind === "SERVICE").length})
            </TabsTrigger>
          </TabsList>
        </Tabs>
      </div>

      {/* Project Grid */}
      {loading ? (
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
          {Array.from({ length: 2 }).map((_, i) => (
            <Card key={i}>
              <CardHeader>
                <Skeleton className="h-5 w-48" />
                <Skeleton className="h-3.5 w-72" />
              </CardHeader>
              <CardContent>
                <Skeleton className="h-24 w-full" />
              </CardContent>
              <CardFooter>
                <Skeleton className="h-8 w-full" />
              </CardFooter>
            </Card>
          ))}
        </div>
      ) : filteredProjects.length === 0 ? (
        <EmptyState
          icon={<Rocket className="size-5" />}
          title={projects.length === 0 ? "尚未创建任何项目配方" : "未找到匹配的项目"}
          description={
            projects.length === 0
              ? "新建训练任务或推理服务配方，即可一键调度至 Colab GPU 运行。"
              : "尝试清空搜索关键词或切换工作负载类型筛选条件。"
          }
          action={
            projects.length === 0 && canOperate ? (
              <div className="flex flex-wrap items-center justify-center gap-2">
                <Button variant="outline" size="sm" asChild>
                  <Link href="/recipes">
                    <Sparkles className="size-3.5" />
                    浏览一键配方库
                  </Link>
                </Button>
                <Button
                  size="sm"
                  onClick={() => {
                    setModalError("");
                    setShowCreate(true);
                  }}
                >
                  <Plus className="size-3.5" />
                  新建项目配方
                </Button>
              </div>
            ) : projects.length > 0 ? (
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  setSearchQuery("");
                  setKindFilter("ALL");
                }}
              >
                重置筛选
              </Button>
            ) : undefined
          }
        />
      ) : (
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
          {filteredProjects.map((p) => {
            const latest = p.latest_deployment;
            const safePublicUrl = safeExternalHttpUrl(latest?.public_url);
            return (
              <Card key={p.id} className="flex flex-col justify-between">
                <div>
                  <CardHeader className="pb-4">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <Rocket className="size-4 shrink-0 text-muted-foreground" />
                          <Link
                            href={`/projects/${p.id}`}
                            className="truncate text-sm font-semibold text-foreground hover:underline"
                          >
                            {p.name}
                          </Link>
                          <StatusBadge value={p.kind} showDot={false} />
                        </div>
                        <CardDescription className="line-clamp-2">
                          {p.description || "暂无项目简介"}
                        </CardDescription>
                      </div>
                      {latest && <StatusBadge value={latest.status} className="shrink-0" />}
                    </div>
                  </CardHeader>

                  <CardContent className="space-y-3">
                    <div className="grid grid-cols-2 gap-x-4 gap-y-2 rounded-md border bg-background/60 p-3 text-xs">
                      <div className="truncate">
                        <span className="text-muted-foreground">代码来源：</span>
                        <span className="font-mono text-foreground">{p.source_type}</span>
                      </div>
                      <div className="truncate">
                        <span className="text-muted-foreground">偏好算力：</span>
                        <span className="font-mono text-foreground">
                          {p.preferred_accelerator || "CPU"}{" "}
                          {p.exclusive_runtime ? "(独占)" : "(可复用)"}
                        </span>
                      </div>
                      <div className="col-span-2 truncate">
                        <span className="text-muted-foreground">启动命令：</span>
                        <span className="font-mono text-foreground">{p.start_cmd}</span>
                      </div>
                      {p.kind === "SERVICE" && p.health_port && (
                        <div className="col-span-2 flex flex-wrap items-center gap-2">
                          <span className="text-muted-foreground">探活端口：</span>
                          <span className="font-mono tabular-nums text-sky-400">
                            :{p.health_port}
                            {p.health_path}
                          </span>
                          {p.enable_tunnel && (
                            <Badge variant="info" className="text-[10px]">
                              Tunnel 已开启
                            </Badge>
                          )}
                        </div>
                      )}
                      {p.env_keys.length > 0 && (
                        <div className="col-span-2 truncate">
                          <span className="text-muted-foreground">加密 Secrets：</span>
                          <span className="font-mono text-foreground">
                            {p.env_keys.join(", ")}
                          </span>
                        </div>
                      )}
                    </div>

                    {safePublicUrl && (
                      <div className="flex items-center justify-between gap-2 rounded-md border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs">
                        <span className="shrink-0 text-sky-200">访问地址</span>
                        <div className="flex min-w-0 items-center gap-1.5">
                          <a
                            href={safePublicUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex min-w-0 items-center gap-1 font-mono text-sky-300 hover:underline"
                          >
                            <span className="truncate">{safePublicUrl}</span>
                            <ExternalLink className="size-3 shrink-0" />
                          </a>
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            className="size-6 shrink-0 text-sky-300 hover:text-sky-100"
                            aria-label="复制服务访问地址"
                            onClick={async () => {
                              const ok = await copyToClipboard(safePublicUrl);
                              if (ok) {
                                toast.success("已复制服务访问地址");
                              } else {
                                toast.error("复制失败，请手动复制链接");
                              }
                            }}
                          >
                            <Copy className="size-3" />
                          </Button>
                        </div>
                      </div>
                    )}
                  </CardContent>
                </div>

                <div>
                  <Separator />
                  <CardFooter className="flex flex-wrap items-center justify-between gap-2 pt-3.5">
                    {canOperate ? (
                      <div className="flex flex-wrap items-center gap-2">
                        <Select
                          value={deployTargetByProj[p.id] || "auto"}
                          onValueChange={(val) =>
                            setDeployTargetByProj((prev) => ({ ...prev, [p.id]: val }))
                          }
                        >
                          <SelectTrigger
                            aria-label={`选择 ${p.name} 的调度目标`}
                            className="h-8 w-[196px] text-xs"
                          >
                            <SelectValue />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="auto">智能调度（复用同规格）</SelectItem>
                            <SelectItem value="new">强制申请新运行时</SelectItem>
                            {runtimes.map((r) => (
                              <SelectItem key={r.id} value={r.id}>
                                指定：{r.display_name} ({r.accelerator || "CPU"})
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                        <Button
                          size="sm"
                          onClick={() => handleDeploy(p)}
                          disabled={deployingId === p.id}
                        >
                          <Play className="size-3.5" />
                          {deployingId === p.id ? "调度中…" : "部署"}
                        </Button>
                      </div>
                    ) : (
                      <span className="text-xs text-muted-foreground">
                        只读视图（需 Operator 权限部署）
                      </span>
                    )}

                    <div className="flex items-center gap-1.5">
                      <Button variant="outline" size="sm" asChild>
                        <Link href={`/projects/${p.id}`}>
                          控制室
                          <ArrowRight className="size-3.5" />
                        </Link>
                      </Button>
                      {canOperate && (
                        <Button
                          variant="outline"
                          size="icon-sm"
                          className="text-red-400 hover:border-destructive/40 hover:bg-destructive/10 hover:text-red-300"
                          aria-label={`删除项目 ${p.name}`}
                          onClick={() => setDeleteTarget(p)}
                        >
                          <Trash2 className="size-3.5" />
                        </Button>
                      )}
                    </div>
                  </CardFooter>
                </div>
              </Card>
            );
          })}
        </div>
      )}

      {/* Create Project Dialog */}
      <Dialog
        open={showCreate}
        onOpenChange={(open) => {
          if (submitting && !open) return;
          setShowCreate(open);
          if (!open) setModalError("");
        }}
      >
        <DialogContent className="max-w-2xl" preventClose={submitting}>
          <DialogHeader>
            <DialogTitle>新建项目部署配方</DialogTitle>
            <DialogDescription>
              定义代码来源、算力偏好、启动命令与运维探活策略，保存后可随时一键部署。
            </DialogDescription>
          </DialogHeader>

          {modalError && (
            <Alert variant="destructive">
              <AlertCircle className="size-4" />
              <AlertDescription>{modalError}</AlertDescription>
            </Alert>
          )}

          <form onSubmit={handleCreate} className="space-y-4">
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label htmlFor="proj-name">项目名称 *</Label>
                <Input
                  id="proj-name"
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="如：vLLM Qwen3 推理服务"
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="proj-kind">工作负载类型</Label>
                <Select
                  value={kind}
                  onValueChange={(v) => setKind(v as "JOB" | "SERVICE")}
                >
                  <SelectTrigger id="proj-kind">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="JOB">JOB · 训练 / 微调 / 批处理脚本</SelectItem>
                    <SelectItem value="SERVICE">SERVICE · 常驻推理 API / Web 应用</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="proj-desc">简介</Label>
              <Input
                id="proj-desc"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="一句话说明用途"
              />
            </div>

            <Separator />

            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label htmlFor="proj-source">代码交付方式</Label>
                <Select
                  value={sourceType}
                  onValueChange={(v) => setSourceType(v as "INLINE" | "GIT" | "UPLOAD")}
                >
                  <SelectTrigger id="proj-source">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="INLINE">内联 Python 脚本</SelectItem>
                    <SelectItem value="GIT">Git 仓库拉取</SelectItem>
                    <SelectItem value="UPLOAD">使用已上传目录文件</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="proj-accel">偏好算力加速器</Label>
                <Select
                  value={preferredAccelerator}
                  onValueChange={setPreferredAccelerator}
                >
                  <SelectTrigger id="proj-accel">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="T4">NVIDIA T4 (16GB)</SelectItem>
                    <SelectItem value="L4">NVIDIA L4 (24GB)</SelectItem>
                    <SelectItem value="A100">NVIDIA A100 (40GB)</SelectItem>
                    <SelectItem value="H100">NVIDIA H100 (80GB)</SelectItem>
                    <SelectItem value="CPU">CPU Only</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>

            <div className="flex items-center justify-between rounded-md border bg-background/60 px-3.5 py-2.5">
              <div className="space-y-0.5">
                <Label htmlFor="proj-exclusive">独占运行时</Label>
                <p className="text-xs text-muted-foreground">
                  开启后不与其他项目混部在同一算力节点
                </p>
              </div>
              <Switch
                id="proj-exclusive"
                checked={exclusiveRuntime}
                onCheckedChange={setExclusiveRuntime}
              />
            </div>

            {sourceType === "GIT" && (
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                <div className="space-y-1.5 sm:col-span-2">
                  <Label htmlFor="proj-repo">Git 仓库地址</Label>
                  <Input
                    id="proj-repo"
                    value={repoUrl}
                    onChange={(e) => setRepoUrl(e.target.value)}
                    placeholder="https://github.com/org/repo.git"
                    className="font-mono text-xs"
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="proj-branch">分支</Label>
                  <Input
                    id="proj-branch"
                    value={branch}
                    onChange={(e) => setBranch(e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
              </div>
            )}

            {sourceType === "INLINE" && (
              <div className="space-y-1.5">
                <Label htmlFor="proj-script">内联脚本（写入 main.py）</Label>
                <Textarea
                  id="proj-script"
                  rows={5}
                  value={inlineScript}
                  onChange={(e) => setInlineScript(e.target.value)}
                  className="font-mono text-xs"
                />
              </div>
            )}

            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label htmlFor="proj-install">依赖安装命令（可选）</Label>
                <Input
                  id="proj-install"
                  value={installCmd}
                  onChange={(e) => setInstallCmd(e.target.value)}
                  placeholder="如：pip install -r requirements.txt"
                  className="font-mono text-xs"
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="proj-start">启动命令 *</Label>
                <Input
                  id="proj-start"
                  required
                  value={startCmd}
                  onChange={(e) => setStartCmd(e.target.value)}
                  placeholder="如：python3 -u train.py"
                  className="font-mono text-xs"
                />
              </div>
            </div>

            {kind === "SERVICE" ? (
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="proj-port">监听端口（健康探活）</Label>
                  <Input
                    id="proj-port"
                    value={healthPort}
                    onChange={(e) => setHealthPort(e.target.value)}
                    className="font-mono text-xs tabular-nums"
                  />
                </div>
                <div className="flex items-center justify-between rounded-md border bg-background/60 px-3.5 py-2.5">
                  <div className="space-y-0.5 pr-2">
                    <Label htmlFor="proj-tunnel">自动开启 Cloudflare Tunnel</Label>
                    <p className="text-[11px] text-muted-foreground">暴露临时公网 URL</p>
                  </div>
                  <Switch
                    id="proj-tunnel"
                    checked={enableTunnel}
                    onCheckedChange={setEnableTunnel}
                  />
                </div>
              </div>
            ) : (
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="proj-ckpt-dir">Checkpoint 本地子目录</Label>
                  <Input
                    id="proj-ckpt-dir"
                    value={checkpointDir}
                    onChange={(e) => setCheckpointDir(e.target.value)}
                    placeholder="如：checkpoints"
                    className="font-mono text-xs"
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="proj-ckpt-uri">远端同步目标（Drive / S3 / GCS）</Label>
                  <Input
                    id="proj-ckpt-uri"
                    value={checkpointUri}
                    onChange={(e) => setCheckpointUri(e.target.value)}
                    placeholder="/content/drive/MyDrive/ckpts 或 s3://bucket/path"
                    className="font-mono text-xs"
                  />
                </div>
              </div>
            )}

            <div className="space-y-1.5">
              <Label htmlFor="proj-env">
                加密环境变量 / Secrets（每行 KEY=VALUE，Fernet 加密落库）
              </Label>
              <Textarea
                id="proj-env"
                rows={3}
                value={envText}
                onChange={(e) => setEnvText(e.target.value)}
                placeholder={"HF_TOKEN=hf_xxxx\nWANDB_API_KEY=xxxx"}
                className="font-mono text-xs"
              />
            </div>

            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setShowCreate(false)}
                disabled={submitting}
              >
                取消
              </Button>
              <Button type="submit" size="sm" disabled={submitting}>
                {submitting ? "保存中…" : "保存项目配方"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Confirm Delete Project */}
      <ConfirmDialog
        open={!!deleteTarget}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
        title="删除项目配方？"
        description={
          deleteTarget
            ? `确认永久删除项目「${deleteTarget.name}」及其配置与加密环境变量？此操作不可撤销。`
            : ""
        }
        confirmLabel="确认删除"
        busy={deleting}
        onConfirm={handleConfirmDelete}
      />
    </div>
  );
}
