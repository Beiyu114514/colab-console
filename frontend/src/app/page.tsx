"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import {
  Activity,
  AlertCircle,
  AlertTriangle,
  ArrowUpRight,
  Bell,
  Coins,
  Cpu,
  ExternalLink,
  RefreshCw,
  Rocket,
  Square,
} from "lucide-react";
import { toast } from "sonner";
import {
  api,
  formatCcuSource,
  formatComputeUnits,
  formatDurationHours,
  safeExternalHttpUrl,
} from "@/lib/api";
import type {
  AlertEvent,
  DashboardSummary,
  DeploymentItem,
  MetricSample,
  RuntimeItem,
} from "@/lib/types";
import { cn } from "@/lib/utils";
import { useConsoleEvents } from "@/components/AppShell";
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
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

export default function DashboardPage() {
  const { hasRole } = useAuth();
  const { subscribeEvents } = useConsoleEvents();
  const canOperate = hasRole("operator");
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const [summary, setSummary] = useState<DashboardSummary | null>(null);
  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [selectedRtId, setSelectedRtId] = useState<string>("");
  const [metrics, setMetrics] = useState<MetricSample[]>([]);
  const [deployments, setDeployments] = useState<DeploymentItem[]>([]);
  const [alerts, setAlerts] = useState<AlertEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [sampling, setSampling] = useState(false);
  const [stopTarget, setStopTarget] = useState<DeploymentItem | null>(null);
  const [stopping, setStopping] = useState(false);
  const [error, setError] = useState("");

  const loadAll = useCallback(async (manual = false) => {
    if (manual) setRefreshing(true);
    try {
      const [sum, rts, deps, evts] = await Promise.all([
        api.getDashboardSummary(),
        api.listRuntimes(),
        api.listDeployments({ limit: 12 }),
        api.listAlertEvents(8),
      ]);
      setSummary(sum);
      setRuntimes(rts);
      setDeployments(deps);
      setAlerts(evts);
      setSelectedRtId((prev) => {
        if (prev && rts.some((r) => r.id === prev)) return prev;
        return rts.find((r) => r.status === "READY")?.id || rts[0]?.id || "";
      });
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载控制面数据失败");
    } finally {
      setLoading(false);
      if (manual) setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    if (typeof window !== "undefined") {
      const url = new URL(window.location.href);
      if (url.searchParams.get("auth") === "ok") {
        toast.success("Google Colab OAuth 授权绑定成功");
        url.searchParams.delete("auth");
        window.history.replaceState({}, "", url.pathname + url.search);
      }
    }
  }, []);

  useEffect(() => {
    loadAll();
    const timer = setInterval(() => loadAll(), 8000);
    const scheduleReload = () => {
      if (debounceRef.current) return;
      debounceRef.current = setTimeout(() => {
        debounceRef.current = null;
        loadAll();
      }, 750);
    };
    const unsubscribe = subscribeEvents(
      [
        "metric_sampled",
        "compute_units_updated",
        "deployment_updated",
        "runtime_updated",
        "runtime_deleted",
        "runtime_lost",
        "runtime_reset",
        "alert_triggered",
      ],
      scheduleReload
    );
    return () => {
      clearInterval(timer);
      unsubscribe();
      if (debounceRef.current) {
        clearTimeout(debounceRef.current);
        debounceRef.current = null;
      }
    };
  }, [loadAll, subscribeEvents]);

  useEffect(() => {
    if (!selectedRtId) {
      setMetrics([]);
      return;
    }
    api
      .getRuntimeMetrics(selectedRtId, 60)
      .then(setMetrics)
      .catch(() => setMetrics([]));
  }, [selectedRtId, runtimes]);

  const handleSampleNow = async () => {
    if (!selectedRtId) return;
    setSampling(true);
    try {
      await api.sampleRuntime(selectedRtId);
      await loadAll();
      toast.success("已完成一次节点实时采样");
    } catch (e) {
      const msg = e instanceof Error ? e.message : "采样失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setSampling(false);
    }
  };

  const handleConfirmStop = async () => {
    if (!stopTarget) return;
    setStopping(true);
    try {
      await api.stopDeployment(stopTarget.id);
      toast.success(`已停止部署 ${stopTarget.project_name}`);
      setStopTarget(null);
      await loadAll();
    } catch (e) {
      const msg = e instanceof Error ? e.message : "停止失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setStopping(false);
    }
  };

  const vramUsedGb = summary ? (summary.total_vram_used_mb / 1024).toFixed(1) : "0.0";
  const vramTotalGb = summary ? (summary.total_vram_total_mb / 1024).toFixed(1) : "0.0";

  return (
    <div className="space-y-6">
      <PageHeader
        title="总览监控仪表盘"
        description="实时聚合 Google Colab 算力节点状态、GPU 显存曲线与项目部署动态"
        actions={
          <>
            <Button
              variant="outline"
              size="sm"
              onClick={() => loadAll(true)}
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
            <Button size="sm" asChild>
              <Link href="/projects">
                <Rocket className="size-3.5" />
                部署项目
              </Link>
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

      {/* KPI Row */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {loading ? (
          Array.from({ length: 4 }).map((_, i) => (
            <Card key={i}>
              <CardHeader className="pb-2">
                <Skeleton className="h-3.5 w-24" />
              </CardHeader>
              <CardContent className="space-y-2">
                <Skeleton className="h-7 w-16" />
                <Skeleton className="h-3 w-28" />
              </CardContent>
            </Card>
          ))
        ) : (
          <>
            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  活跃算力节点
                </CardTitle>
                <Cpu className="size-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="flex items-baseline gap-2">
                  <span className="text-2xl font-semibold tabular-nums">
                    {summary?.ready_runtimes ?? 0}
                  </span>
                  <span className="text-xs tabular-nums text-muted-foreground">
                    / {summary?.total_runtimes ?? 0} 总计
                  </span>
                </div>
                <Link
                  href="/runtimes"
                  className="mt-1 inline-flex items-center gap-1 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground"
                >
                  管理算力池
                  <ArrowUpRight className="size-3" />
                </Link>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  运行中部署
                </CardTitle>
                <Rocket className="size-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="flex items-baseline gap-2">
                  <span className="text-2xl font-semibold tabular-nums">
                    {summary?.running_deployments ?? 0}
                  </span>
                  <span className="text-xs tabular-nums text-muted-foreground">
                    共 {summary?.total_projects ?? 0} 个项目配方
                  </span>
                </div>
                <Link
                  href="/projects"
                  className="mt-1 inline-flex items-center gap-1 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground"
                >
                  查看全部项目
                  <ArrowUpRight className="size-3" />
                </Link>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  平均 GPU 利用率
                </CardTitle>
                <Activity className="size-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="text-2xl font-semibold tabular-nums">
                  {summary?.avg_gpu_util_pct ?? 0}%
                </div>
                <p className="mt-1 text-xs tabular-nums text-muted-foreground">
                  总显存 {vramUsedGb} / {vramTotalGb} GB
                </p>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  24h 告警事件
                </CardTitle>
                <AlertTriangle className="size-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="text-2xl font-semibold tabular-nums">
                  {summary?.active_alerts_24h ?? 0}
                </div>
                <Link
                  href="/settings?tab=alerts"
                  className="mt-1 inline-flex items-center gap-1 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground"
                >
                  配置告警规则
                  <ArrowUpRight className="size-3" />
                </Link>
              </CardContent>
            </Card>
          </>
        )}
      </div>

      {/* Compute Units Summary Strip */}
      {!loading && summary && (() => {
        const ccuSource = formatCcuSource(summary.compute_units_source);
        const lowBal =
          summary.compute_units_balance !== null &&
          summary.compute_units_balance <= 20;
        return (
          <Card className={cn(lowBal && "border-amber-500/40")}>
            <CardContent className="flex flex-wrap items-center justify-between gap-4 p-4">
              <div className="flex items-center gap-3">
                <div
                  className={cn(
                    "flex size-9 shrink-0 items-center justify-center rounded-md border",
                    lowBal
                      ? "border-amber-500/40 bg-amber-500/10 text-amber-300"
                      : "border-border bg-muted/50 text-foreground"
                  )}
                >
                  <Coins className="size-4" />
                </div>
                <div className="space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-xs font-medium text-foreground">
                      计算点数用量监测
                    </span>
                    <Badge variant={ccuSource.variant} className="px-1.5 py-0 text-[10px]">
                      {ccuSource.label}
                    </Badge>
                  </div>
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
                    <span>
                      剩余{" "}
                      <span
                        className={cn(
                          "font-mono font-semibold tabular-nums",
                          lowBal ? "text-amber-300" : "text-foreground"
                        )}
                      >
                        {summary.compute_units_balance !== null
                          ? `${formatComputeUnits(summary.compute_units_balance, 2)} CU`
                          : "未校准"}
                      </span>
                    </span>
                    <span>
                      当前速率{" "}
                      <span className="font-mono font-medium tabular-nums text-foreground">
                        {formatComputeUnits(summary.compute_units_rate_hourly, 2)} CU/h
                      </span>
                    </span>
                    <span>
                      24h 消耗{" "}
                      <span className="font-mono font-medium tabular-nums text-foreground">
                        {formatComputeUnits(summary.compute_units_consumed_24h, 2)} CU
                      </span>
                    </span>
                    <span>
                      预计续航{" "}
                      <span className="font-mono font-medium tabular-nums text-foreground">
                        {summary.compute_units_rate_hourly <= 0
                          ? "空闲无消耗"
                          : formatDurationHours(summary.compute_units_estimated_remaining_hours)}
                      </span>
                    </span>
                  </div>
                </div>
              </div>
              <Button variant="outline" size="sm" asChild>
                <Link href="/usage">
                  查看用量明细
                  <ArrowUpRight className="size-3.5" />
                </Link>
              </Button>
            </CardContent>
          </Card>
        );
      })()}

      {/* Telemetry & Alerts */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="space-y-1">
              <CardTitle>实时 GPU / 显存 / CPU 遥测趋势</CardTitle>
              <CardDescription>
                通过轻量探针周期采集，可切换节点查看近 60 分钟走势
              </CardDescription>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {runtimes.length > 0 && (
                <Select value={selectedRtId} onValueChange={setSelectedRtId}>
                  <SelectTrigger
                    aria-label="选择监控运行时节点"
                    className="h-8 w-[220px] text-xs"
                  >
                    <SelectValue placeholder="选择运行时" />
                  </SelectTrigger>
                  <SelectContent>
                    {runtimes.map((rt) => (
                      <SelectItem key={rt.id} value={rt.id}>
                        {rt.display_name} ({rt.accelerator || "CPU"})
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
              {selectedRtId && canOperate && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={handleSampleNow}
                  disabled={sampling}
                >
                  {sampling ? "采样中…" : "立即采样"}
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent>
            {loading ? (
              <Skeleton className="h-[260px] w-full" />
            ) : (
              <MetricChart
                data={metrics}
                height={240}
                emptyDescription="等待下一轮探针自动上报，或点击右上角立即采样。"
              />
            )}
          </CardContent>
        </Card>

        <Card className="flex flex-col">
          <CardHeader className="flex flex-row items-center justify-between space-y-0">
            <div className="space-y-1">
              <CardTitle>最近告警动态</CardTitle>
              <CardDescription>运行时失联、显存与任务异常记录</CardDescription>
            </div>
            <Button variant="ghost" size="sm" asChild>
              <Link href="/settings?tab=alerts">全部</Link>
            </Button>
          </CardHeader>
          <CardContent className="flex-1">
            {loading ? (
              <div className="space-y-2.5">
                {Array.from({ length: 3 }).map((_, i) => (
                  <Skeleton key={i} className="h-16 w-full" />
                ))}
              </div>
            ) : alerts.length === 0 ? (
              <EmptyState
                compact
                icon={<Bell className="size-4" />}
                title="暂无告警事件"
                description="运行时 404 回收、显存超限或任务失败将自动记录。"
                className="min-h-[240px]"
              />
            ) : (
              <ScrollArea className="h-[268px] pr-3">
                <div className="space-y-2.5">
                  {alerts.map((ev) => (
                    <div
                      key={ev.id}
                      className="rounded-md border bg-background/60 p-3 text-xs"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <StatusBadge value={ev.severity} showDot={false} />
                        <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                          {new Date(ev.created_at).toLocaleTimeString()}
                        </span>
                      </div>
                      <div className="mt-1.5 font-medium text-foreground">
                        {ev.title}
                      </div>
                      {ev.detail && (
                        <p className="mt-1 line-clamp-2 text-[11px] text-muted-foreground text-pretty">
                          {ev.detail}
                        </p>
                      )}
                    </div>
                  ))}
                </div>
              </ScrollArea>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Recent Deployments */}
      <Card>
        <CardHeader className="flex flex-row items-center justify-between space-y-0 border-b">
          <div className="space-y-1">
            <CardTitle>近期项目部署记录</CardTitle>
            <CardDescription>最近 12 次训练任务与推理服务的调度与运行状态</CardDescription>
          </div>
          <Button variant="ghost" size="sm" asChild>
            <Link href="/projects">
              管理全部项目
              <ArrowUpRight className="size-3.5" />
            </Link>
          </Button>
        </CardHeader>
        <CardContent className="p-0">
          {loading ? (
            <div className="space-y-3 p-5">
              {Array.from({ length: 4 }).map((_, i) => (
                <Skeleton key={i} className="h-10 w-full" />
              ))}
            </div>
          ) : deployments.length === 0 ? (
            <div className="p-5">
              <EmptyState
                compact
                icon={<Rocket className="size-4" />}
                title="尚未触发任何部署"
                description="前往「项目部署」创建或一键运行内置微调、推理服务示例。"
                action={
                  <Button size="sm" asChild>
                    <Link href="/projects">前往项目部署</Link>
                  </Button>
                }
              />
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow className="hover:bg-transparent">
                  <TableHead className="pl-5">项目</TableHead>
                  <TableHead>类型</TableHead>
                  <TableHead>目标运行时</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>访问入口 / 健康</TableHead>
                  <TableHead>开始时间</TableHead>
                  <TableHead className="pr-5 text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {deployments.map((dep) => {
                  const safePublicUrl = safeExternalHttpUrl(dep.public_url);
                  const canStop =
                    canOperate && ["SYNCING", "BUILDING", "RUNNING"].includes(dep.status);
                  return (
                    <TableRow key={dep.id}>
                      <TableCell className="pl-5 font-medium text-foreground">
                        <Link
                          href={`/projects/${dep.project_id}`}
                          className="hover:underline"
                        >
                          {dep.project_name}
                        </Link>
                      </TableCell>
                      <TableCell>
                        <StatusBadge value={dep.project_kind} showDot={false} />
                      </TableCell>
                      <TableCell className="font-mono text-muted-foreground">
                        {dep.runtime_label}
                      </TableCell>
                      <TableCell>
                        <StatusBadge value={dep.status} />
                      </TableCell>
                      <TableCell>
                        {safePublicUrl ? (
                          <a
                            href={safePublicUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex max-w-[220px] items-center gap-1 font-mono text-sky-400 hover:underline"
                          >
                            <span className="truncate">{safePublicUrl}</span>
                            <ExternalLink className="size-3 shrink-0" />
                          </a>
                        ) : (
                          <StatusBadge value={dep.health_status} showDot={false} />
                        )}
                      </TableCell>
                      <TableCell className="font-mono tabular-nums text-muted-foreground">
                        {new Date(dep.started_at).toLocaleString()}
                      </TableCell>
                      <TableCell className="pr-5 text-right">
                        <div className="inline-flex items-center gap-1.5">
                          <Button variant="outline" size="sm" asChild className="h-7 px-2.5">
                            <Link href={`/projects/${dep.project_id}?dep=${dep.id}`}>
                              日志
                            </Link>
                          </Button>
                          {canStop && (
                            <Button
                              variant="outline"
                              size="sm"
                              className="h-7 px-2.5 text-red-400 hover:border-destructive/40 hover:bg-destructive/10 hover:text-red-300"
                              onClick={() => setStopTarget(dep)}
                            >
                              <Square className="size-3" />
                              停止
                            </Button>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={!!stopTarget}
        onOpenChange={(open) => {
          if (!open) setStopTarget(null);
        }}
        title="停止正在运行的部署？"
        description={
          stopTarget
            ? `将向项目「${stopTarget.project_name}」的远端进程发送终止信号，未保存的训练进度可能会丢失。`
            : ""
        }
        confirmLabel="确认停止"
        busy={stopping}
        onConfirm={handleConfirmStop}
      />
    </div>
  );
}
