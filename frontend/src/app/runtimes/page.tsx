"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import {
  AlertCircle,
  ChevronDown,
  ChevronUp,
  Coins,
  Cpu,
  FolderOpen,
  KeyRound,
  Plus,
  RefreshCw,
  Terminal,
  Trash2,
} from "lucide-react";
import { toast } from "sonner";
import { api, formatTtl } from "@/lib/api";
import type { KernelItem, RuntimeItem, RuntimeSpec } from "@/lib/types";
import { cn } from "@/lib/utils";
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
import { Progress } from "@/components/ui/progress";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

function ResourceMeter({
  label,
  used,
  total,
  unit,
  indicatorClassName,
}: {
  label: string;
  used: number;
  total: number;
  unit: string;
  indicatorClassName?: string;
}) {
  const pct = total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 0;
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2 text-xs">
        <span className="truncate text-muted-foreground">{label}</span>
        <span className="shrink-0 font-mono text-[11px] tabular-nums text-foreground">
          {used.toFixed(1)} / {total.toFixed(1)} {unit} ({pct}%)
        </span>
      </div>
      <Progress value={pct} indicatorClassName={indicatorClassName} />
    </div>
  );
}

export default function RuntimesPage() {
  const { hasRole } = useAuth();
  const canOperate = hasRole("operator");

  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [specs, setSpecs] = useState<RuntimeSpec[]>([]);
  const [kernelsByRt, setKernelsByRt] = useState<Record<string, KernelItem[]>>({});
  const [loadingKernelsByRt, setLoadingKernelsByRt] = useState<Record<string, boolean>>({});
  const [kernelErrorByRt, setKernelErrorByRt] = useState<Record<string, string>>({});
  const [openKernels, setOpenKernels] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(true);
  const [showCreate, setShowCreate] = useState(false);
  const [creating, setCreating] = useState(false);
  const [busyId, setBusyId] = useState("");
  const [error, setError] = useState("");
  const [modalError, setModalError] = useState("");

  // Destructive confirmation states
  const [deleteRtTarget, setDeleteRtTarget] = useState<RuntimeItem | null>(null);
  const [deletingRt, setDeletingRt] = useState(false);
  const [killKernelTarget, setKillKernelTarget] = useState<{
    rtId: string;
    rtName: string;
    kernel: KernelItem;
  } | null>(null);
  const [killingKernel, setKillingKernel] = useState(false);

  // Create form state
  const [displayName, setDisplayName] = useState("");
  const [selectedSpecIdx, setSelectedSpecIdx] = useState<number>(-1);

  const load = useCallback(async () => {
    try {
      const [rts, sps] = await Promise.all([api.listRuntimes(), api.listSpecs()]);
      setRuntimes(rts);
      setSpecs(sps);
      setSelectedSpecIdx((prev) => {
        if (prev >= 0 && prev < sps.length && sps[prev]?.eligible) return prev;
        const t4Idx = sps.findIndex((s) => s.eligible && s.accelerator === "T4");
        if (t4Idx >= 0) return t4Idx;
        const firstEligible = sps.findIndex((s) => s.eligible);
        return firstEligible >= 0 ? firstEligible : -1;
      });
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载算力池失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, 10000);
    return () => clearInterval(timer);
  }, [load]);

  const selectedSpec = selectedSpecIdx >= 0 ? specs[selectedSpecIdx] : undefined;

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    const spec = selectedSpec;
    if (!spec?.eligible) return;
    setCreating(true);
    setModalError("");
    try {
      const created = await api.createRuntime({
        display_name: displayName.trim(),
        variant: spec.variant,
        accelerator: spec.accelerator,
        shape: spec.shape,
      });
      setDisplayName("");
      setModalError("");
      setShowCreate(false);
      toast.success(`运行时 ${created.display_name} 已申请就绪`);
      await load();
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "创建运行时失败");
    } finally {
      setCreating(false);
    }
  };

  const handleSync = async () => {
    setBusyId("sync");
    try {
      await api.syncRuntimes();
      await load();
      toast.success("已同步远端 Colab 实例列表");
    } catch (err) {
      const msg = err instanceof Error ? err.message : "同步远端实例失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setBusyId("");
    }
  };

  const loadKernels = async (rtId: string) => {
    setLoadingKernelsByRt((prev) => ({ ...prev, [rtId]: true }));
    setKernelErrorByRt((prev) => ({ ...prev, [rtId]: "" }));
    try {
      const ks = await api.listKernels(rtId);
      setKernelsByRt((prev) => ({ ...prev, [rtId]: ks }));
    } catch (err) {
      const msg = err instanceof Error ? err.message : "获取 Kernel 失败";
      setKernelErrorByRt((prev) => ({ ...prev, [rtId]: msg }));
      setError(msg);
      toast.error(msg);
    } finally {
      setLoadingKernelsByRt((prev) => ({ ...prev, [rtId]: false }));
    }
  };

  const toggleKernels = async (rtId: string) => {
    const next = !openKernels[rtId];
    setOpenKernels((prev) => ({ ...prev, [rtId]: next }));
    if (next) {
      await loadKernels(rtId);
    }
  };

  const handleRefreshToken = async (rt: RuntimeItem) => {
    setBusyId(rt.id);
    setError("");
    try {
      await api.refreshRuntimeToken(rt.id);
      await load();
      toast.success(`已续签 ${rt.display_name} 的 Proxy Token`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "续签 Token 失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setBusyId("");
    }
  };

  const handleConfirmDeleteRt = async () => {
    if (!deleteRtTarget) return;
    setDeletingRt(true);
    try {
      await api.deleteRuntime(deleteRtTarget.id);
      toast.success(`已销毁运行时 ${deleteRtTarget.display_name}`);
      setDeleteRtTarget(null);
      await load();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "销毁运行时失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setDeletingRt(false);
    }
  };

  const handleConfirmKillKernel = async () => {
    if (!killKernelTarget) return;
    setKillingKernel(true);
    try {
      await api.killKernel(killKernelTarget.rtId, killKernelTarget.kernel.id);
      toast.success(`已终止 Kernel ${killKernelTarget.kernel.id.slice(0, 10)}`);
      await loadKernels(killKernelTarget.rtId);
      setKillKernelTarget(null);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "终止 Kernel 失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setKillingKernel(false);
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title="算力池管理"
        description={
          <>
            直接映射 <span className="font-mono text-foreground">v1beta.runtimes</span> 与{" "}
            <span className="font-mono text-foreground">v1beta.runtimespecs</span>
            ，支持自动续签 1h Proxy Token 与 Kernel 显存清理
          </>
        }
        actions={
          canOperate ? (
            <>
              <Button
                variant="outline"
                size="sm"
                onClick={handleSync}
                disabled={busyId === "sync"}
              >
                <RefreshCw
                  className={cn(
                    "size-3.5",
                    busyId === "sync" && "animate-spin motion-reduce:animate-none"
                  )}
                />
                同步远端实例
              </Button>
              <Button
                size="sm"
                onClick={() => {
                  setModalError("");
                  setShowCreate(true);
                }}
              >
                <Plus className="size-3.5" />
                申请新运行时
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

      {/* Runtime Grid */}
      {loading ? (
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
          {Array.from({ length: 2 }).map((_, i) => (
            <Card key={i}>
              <CardHeader>
                <Skeleton className="h-5 w-44" />
                <Skeleton className="h-3.5 w-64" />
              </CardHeader>
              <CardContent className="space-y-3">
                <Skeleton className="h-24 w-full" />
              </CardContent>
              <CardFooter>
                <Skeleton className="h-8 w-full" />
              </CardFooter>
            </Card>
          ))}
        </div>
      ) : runtimes.length === 0 ? (
        <EmptyState
          icon={<Cpu className="size-5" />}
          title="当前暂无算力运行时"
          description="申请一台 Google Colab GPU/CPU 实例，或点击「同步远端实例」拉取已有节点。"
          action={
            canOperate ? (
              <Button
                size="sm"
                onClick={() => {
                  setModalError("");
                  setShowCreate(true);
                }}
              >
                <Plus className="size-3.5" />
                申请新运行时
              </Button>
            ) : undefined
          }
        />
      ) : (
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
          {runtimes.map((rt) => {
            const m = rt.latest_metric;
            const kernels = kernelsByRt[rt.id];
            const isLoadingKernels = !!loadingKernelsByRt[rt.id];
            const kernelError = kernelErrorByRt[rt.id];
            const isKernelsOpen = !!openKernels[rt.id];
            const ttlLow = (rt.token_ttl_seconds ?? 0) < 600;

            return (
              <Card key={rt.id} className="flex flex-col justify-between">
                <div>
                  <CardHeader className="pb-4">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <Cpu className="size-4 shrink-0 text-muted-foreground" />
                          <CardTitle className="truncate">{rt.display_name}</CardTitle>
                          <StatusBadge value={rt.status} />
                        </div>
                        <CardDescription className="truncate font-mono text-[11px]">
                          {rt.resource_name} · {rt.accelerator || "CPU"} ·{" "}
                          {rt.shape.replace("SHAPE_", "")}
                          {rt.status === "READY" && rt.estimated_cu_per_hour > 0
                            ? ` · ~${rt.estimated_cu_per_hour.toFixed(2)} CU/h`
                            : ""}
                          {rt.consumed_cu > 0 ? ` · 累计 ${rt.consumed_cu.toFixed(2)} CU` : ""}
                        </CardDescription>
                      </div>

                      <Tooltip>
                        <TooltipTrigger asChild>
                          <div className="shrink-0 text-right">
                            <div className="text-[11px] text-muted-foreground">
                              Token TTL
                            </div>
                            <div
                              className={cn(
                                "font-mono text-xs font-medium tabular-nums",
                                ttlLow ? "text-amber-300" : "text-emerald-400"
                              )}
                            >
                              {formatTtl(rt.token_ttl_seconds)}
                            </div>
                          </div>
                        </TooltipTrigger>
                        <TooltipContent>
                          <p>Jupyter Proxy Token 剩余有效期，到期前会自动续签</p>
                        </TooltipContent>
                      </Tooltip>
                    </div>
                  </CardHeader>

                  <CardContent className="space-y-4">
                    {rt.last_error && (
                      <Alert variant="destructive">
                        <AlertCircle className="size-4" />
                        <AlertDescription>{rt.last_error}</AlertDescription>
                      </Alert>
                    )}

                    {/* Telemetry meters */}
                    <div className="space-y-3 rounded-md border bg-background/60 p-3.5">
                      {m ? (
                        <>
                          {m.gpu_mem_total_mb > 0 && (
                            <ResourceMeter
                              label={`GPU 显存 (${m.gpu_name || rt.accelerator} · ${m.gpu_util_pct.toFixed(0)}% · ${m.gpu_temp_c.toFixed(0)}°C)`}
                              used={m.gpu_mem_used_mb / 1024}
                              total={m.gpu_mem_total_mb / 1024}
                              unit="GB"
                              indicatorClassName="bg-sky-400"
                            />
                          )}
                          <ResourceMeter
                            label={`系统内存 (CPU ${m.cpu_pct.toFixed(0)}%)`}
                            used={m.ram_used_mb / 1024}
                            total={m.ram_total_mb / 1024}
                            unit="GB"
                            indicatorClassName="bg-primary"
                          />
                          <ResourceMeter
                            label="工作区磁盘 (/content)"
                            used={m.disk_used_gb}
                            total={m.disk_total_gb}
                            unit="GB"
                            indicatorClassName="bg-muted-foreground"
                          />
                        </>
                      ) : (
                        <div className="py-2 text-center text-xs text-muted-foreground">
                          尚未采集到资源指标，等待探针上报…
                        </div>
                      )}
                    </div>

                    {/* Expandable Kernels panel */}
                    {isKernelsOpen && (
                      <div className="rounded-md border bg-muted/30 p-3">
                        <div className="mb-2 flex items-center justify-between text-xs">
                          <span className="font-medium text-foreground">
                            活跃 Jupyter Kernels ({kernels?.length ?? 0})
                          </span>
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-6 px-2 text-xs"
                            disabled={isLoadingKernels}
                            onClick={() => loadKernels(rt.id)}
                          >
                            {isLoadingKernels ? "刷新中…" : "刷新"}
                          </Button>
                        </div>
                        {isLoadingKernels && !kernels ? (
                          <Skeleton className="h-8 w-full" />
                        ) : kernelError ? (
                          <div className="flex items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-2.5 py-2 text-xs text-red-300">
                            <span className="truncate">{kernelError}</span>
                            <Button
                              variant="ghost"
                              size="sm"
                              className="h-6 shrink-0 px-2 text-xs text-red-200 hover:bg-destructive/20 hover:text-red-100"
                              onClick={() => loadKernels(rt.id)}
                            >
                              重试
                            </Button>
                          </div>
                        ) : !kernels || kernels.length === 0 ? (
                          <p className="py-2 text-xs text-muted-foreground">
                            当前无活跃 Kernel
                          </p>
                        ) : (
                          <div className="space-y-1.5">
                            {kernels.map((k) => (
                              <div
                                key={k.id}
                                className="flex items-center justify-between gap-2 rounded-md border bg-background px-2.5 py-1.5 text-xs"
                              >
                                <span className="truncate font-mono text-[11px] text-foreground">
                                  {k.name} · {k.id.slice(0, 10)} ({k.execution_state})
                                </span>
                                {canOperate && (
                                  <Button
                                    variant="ghost"
                                    size="sm"
                                    className="h-6 px-2 text-xs text-red-400 hover:text-red-300"
                                    onClick={() =>
                                      setKillKernelTarget({
                                        rtId: rt.id,
                                        rtName: rt.display_name,
                                        kernel: k,
                                      })
                                    }
                                  >
                                    终止释放
                                  </Button>
                                )}
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </CardContent>
                </div>

                <div>
                  <Separator />
                  <CardFooter className="flex flex-wrap items-center justify-between gap-2 pt-3.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Button variant="outline" size="sm" asChild className="h-7 px-2.5">
                        <Link href={`/files?rt=${rt.id}`}>
                          <FolderOpen className="size-3.5" />
                          文件
                        </Link>
                      </Button>
                      {canOperate && (
                        <Button variant="outline" size="sm" asChild className="h-7 px-2.5">
                          <Link href={`/terminal?rt=${rt.id}`}>
                            <Terminal className="size-3.5" />
                            终端
                          </Link>
                        </Button>
                      )}
                      <Button
                        variant="outline"
                        size="sm"
                        className="h-7 px-2.5 tabular-nums"
                        onClick={() => toggleKernels(rt.id)}
                        aria-expanded={isKernelsOpen}
                      >
                        Kernels ({m?.active_kernels ?? 0})
                        {isKernelsOpen ? (
                          <ChevronUp className="size-3" />
                        ) : (
                          <ChevronDown className="size-3" />
                        )}
                      </Button>
                    </div>

                    {canOperate && (
                      <div className="flex items-center gap-1.5">
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Button
                              variant="outline"
                              size="sm"
                              className="h-7 px-2.5"
                              onClick={() => handleRefreshToken(rt)}
                              disabled={busyId === rt.id}
                            >
                              <KeyRound className="size-3.5" />
                              {busyId === rt.id ? "续签中…" : "续签"}
                            </Button>
                          </TooltipTrigger>
                          <TooltipContent>
                            <p>调用 GET /v1beta/runtimes/{"{id}"} 刷新代理 Token</p>
                          </TooltipContent>
                        </Tooltip>
                        <Button
                          variant="outline"
                          size="sm"
                          className="h-7 px-2.5 text-red-400 hover:border-destructive/40 hover:bg-destructive/10 hover:text-red-300"
                          onClick={() => setDeleteRtTarget(rt)}
                        >
                          <Trash2 className="size-3.5" />
                          销毁
                        </Button>
                      </div>
                    )}
                  </CardFooter>
                </div>
              </Card>
            );
          })}
        </div>
      )}

      {/* Create Runtime Dialog */}
      <Dialog
        open={showCreate}
        onOpenChange={(open) => {
          if (creating && !open) return;
          setShowCreate(open);
          if (!open) setModalError("");
        }}
      >
        <DialogContent className="max-w-lg" preventClose={creating}>
          <DialogHeader>
            <DialogTitle>申请新的 Google Colab 运行时</DialogTitle>
            <DialogDescription>
              选择可用硬件规格并向控制面申请分配新节点，过程可能需要数十秒。
            </DialogDescription>
          </DialogHeader>

          {modalError && (
            <Alert variant="destructive">
              <AlertCircle className="size-4" />
              <AlertDescription>{modalError}</AlertDescription>
            </Alert>
          )}

          <form onSubmit={handleCreate} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="rt-display-name">显示名称（可选）</Label>
              <Input
                id="rt-display-name"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="例如：a100-finetune-01"
              />
            </div>

            <div className="space-y-2">
              <Label>硬件规格（来自 runtimespecs.list）</Label>
              <ScrollArea className="h-64 pr-3">
                <RadioGroup
                  value={String(selectedSpecIdx)}
                  onValueChange={(val) => setSelectedSpecIdx(Number(val))}
                  className="py-0.5"
                >
                  {specs.map((sp, idx) => {
                    const id = `spec-${idx}`;
                    const selected = selectedSpecIdx === idx;
                    return (
                      <Label
                        key={`${sp.variant}-${sp.accelerator}-${sp.shape}`}
                        htmlFor={id}
                        className={cn(
                          "flex cursor-pointer items-center justify-between gap-3 rounded-md border p-3 transition-colors duration-150",
                          selected
                            ? "border-primary bg-accent/60"
                            : "border-border bg-background/60 hover:bg-accent/30",
                          !sp.eligible && "cursor-not-allowed opacity-50"
                        )}
                      >
                        <div className="flex items-center gap-3">
                          <RadioGroupItem
                            id={id}
                            value={String(idx)}
                            disabled={!sp.eligible}
                          />
                          <div className="space-y-0.5">
                            <div className="text-xs font-medium text-foreground">
                              {sp.label}
                            </div>
                            <div className="font-mono text-[11px] font-normal text-muted-foreground">
                              {sp.variant} · {sp.accelerator || "CPU"} · {sp.shape}
                            </div>
                          </div>
                        </div>
                        <div className="flex shrink-0 items-center gap-2">
                          <span className="inline-flex items-center gap-1 font-mono text-[11px] tabular-nums text-muted-foreground">
                            <Coins className="size-3" />~
                            {sp.estimated_cu_per_hour.toFixed(2)} CU/h
                          </span>
                          <Badge variant={sp.eligible ? "success" : "secondary"}>
                            {sp.eligible ? "可用" : "需升级订阅"}
                          </Badge>
                        </div>
                      </Label>
                    );
                  })}
                </RadioGroup>
              </ScrollArea>
            </div>

            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setShowCreate(false)}
                disabled={creating}
              >
                取消
              </Button>
              <Button type="submit" size="sm" disabled={creating || !selectedSpec?.eligible}>
                {creating ? "申请并等待就绪中…" : "确认创建"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Confirm Delete Runtime */}
      <ConfirmDialog
        open={!!deleteRtTarget}
        onOpenChange={(open) => {
          if (!open) setDeleteRtTarget(null);
        }}
        title="永久销毁算力运行时？"
        description={
          deleteRtTarget
            ? `确认销毁运行时「${deleteRtTarget.display_name}」？该实例上的 /content 临时文件与运行中进程将被永久清除且无法恢复。`
            : ""
        }
        confirmLabel="确认销毁"
        busy={deletingRt}
        onConfirm={handleConfirmDeleteRt}
      />

      {/* Confirm Kill Kernel */}
      <ConfirmDialog
        open={!!killKernelTarget}
        onOpenChange={(open) => {
          if (!open) setKillKernelTarget(null);
        }}
        title="终止 Jupyter Kernel 并释放显存？"
        description={
          killKernelTarget
            ? `将在节点「${killKernelTarget.rtName}」上强制终止 Kernel ${killKernelTarget.kernel.id.slice(0, 10)}，正在执行的代码会立即中断。`
            : ""
        }
        confirmLabel="确认终止"
        busy={killingKernel}
        onConfirm={handleConfirmKillKernel}
      />
    </div>
  );
}
