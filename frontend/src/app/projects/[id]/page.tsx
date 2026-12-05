"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { useParams, useSearchParams } from "next/navigation";
import {
  AlertCircle,
  Copy,
  ExternalLink,
  HardDriveUpload,
  Play,
  RotateCcw,
  Search,
  Square,
  Terminal,
} from "lucide-react";
import { toast } from "sonner";
import { api, safeExternalHttpUrl, sseUrl } from "@/lib/api";
import type { DeploymentItem, MetricSample, ProjectItem } from "@/lib/types";
import { copyToClipboard } from "@/lib/utils";
import { useAuth } from "@/components/AuthProvider";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { EmptyState } from "@/components/EmptyState";
import { MetricChart } from "@/components/MetricChart";
import { PageHeader } from "@/components/PageHeader";
import { StatusBadge } from "@/components/StatusBadge";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";

export default function ProjectDetailPage() {
  const { hasRole } = useAuth();
  const canOperate = hasRole("operator");
  const params = useParams<{ id: string }>();
  const searchParams = useSearchParams();
  const projectId = params.id;

  const [project, setProject] = useState<ProjectItem | null>(null);
  const [deployments, setDeployments] = useState<DeploymentItem[]>([]);
  const [selectedDepId, setSelectedDepId] = useState<string>(searchParams.get("dep") || "");
  const [logs, setLogs] = useState<string>("");
  const [logFilter, setLogFilter] = useState("");
  const [autoScroll, setAutoScroll] = useState(true);
  const [rtMetrics, setRtMetrics] = useState<MetricSample[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");

  // Confirmations
  const [confirmStop, setConfirmStop] = useState(false);
  const [confirmRedeploy, setConfirmRedeploy] = useState(false);

  const logViewportRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    try {
      const [p, deps] = await Promise.all([
        api.getProject(projectId),
        api.listDeployments({ project_id: projectId, limit: 25 }),
      ]);
      setProject(p);
      setDeployments(deps);
      setSelectedDepId((prev) => {
        if (prev && deps.some((d) => d.id === prev)) return prev;
        return deps[0]?.id || "";
      });
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载项目详情失败");
    } finally {
      setLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    load();
    const timer = setInterval(load, 5000);
    return () => clearInterval(timer);
  }, [load]);

  const activeDep = deployments.find((d) => d.id === selectedDepId) || null;
  const activeDepSafeUrl = safeExternalHttpUrl(activeDep?.public_url);

  // Live SSE log streaming
  useEffect(() => {
    if (!selectedDepId) {
      setLogs("");
      return;
    }
    const MAX_LOG_CHARS = 512 * 1024;
    const capTail = (text: string) =>
      text.length > MAX_LOG_CHARS ? text.slice(-MAX_LOG_CHARS) : text;

    setLogs("");
    const es = new EventSource(sseUrl(`/api/v1/deployments/${selectedDepId}/logs/stream`), {
      withCredentials: true,
    });
    es.addEventListener("log", (ev) => {
      try {
        const parsed = JSON.parse((ev as MessageEvent).data) as {
          text?: string;
          reset?: boolean;
        };
        if (parsed.reset) {
          setLogs(capTail(parsed.text || ""));
        } else if (parsed.text) {
          setLogs((prev) => capTail(prev + parsed.text));
        }
      } catch {
        // ignore malformed chunk
      }
    });
    return () => es.close();
  }, [selectedDepId]);

  useEffect(() => {
    if (autoScroll && logViewportRef.current) {
      logViewportRef.current.scrollTop = logViewportRef.current.scrollHeight;
    }
  }, [logs, autoScroll]);

  useEffect(() => {
    if (!activeDep?.runtime_id) {
      setRtMetrics([]);
      return;
    }
    api
      .getRuntimeMetrics(activeDep.runtime_id, 30)
      .then(setRtMetrics)
      .catch(() => setRtMetrics([]));
  }, [activeDep?.runtime_id, deployments]);

  const filteredLines = logs
    .split("\n")
    .filter((line) => !logFilter || line.toLowerCase().includes(logFilter.toLowerCase()));

  const runAction = async (key: string, fn: () => Promise<void>) => {
    setBusy(key);
    setError("");
    try {
      await fn();
      await load();
    } catch (e) {
      const msg = e instanceof Error ? e.message : "操作失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setBusy("");
    }
  };

  const canStopActive =
    !!activeDep && ["SYNCING", "BUILDING", "RUNNING"].includes(activeDep.status);

  return (
    <div className="space-y-6">
      <PageHeader
        backHref="/projects"
        backLabel="返回项目部署列表"
        title={project?.name || (loading ? "加载项目中…" : "项目控制室")}
        description={project?.description || "实时观测部署日志、节点遥测曲线与生命周期控制"}
        badge={project ? <StatusBadge value={project.kind} showDot={false} /> : undefined}
        actions={
          canOperate ? (
            <>
              {activeDep && project?.checkpoint_dir && (
                <Button
                  variant="outline"
                  size="sm"
                  disabled={!!busy}
                  onClick={() =>
                    runAction("ckpt", async () => {
                      const res = await api.syncCheckpoint(activeDep.id);
                      toast.success(`Checkpoint 同步完成：${res.message}`);
                    })
                  }
                >
                  <HardDriveUpload className="size-3.5" />
                  {busy === "ckpt" ? "备份中…" : "备份 Checkpoint"}
                </Button>
              )}

              {activeDep && (
                <Button
                  variant="outline"
                  size="sm"
                  disabled={!!busy}
                  onClick={() => setConfirmRedeploy(true)}
                >
                  <RotateCcw className="size-3.5" />
                  重建并恢复
                </Button>
              )}

              {canStopActive && (
                <Button
                  variant="outline"
                  size="sm"
                  className="text-red-400 hover:border-destructive/40 hover:bg-destructive/10 hover:text-red-300"
                  disabled={!!busy}
                  onClick={() => setConfirmStop(true)}
                >
                  <Square className="size-3.5" />
                  停止
                </Button>
              )}

              <Button
                size="sm"
                disabled={!!busy}
                onClick={() =>
                  runAction("deploy", async () => {
                    const dep = await api.deployProject(projectId, {});
                    setSelectedDepId(dep.id);
                    toast.success(`已发起新部署 ${dep.id}`);
                  })
                }
              >
                <Play className="size-3.5" />
                {busy === "deploy" ? "部署中…" : "新部署"}
              </Button>
            </>
          ) : undefined
        }
      />

      {error && (
        <Alert variant="destructive">
          <AlertCircle className="size-4" />
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      {/* Active Deployment Metadata Strip */}
      {loading ? (
        <Skeleton className="h-24 w-full" />
      ) : activeDep ? (
        <Card>
          <CardContent className="grid grid-cols-1 gap-4 p-4 text-xs sm:grid-cols-2 lg:grid-cols-5">
            <div className="space-y-1.5">
              <Label htmlFor="dep-history-select" className="text-muted-foreground">
                部署记录
              </Label>
              <Select value={selectedDepId} onValueChange={setSelectedDepId}>
                <SelectTrigger id="dep-history-select" className="h-8 font-mono text-xs">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {deployments.map((d) => (
                    <SelectItem key={d.id} value={d.id} className="font-mono">
                      {d.id.slice(0, 12)} ({d.status})
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div className="space-y-1.5">
              <div className="text-xs text-muted-foreground">状态 / PID</div>
              <div className="flex items-center gap-2 pt-1">
                <StatusBadge value={activeDep.status} />
                <span className="font-mono tabular-nums text-muted-foreground">
                  PID {activeDep.pid ?? "—"}
                </span>
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="text-xs text-muted-foreground">运行节点</div>
              <div className="truncate pt-1 font-mono text-foreground">
                {activeDep.runtime_label}
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="text-xs text-muted-foreground">调度策略</div>
              <div className="truncate pt-1 font-mono text-foreground">
                {activeDep.trigger_reason}
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="text-xs text-muted-foreground">服务访问 / 健康</div>
              <div className="flex items-center gap-1.5 pt-1">
                {activeDepSafeUrl ? (
                  <>
                    <a
                      href={activeDepSafeUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex min-w-0 items-center gap-1 font-mono text-sky-400 hover:underline"
                    >
                      <span className="truncate">{activeDepSafeUrl}</span>
                      <ExternalLink className="size-3 shrink-0" />
                    </a>
                    <Button
                      variant="ghost"
                      size="icon-sm"
                      className="size-6 shrink-0"
                      aria-label="复制服务访问地址"
                      onClick={async () => {
                        const ok = await copyToClipboard(activeDepSafeUrl);
                        if (ok) {
                          toast.success("已复制服务访问地址");
                        } else {
                          toast.error("复制失败，请手动复制链接");
                        }
                      }}
                    >
                      <Copy className="size-3" />
                    </Button>
                  </>
                ) : (
                  <StatusBadge value={activeDep.health_status} showDot={false} />
                )}
              </div>
            </div>
          </CardContent>
        </Card>
      ) : null}

      {/* Main Split: Live SSE Logs + Telemetry & Recipe */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <Card className="flex flex-col lg:col-span-2">
          <CardHeader className="flex flex-col gap-3 border-b sm:flex-row sm:items-center sm:justify-between">
            <div className="min-w-0 space-y-1">
              <div className="flex items-center gap-2">
                <Terminal className="size-4 text-muted-foreground" />
                <CardTitle>实时流式日志（SSE）</CardTitle>
                <Badge variant="secondary" className="font-mono text-[10px] tabular-nums">
                  {logs ? filteredLines.length : 0} 行
                </Badge>
              </div>
              {activeDep && (
                <CardDescription className="truncate font-mono text-[11px]">
                  {activeDep.log_path}
                </CardDescription>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-2.5">
              <div className="relative">
                <Search className="pointer-events-none absolute left-2.5 top-2 size-3.5 text-muted-foreground" />
                <Input
                  value={logFilter}
                  onChange={(e) => setLogFilter(e.target.value)}
                  placeholder="过滤关键词…"
                  aria-label="过滤日志关键词"
                  className="h-8 w-44 pl-8 text-xs"
                />
              </div>

              <div className="flex items-center gap-1.5">
                <Switch
                  id="log-auto-scroll"
                  checked={autoScroll}
                  onCheckedChange={setAutoScroll}
                />
                <Label htmlFor="log-auto-scroll" className="cursor-pointer text-muted-foreground">
                  跟随
                </Label>
              </div>

              <Button
                variant="outline"
                size="icon-sm"
                aria-label="复制当前日志"
                disabled={!logs}
                onClick={async () => {
                  const ok = await copyToClipboard(filteredLines.join("\n"));
                  if (ok) {
                    toast.success("已复制当前日志内容");
                  } else {
                    toast.error("复制失败，请手动选择日志文本");
                  }
                }}
              >
                <Copy className="size-3.5" />
              </Button>
            </div>
          </CardHeader>

          <CardContent className="p-0">
            <div
              ref={logViewportRef}
              className="h-[480px] overflow-y-auto rounded-b-lg bg-background p-4 font-mono text-xs leading-relaxed"
            >
              {!activeDep ? (
                <EmptyState
                  compact
                  title="暂无部署记录"
                  description="点击右上角「新部署」立即调度算力并查看实时输出日志。"
                  className="h-full border-0 bg-transparent"
                />
              ) : filteredLines.length === 0 || (filteredLines.length === 1 && !filteredLines[0]) ? (
                <div className="text-muted-foreground">
                  {logFilter ? "没有匹配过滤条件的日志行" : "等待远端进程日志输出…"}
                </div>
              ) : (
                filteredLines.map((line, i) => (
                  <div
                    key={i}
                    className={
                      line.includes("[ERROR]") || line.toLowerCase().includes("traceback")
                        ? "text-red-400"
                        : line.includes("[TUNNEL]") || line.includes("[CKPT]")
                        ? "text-sky-400"
                        : line.includes("[CONTROL]")
                        ? "text-emerald-400"
                        : "text-foreground/90"
                    }
                  >
                    {line || " "}
                  </div>
                ))
              )}
            </div>
          </CardContent>
        </Card>

        <div className="space-y-6">
          <Card>
            <CardHeader>
              <CardTitle>关联节点实时资源曲线</CardTitle>
              <CardDescription>近 30 分钟算力遥测指标</CardDescription>
            </CardHeader>
            <CardContent>
              <MetricChart data={rtMetrics} height={200} />
            </CardContent>
          </Card>

          {project && (
            <Card>
              <CardHeader>
                <CardTitle>项目配方摘要</CardTitle>
              </CardHeader>
              <CardContent>
                <dl className="space-y-2.5 text-xs">
                  <div className="flex items-center justify-between gap-3">
                    <dt className="text-muted-foreground">Slug</dt>
                    <dd className="truncate font-mono text-foreground">{project.slug}</dd>
                  </div>
                  <div className="flex items-center justify-between gap-3">
                    <dt className="text-muted-foreground">代码源</dt>
                    <dd className="font-mono text-foreground">{project.source_type}</dd>
                  </div>
                  {project.repo_url && (
                    <div className="flex items-center justify-between gap-3">
                      <dt className="shrink-0 text-muted-foreground">Git 仓库</dt>
                      <dd
                        className="truncate font-mono text-foreground"
                        title={`${project.repo_url} (${project.branch})`}
                      >
                        {project.repo_url.replace(/^https?:\/\//, "").replace(/\.git$/, "")}
                      </dd>
                    </div>
                  )}
                  <div className="flex items-center justify-between gap-3">
                    <dt className="shrink-0 text-muted-foreground">启动命令</dt>
                    <dd className="truncate font-mono text-foreground">{project.start_cmd}</dd>
                  </div>
                  <div className="flex items-center justify-between gap-3">
                    <dt className="shrink-0 text-muted-foreground">Checkpoint</dt>
                    <dd className="truncate font-mono text-foreground">
                      {project.checkpoint_dir || "未启用"}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between gap-3">
                    <dt className="shrink-0 text-muted-foreground">Secrets 键</dt>
                    <dd className="truncate font-mono text-foreground">
                      {project.env_keys.length > 0 ? project.env_keys.join(", ") : "无"}
                    </dd>
                  </div>
                </dl>
              </CardContent>
            </Card>
          )}
        </div>
      </div>

      {/* Confirm Stop */}
      <ConfirmDialog
        open={confirmStop}
        onOpenChange={setConfirmStop}
        title="停止当前运行中的部署？"
        description="将立即向远端进程发送终止信号。如需保留训练权重，建议先点击「备份 Checkpoint」。"
        confirmLabel="确认停止"
        busy={busy === "stop"}
        onConfirm={async () => {
          if (!activeDep) return;
          await runAction("stop", async () => {
            await api.stopDeployment(activeDep.id);
            toast.success("已发送终止信号停止进程");
            setConfirmStop(false);
          });
        }}
      />

      {/* Confirm Rebuild & Restore */}
      <ConfirmDialog
        open={confirmRedeploy}
        onOpenChange={setConfirmRedeploy}
        title="强制申请新运行时并恢复部署？"
        description="系统将跳过旧节点复用、重新申请全新 Google Colab 运行时，并尝试自动恢复已同步的 Checkpoint。"
        confirmLabel="确认重建恢复"
        variant="default"
        busy={busy === "redeploy"}
        onConfirm={async () => {
          if (!activeDep) return;
          await runAction("redeploy", async () => {
            const dep = await api.redeployDeployment(activeDep.id, true, true);
            setSelectedDepId(dep.id);
            toast.success(`已新建运行时并恢复部署 ${dep.id}`);
            setConfirmRedeploy(false);
          });
        }}
      />
    </div>
  );
}
