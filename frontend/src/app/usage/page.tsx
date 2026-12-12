"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import {
  AlertCircle,
  ArrowUpRight,
  Bell,
  Clock,
  Coins,
  Cpu,
  Flame,
  Info,
  RefreshCw,
  SlidersHorizontal,
  TrendingUp,
} from "lucide-react";
import { toast } from "sonner";
import {
  api,
  formatActiveSeconds,
  formatCcuSource,
  formatComputeUnits,
  formatDurationHours,
  formatTier,
} from "@/lib/api";
import type {
  AlertRule,
  ComputeUnitConfigUpdate,
  ComputeUnitsHistory,
  ComputeUnitsOverview,
} from "@/lib/types";
import { cn } from "@/lib/utils";
import { useConsoleEvents } from "@/components/AppShell";
import { useAuth } from "@/components/AuthProvider";
import {
  ComputeUnitBucketChart,
  ComputeUnitTrendChart,
} from "@/components/ComputeUnitCharts";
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
import { ScrollArea } from "@/components/ui/scroll-area";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

const WINDOW_OPTIONS: Array<{ hours: number; label: string }> = [
  { hours: 6, label: "近 6 小时" },
  { hours: 24, label: "近 24 小时" },
  { hours: 168, label: "近 7 天" },
  { hours: 720, label: "近 30 天" },
];

const CCU_RULE_TYPES = new Set([
  "CCU_BALANCE_LOW",
  "CCU_BURN_RATE_HIGH",
  "CCU_DAILY_USAGE_HIGH",
]);

const CCU_RULE_LABELS: Record<string, { label: string; unit: string }> = {
  CCU_BALANCE_LOW: { label: "余额低于阈值", unit: "CU" },
  CCU_BURN_RATE_HIGH: { label: "消耗速率超阈值", unit: "CU/h" },
  CCU_DAILY_USAGE_HIGH: { label: "24h 用量超阈值", unit: "CU" },
};

export default function ComputeUnitsPage() {
  const { hasRole } = useAuth();
  const { subscribeEvents } = useConsoleEvents();
  const canOperate = hasRole("operator");
  const isAdmin = hasRole("admin");
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const [overview, setOverview] = useState<ComputeUnitsOverview | null>(null);
  const [history, setHistory] = useState<ComputeUnitsHistory | null>(null);
  const [ccuRules, setCcuRules] = useState<AlertRule[]>([]);
  const [hours, setHours] = useState<number>(24);
  const [rtFilter, setRtFilter] = useState<"all" | "active" | "ended">("all");
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [sampling, setSampling] = useState(false);
  const [error, setError] = useState("");

  // Config dialog state (admin)
  const [showConfig, setShowConfig] = useState(false);
  const [pollInterval, setPollInterval] = useState("60");
  const [dailyBudget, setDailyBudget] = useState("");
  const [monthlyBudget, setMonthlyBudget] = useState("");
  const [manualBalance, setManualBalance] = useState("");
  const [clearManualBalance, setClearManualBalance] = useState(false);
  const [unitPrice, setUnitPrice] = useState("0.10");
  const [customRateInputs, setCustomRateInputs] = useState<Record<string, string>>({});
  const [showCustomRates, setShowCustomRates] = useState(false);
  const [configError, setConfigError] = useState("");
  const [savingConfig, setSavingConfig] = useState(false);

  const loadAll = useCallback(
    async (manual = false) => {
      if (manual) setRefreshing(true);
      try {
        const [ov, hist, rules] = await Promise.all([
          api.getComputeUnitsOverview(),
          api.getComputeUnitsHistory(hours, hours > 168 ? 1000 : 360),
          api.listAlertRules(),
        ]);
        setOverview(ov);
        setHistory(hist);
        setCcuRules(rules.filter((r) => CCU_RULE_TYPES.has(r.rule_type)));
        setError("");
      } catch (e) {
        setError(e instanceof Error ? e.message : "加载计算点数用量数据失败");
      } finally {
        setLoading(false);
        if (manual) setRefreshing(false);
      }
    },
    [hours]
  );

  useEffect(() => {
    loadAll();
    const timer = setInterval(() => loadAll(), 15000);
    const scheduleReload = () => {
      if (debounceRef.current) return;
      debounceRef.current = setTimeout(() => {
        debounceRef.current = null;
        loadAll();
      }, 800);
    };
    const unsubscribe = subscribeEvents(
      [
        "compute_units_updated",
        "runtime_updated",
        "runtime_deleted",
        "runtime_lost",
        "runtime_reset",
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

  const handleSampleNow = async () => {
    setSampling(true);
    try {
      const ov = await api.sampleComputeUnits();
      setOverview(ov);
      const hist = await api.getComputeUnitsHistory(hours, hours > 168 ? 1000 : 360);
      setHistory(hist);
      toast.success("已完成一次计算点数实时采样");
    } catch (e) {
      const msg = e instanceof Error ? e.message : "采样失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setSampling(false);
    }
  };

  const openConfigDialog = () => {
    if (!overview) return;
    const cfg = overview.config;
    setPollInterval(String(cfg.poll_interval_seconds));
    setDailyBudget(cfg.daily_budget_cu !== null ? String(cfg.daily_budget_cu) : "");
    setMonthlyBudget(cfg.monthly_budget_cu !== null ? String(cfg.monthly_budget_cu) : "");
    setManualBalance("");
    setClearManualBalance(false);
    setUnitPrice(String(cfg.unit_price_usd));
    const rateMap: Record<string, string> = {};
    for (const item of overview.rate_catalog) {
      if (cfg.custom_rates[item.rate_key] !== undefined) {
        rateMap[item.rate_key] = String(cfg.custom_rates[item.rate_key]);
      } else {
        rateMap[item.rate_key] = "";
      }
    }
    setCustomRateInputs(rateMap);
    setShowCustomRates(Object.keys(cfg.custom_rates).length > 0);
    setConfigError("");
    setShowConfig(true);
  };

  const handleSaveConfig = async (e: React.FormEvent) => {
    e.preventDefault();
    setConfigError("");

    const parsedPoll = Number(pollInterval);
    if (!Number.isFinite(parsedPoll) || parsedPoll < 15 || parsedPoll > 3600) {
      setConfigError("采样间隔必须在 15 至 3600 秒之间");
      return;
    }
    const parsedPrice = Number(unitPrice);
    if (!Number.isFinite(parsedPrice) || parsedPrice <= 0 || parsedPrice > 100) {
      setConfigError("点数单价必须大于 0 且不超过 100 USD");
      return;
    }

    const parseOptionalPositive = (raw: string, label: string): number | null | "ERR" => {
      const t = raw.trim();
      if (!t) return null;
      const n = Number(t);
      if (!Number.isFinite(n) || n <= 0) {
        setConfigError(`${label}必须大于 0（留空可清除预算）`);
        return "ERR";
      }
      return n;
    };

    const parseOptionalNonNeg = (raw: string, label: string): number | null | "ERR" => {
      const t = raw.trim();
      if (!t) return null;
      const n = Number(t);
      if (!Number.isFinite(n) || n < 0) {
        setConfigError(`${label}必须为非负数字`);
        return "ERR";
      }
      return n;
    };

    const parsedDaily = parseOptionalPositive(dailyBudget, "每日预算");
    if (parsedDaily === "ERR") return;
    const parsedMonthly = parseOptionalPositive(monthlyBudget, "每月预算");
    if (parsedMonthly === "ERR") return;
    const parsedManual = parseOptionalNonNeg(manualBalance, "校准余额");
    if (parsedManual === "ERR") return;

    // Preserve any API-configured custom rates outside rate_catalog so saving dialog never deletes them
    const catalogKeys = new Set((overview?.rate_catalog ?? []).map((item) => item.rate_key));
    const customRates: Record<string, number> = {};
    for (const [k, v] of Object.entries(overview?.config.custom_rates ?? {})) {
      if (!catalogKeys.has(k)) {
        customRates[k] = v;
      }
    }
    for (const [k, raw] of Object.entries(customRateInputs)) {
      const t = raw.trim();
      if (!t) continue;
      const n = Number(t);
      if (!Number.isFinite(n) || n < 0 || n > 1000) {
        setConfigError(`自定义速率 ${k} 必须为 0 至 1000 之间的数字`);
        return;
      }
      customRates[k] = n;
    }

    const payload: ComputeUnitConfigUpdate = {
      poll_interval_seconds: Math.round(parsedPoll),
      daily_budget_cu: parsedDaily,
      monthly_budget_cu: parsedMonthly,
      unit_price_usd: parsedPrice,
      custom_rates: customRates,
    };
    if (manualBalance.trim() !== "") {
      payload.manual_balance_cu = parsedManual;
    } else if (clearManualBalance) {
      payload.manual_balance_cu = null;
    }

    setSavingConfig(true);
    try {
      await api.updateComputeUnitsConfig(payload);
      toast.success("计算点数监测配置已更新");
      setShowConfig(false);
      await loadAll();
    } catch (err) {
      setConfigError(err instanceof Error ? err.message : "保存配置失败");
    } finally {
      setSavingConfig(false);
    }
  };

  const filteredRuntimes = useMemo(() => {
    const list = overview?.runtime_breakdown ?? [];
    if (rtFilter === "active") return list.filter((r) => r.status === "READY");
    if (rtFilter === "ended") return list.filter((r) => r.status !== "READY");
    return list;
  }, [overview, rtFilter]);

  const sourceInfo = formatCcuSource(overview?.source ?? "estimated");
  const isLowBalance = overview?.balance !== null && overview?.balance !== undefined && overview.balance <= 20;
  const isLowRunway =
    overview?.estimated_remaining_hours !== null &&
    overview?.estimated_remaining_hours !== undefined &&
    overview.estimated_remaining_hours < 12;

  return (
    <div className="space-y-6">
      <PageHeader
        title="计算点数用量监测"
        description={
          <span className="inline-flex flex-wrap items-center gap-2">
            <span>
              实时追踪 Google Colab 计算点数（CU）余额、消耗速率、预计续航与各算力节点用量分摊
            </span>
            {overview && (
              <Badge variant={sourceInfo.variant} className="text-[11px]">
                {sourceInfo.label}
              </Badge>
            )}
            {overview?.last_sampled_at && (
              <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                更新于 {new Date(overview.last_sampled_at).toLocaleTimeString()}
              </span>
            )}
          </span>
        }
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
            {canOperate && (
              <Button
                variant="outline"
                size="sm"
                onClick={handleSampleNow}
                disabled={sampling}
              >
                <Coins className="size-3.5" />
                {sampling ? "采样中…" : "立即采样"}
              </Button>
            )}
            {isAdmin && (
              <Button size="sm" onClick={openConfigDialog} disabled={!overview}>
                <SlidersHorizontal className="size-3.5" />
                预算与校准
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

      {overview?.api_error && (
        <Alert>
          <Info className="size-4" />
          <AlertDescription className="flex flex-wrap items-center justify-between gap-3 text-xs">
            <div className="min-w-0 space-y-0.5">
              <div className="font-medium text-foreground">
                当前已自动切换为本地硬件规格速率估算
              </div>
              <div className="break-words text-muted-foreground">
                {overview.api_error}
              </div>
            </div>
            {isAdmin && (
              <Button
                variant="outline"
                size="sm"
                className="h-7 shrink-0 px-2.5 text-xs"
                onClick={openConfigDialog}
              >
                手动校准余额
              </Button>
            )}
          </AlertDescription>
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
                <Skeleton className="h-7 w-24" />
                <Skeleton className="h-3 w-32" />
              </CardContent>
            </Card>
          ))
        ) : (
          <>
            <Card className={cn(isLowBalance && "border-amber-500/40")}>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  剩余计算点数
                </CardTitle>
                <Coins
                  className={cn(
                    "size-4",
                    isLowBalance ? "text-amber-400" : "text-muted-foreground"
                  )}
                />
              </CardHeader>
              <CardContent>
                <div className="flex items-baseline gap-2">
                  <span
                    className={cn(
                      "font-mono text-2xl font-semibold tabular-nums",
                      isLowBalance && "text-amber-300"
                    )}
                  >
                    {overview?.balance !== null && overview?.balance !== undefined
                      ? `${formatComputeUnits(overview.balance, 2)}`
                      : "未校准"}
                  </span>
                  {overview?.balance !== null && overview?.balance !== undefined && (
                    <span className="text-xs text-muted-foreground">CU</span>
                  )}
                </div>
                <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                  <Badge variant="outline" className="px-1.5 py-0 text-[10px]">
                    {formatTier(overview?.subscription_tier ?? "SUBSCRIPTION_TIER_FREE")}
                  </Badge>
                  {overview?.free_quota_remaining !== null &&
                    overview?.free_quota_remaining !== undefined && (
                      <span className="font-mono text-[11px] tabular-nums">
                        免费额度 {overview.free_quota_remaining.toFixed(0)}
                      </span>
                    )}
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  当前消耗速率
                </CardTitle>
                <Flame className="size-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="flex items-baseline gap-1.5">
                  <span className="font-mono text-2xl font-semibold tabular-nums">
                    {formatComputeUnits(overview?.consumption_rate_hourly ?? 0, 2)}
                  </span>
                  <span className="text-xs text-muted-foreground">CU/h</span>
                </div>
                <p className="mt-1.5 text-xs tabular-nums text-muted-foreground">
                  {overview?.active_assignments ?? 0} 个活跃实例 · 约 $
                  {(
                    (overview?.consumption_rate_hourly ?? 0) *
                    (overview?.unit_price_usd ?? 0.1)
                  ).toFixed(2)}
                  /h
                </p>
              </CardContent>
            </Card>

            <Card className={cn(isLowRunway && "border-amber-500/40")}>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  预计剩余可用时长
                </CardTitle>
                <Clock
                  className={cn(
                    "size-4",
                    isLowRunway ? "text-amber-400" : "text-muted-foreground"
                  )}
                />
              </CardHeader>
              <CardContent>
                <div
                  className={cn(
                    "text-xl font-semibold tabular-nums",
                    isLowRunway && "text-amber-300"
                  )}
                >
                  {(overview?.consumption_rate_hourly ?? 0) <= 0
                    ? "当前无消耗"
                    : overview?.estimated_remaining_hours !== null &&
                      overview?.estimated_remaining_hours !== undefined
                    ? formatDurationHours(overview.estimated_remaining_hours)
                    : "需校准余额"}
                </div>
                <p className="mt-1.5 text-xs text-muted-foreground">
                  按当前总消耗速率静态推算
                </p>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  近 24h 累计消耗
                </CardTitle>
                <TrendingUp className="size-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="flex items-baseline gap-2">
                  <span className="font-mono text-2xl font-semibold tabular-nums">
                    {formatComputeUnits(overview?.consumed_24h ?? 0, 2)}
                  </span>
                  <span className="text-xs text-muted-foreground">CU</span>
                  <span className="font-mono text-xs tabular-nums text-muted-foreground">
                    (≈ ${(overview?.estimated_cost_24h_usd ?? 0).toFixed(2)})
                  </span>
                </div>
                <p className="mt-1.5 font-mono text-[11px] tabular-nums text-muted-foreground">
                  1h: {formatComputeUnits(overview?.consumed_1h ?? 0, 2)} · 7d:{" "}
                  {formatComputeUnits(overview?.consumed_7d ?? 0, 2)} · 30d:{" "}
                  {formatComputeUnits(overview?.consumed_30d ?? 0, 2)}
                </p>
              </CardContent>
            </Card>
          </>
        )}
      </div>

      {/* Budget Progress Strip (when daily or monthly budget configured) */}
      {!loading &&
        overview &&
        (overview.daily_budget_cu !== null || overview.monthly_budget_cu !== null) && (
          <Card>
            <CardContent className="grid grid-cols-1 gap-4 p-4 md:grid-cols-2">
              {overview.daily_budget_cu !== null && (
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-medium text-foreground">24 小时预算进度</span>
                    <span className="font-mono tabular-nums text-muted-foreground">
                      {overview.consumed_24h.toFixed(2)} / {overview.daily_budget_cu.toFixed(1)} CU (
                      {(overview.daily_budget_used_pct ?? 0).toFixed(1)}%)
                    </span>
                  </div>
                  <Progress
                    value={Math.min(100, overview.daily_budget_used_pct ?? 0)}
                    indicatorClassName={cn(
                      (overview.daily_budget_used_pct ?? 0) >= 90
                        ? "bg-red-500"
                        : (overview.daily_budget_used_pct ?? 0) >= 70
                        ? "bg-amber-400"
                        : "bg-emerald-400"
                    )}
                  />
                </div>
              )}
              {overview.monthly_budget_cu !== null && (
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-medium text-foreground">30 天月度预算进度</span>
                    <span className="font-mono tabular-nums text-muted-foreground">
                      {overview.consumed_30d.toFixed(2)} / {overview.monthly_budget_cu.toFixed(1)} CU (
                      {(overview.monthly_budget_used_pct ?? 0).toFixed(1)}%)
                    </span>
                  </div>
                  <Progress
                    value={Math.min(100, overview.monthly_budget_used_pct ?? 0)}
                    indicatorClassName={cn(
                      (overview.monthly_budget_used_pct ?? 0) >= 90
                        ? "bg-red-500"
                        : (overview.monthly_budget_used_pct ?? 0) >= 70
                        ? "bg-amber-400"
                        : "bg-sky-400"
                    )}
                  />
                </div>
              )}
            </CardContent>
          </Card>
        )}

      {/* Time-Series Charts */}
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-foreground">用量趋势与分时段分布</h2>
          <div className="inline-flex items-center rounded-md border bg-muted/40 p-0.5">
            {WINDOW_OPTIONS.map((opt) => (
              <Button
                key={opt.hours}
                type="button"
                variant={hours === opt.hours ? "secondary" : "ghost"}
                size="sm"
                className="h-7 px-2.5 text-xs"
                onClick={() => setHours(opt.hours)}
              >
                {opt.label}
              </Button>
            ))}
          </div>
        </div>

        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          <Card>
            <CardHeader>
              <CardTitle>点数余额与实时速率走势</CardTitle>
              <CardDescription>
                切换查看账户剩余计算点数变化曲线或每小时消耗速率波动
              </CardDescription>
            </CardHeader>
            <CardContent>
              {loading ? (
                <Skeleton className="h-[260px] w-full" />
              ) : (
                <ComputeUnitTrendChart
                  samples={history?.samples ?? []}
                  hours={hours}
                  height={240}
                />
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>分时段消耗柱状图</CardTitle>
              <CardDescription>
                按时间窗口聚合展示每个小时/每日消耗的计算点数与估算费用
              </CardDescription>
            </CardHeader>
            <CardContent>
              {loading ? (
                <Skeleton className="h-[260px] w-full" />
              ) : (
                <ComputeUnitBucketChart
                  buckets={history?.buckets ?? []}
                  hours={hours}
                  unitPriceUsd={overview?.unit_price_usd ?? 0.1}
                  height={240}
                />
              )}
            </CardContent>
          </Card>
        </div>
      </div>

      {/* Per-Runtime Usage Attribution Table */}
      <Card>
        <CardHeader className="flex flex-col gap-3 border-b sm:flex-row sm:items-center sm:justify-between">
          <div className="space-y-1">
            <CardTitle>各算力节点点数消耗明细</CardTitle>
            <CardDescription>
              按运行时实例追踪实时消耗速率、运行时长与累计计算点数分摊
            </CardDescription>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex items-center rounded-md border bg-muted/40 p-0.5">
              {(
                [
                  { id: "all", label: "全部" },
                  { id: "active", label: "活跃中" },
                  { id: "ended", label: "已释放" },
                ] as const
              ).map((tab) => (
                <Button
                  key={tab.id}
                  type="button"
                  variant={rtFilter === tab.id ? "secondary" : "ghost"}
                  size="sm"
                  className="h-7 px-2.5 text-xs"
                  onClick={() => setRtFilter(tab.id)}
                >
                  {tab.label}
                </Button>
              ))}
            </div>
            <Button variant="ghost" size="sm" asChild>
              <Link href="/runtimes">
                管理算力池
                <ArrowUpRight className="size-3.5" />
              </Link>
            </Button>
          </div>
        </CardHeader>
        <CardContent className="p-0">
          {loading ? (
            <div className="space-y-3 p-5">
              {Array.from({ length: 3 }).map((_, i) => (
                <Skeleton key={i} className="h-10 w-full" />
              ))}
            </div>
          ) : filteredRuntimes.length === 0 ? (
            <div className="p-5">
              <EmptyState
                compact
                icon={<Cpu className="size-4" />}
                title="暂无节点点数消耗记录"
                description="申请并运行 Google Colab 实例后，系统会自动按硬件规格和实时采集结果累计分摊消耗。"
              />
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow className="hover:bg-transparent">
                  <TableHead className="pl-5">运行时节点</TableHead>
                  <TableHead>硬件规格</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right">当前速率</TableHead>
                  <TableHead className="text-right">累计运行</TableHead>
                  <TableHead className="text-right">累计消耗</TableHead>
                  <TableHead className="w-[150px]">占比</TableHead>
                  <TableHead className="pr-5 text-right">估算费用</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filteredRuntimes.map((rt) => (
                  <TableRow key={rt.runtime_id}>
                    <TableCell className="pl-5">
                      <div className="font-medium text-foreground">{rt.display_name}</div>
                      <div className="font-mono text-[11px] text-muted-foreground">
                        {rt.resource_name}
                      </div>
                    </TableCell>
                    <TableCell className="font-mono text-xs text-muted-foreground">
                      {rt.accelerator || "CPU"} · {rt.shape.replace("SHAPE_", "")}
                    </TableCell>
                    <TableCell>
                      <StatusBadge value={rt.status} />
                    </TableCell>
                    <TableCell className="text-right font-mono tabular-nums">
                      {rt.status === "READY"
                        ? `${rt.estimated_rate_hourly.toFixed(2)} CU/h`
                        : "0.00 CU/h"}
                    </TableCell>
                    <TableCell className="text-right font-mono tabular-nums text-muted-foreground">
                      {formatActiveSeconds(rt.active_seconds)}
                    </TableCell>
                    <TableCell className="text-right font-mono font-medium tabular-nums text-foreground">
                      {rt.total_consumed_cu.toFixed(3)} CU
                    </TableCell>
                    <TableCell>
                      <div className="flex items-center gap-2">
                        <Progress value={Math.min(100, rt.share_pct)} className="h-1.5" />
                        <span className="w-10 shrink-0 text-right font-mono text-[11px] tabular-nums text-muted-foreground">
                          {rt.share_pct.toFixed(0)}%
                        </span>
                      </div>
                    </TableCell>
                    <TableCell className="pr-5 text-right font-mono tabular-nums text-muted-foreground">
                      ${rt.estimated_cost_usd.toFixed(2)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      {/* Bottom Grid: Hardware Rate Reference + Alert Rules */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader className="flex flex-row items-center justify-between space-y-0 border-b">
            <div className="space-y-1">
              <CardTitle>硬件规格速率参考与账号权限</CardTitle>
              <CardDescription>
                参考 Google Colab 各加速器常见消耗速率（管理员可在「预算与校准」中自定义覆写）
              </CardDescription>
            </div>
            {isAdmin && (
              <Button variant="ghost" size="sm" onClick={openConfigDialog}>
                自定义速率
              </Button>
            )}
          </CardHeader>
          <CardContent className="p-0">
            {loading ? (
              <div className="space-y-2.5 p-5">
                {Array.from({ length: 4 }).map((_, i) => (
                  <Skeleton key={i} className="h-9 w-full" />
                ))}
              </div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow className="hover:bg-transparent">
                    <TableHead className="pl-5">硬件规格</TableHead>
                    <TableHead className="text-right">消耗速率</TableHead>
                    <TableHead className="text-right">估算费用/小时</TableHead>
                    <TableHead className="pr-5 text-right">账号可用性</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {(overview?.rate_catalog ?? []).map((item) => (
                    <TableRow key={item.rate_key}>
                      <TableCell className="pl-5">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-xs font-medium text-foreground">
                            {item.label}
                          </span>
                          {item.is_overridden && (
                            <Badge variant="info" className="px-1.5 py-0 text-[10px]">
                              自定义
                            </Badge>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs tabular-nums text-foreground">
                        {item.effective_cu_per_hour.toFixed(2)} CU/h
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs tabular-nums text-muted-foreground">
                        ${item.estimated_usd_per_hour.toFixed(2)}/h
                      </TableCell>
                      <TableCell className="pr-5 text-right">
                        {item.eligible === true ? (
                          <Badge variant="success" className="text-[10px]">
                            可用
                          </Badge>
                        ) : item.eligible === false ? (
                          <Badge variant="secondary" className="text-[10px]">
                            受限
                          </Badge>
                        ) : (
                          <span className="font-mono text-xs text-muted-foreground">—</span>
                        )}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>

        <Card className="flex flex-col">
          <CardHeader className="flex flex-row items-center justify-between space-y-0 border-b">
            <div className="space-y-1">
              <CardTitle>点数预警规则</CardTitle>
              <CardDescription>低余额、高速率与日用量超限自动通知</CardDescription>
            </div>
            <Button variant="ghost" size="sm" asChild>
              <Link href="/settings?tab=alerts">
                管理
                <ArrowUpRight className="size-3.5" />
              </Link>
            </Button>
          </CardHeader>
          <CardContent className="flex-1 pt-4">
            {loading ? (
              <div className="space-y-2.5">
                <Skeleton className="h-14 w-full" />
                <Skeleton className="h-14 w-full" />
              </div>
            ) : ccuRules.length === 0 ? (
              <EmptyState
                compact
                icon={<Bell className="size-4" />}
                title="尚未配置点数告警规则"
                description="可在「告警与接入」中配置低余额、高消耗速率或 24h 用量告警并接入飞书/钉钉 Webhook。"
                action={
                  <Button size="sm" variant="outline" asChild>
                    <Link href="/settings?tab=alerts">前往配置规则</Link>
                  </Button>
                }
              />
            ) : (
              <div className="space-y-2.5">
                {ccuRules.map((rule) => {
                  const meta = CCU_RULE_LABELS[rule.rule_type] ?? {
                    label: rule.rule_type,
                    unit: "CU",
                  };
                  return (
                    <div
                      key={rule.id}
                      className="rounded-md border bg-background/60 p-3 text-xs"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-medium text-foreground">
                          {rule.name}
                        </span>
                        <Badge
                          variant={rule.enabled ? "success" : "secondary"}
                          className="shrink-0 text-[10px]"
                        >
                          {rule.enabled ? "已启用" : "已停用"}
                        </Badge>
                      </div>
                      <div className="mt-1 font-mono text-[11px] tabular-nums text-muted-foreground">
                        {meta.label} · 阈值 {rule.threshold} {meta.unit}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Budget & Calibration Dialog (Admin) */}
      <Dialog
        open={showConfig}
        onOpenChange={(open) => {
          if (savingConfig && !open) return;
          setShowConfig(open);
          if (!open) setConfigError("");
        }}
      >
        <DialogContent className="max-w-lg" preventClose={savingConfig}>
          <DialogHeader>
            <DialogTitle>计算点数监测与预算配置</DialogTitle>
            <DialogDescription>
              配置采样频率、每日/月度预算上限、余额校准值与单价参考（当前模式：
              <span className="font-mono uppercase">{overview?.mode}</span>）。
            </DialogDescription>
          </DialogHeader>

          {configError && (
            <Alert variant="destructive">
              <AlertCircle className="size-4" />
              <AlertDescription>{configError}</AlertDescription>
            </Alert>
          )}

          <form onSubmit={handleSaveConfig} className="space-y-4">
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label htmlFor="ccu-poll">后台采样间隔（秒）</Label>
                <Input
                  id="ccu-poll"
                  type="number"
                  min={15}
                  max={3600}
                  value={pollInterval}
                  onChange={(e) => setPollInterval(e.target.value)}
                  className="font-mono tabular-nums"
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="ccu-price">参考单价（USD / CU）</Label>
                <Input
                  id="ccu-price"
                  type="number"
                  step="0.01"
                  min="0.01"
                  max="100"
                  value={unitPrice}
                  onChange={(e) => setUnitPrice(e.target.value)}
                  className="font-mono tabular-nums"
                />
              </div>
            </div>

            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label htmlFor="ccu-daily-budget">24 小时预算上限（CU，留空清除）</Label>
                <Input
                  id="ccu-daily-budget"
                  type="number"
                  step="0.1"
                  min="0.1"
                  placeholder="例如：50"
                  value={dailyBudget}
                  onChange={(e) => setDailyBudget(e.target.value)}
                  className="font-mono tabular-nums"
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="ccu-monthly-budget">30 天月度预算（CU，留空清除）</Label>
                <Input
                  id="ccu-monthly-budget"
                  type="number"
                  step="0.1"
                  min="0.1"
                  placeholder="例如：500"
                  value={monthlyBudget}
                  onChange={(e) => setMonthlyBudget(e.target.value)}
                  className="font-mono tabular-nums"
                />
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Label htmlFor="ccu-manual-balance">
                  {overview?.mode === "mock"
                    ? "Sandbox 模拟剩余点数（CU，留空保持当前余额不变）"
                    : "手动校准剩余点数（CU，留空保持现有校准不变）"}
                </Label>
                {overview?.mode === "live" && overview.config.manual_balance_cu !== null && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-6 px-2 text-xs text-muted-foreground"
                    onClick={() => {
                      setClearManualBalance((prev) => !prev);
                      setManualBalance("");
                    }}
                  >
                    {clearManualBalance ? "已标记清除（点击撤销）" : "清除校准基准"}
                  </Button>
                )}
              </div>
              <Input
                id="ccu-manual-balance"
                type="number"
                step="0.01"
                min="0"
                disabled={clearManualBalance}
                placeholder={
                  clearManualBalance
                    ? "保存后将清除手动校准余额"
                    : overview?.mode === "mock"
                    ? overview.balance !== null
                      ? `当前 ${overview.balance.toFixed(2)} CU（输入新值以模拟充值或低余额测试）`
                      : "例如：500"
                    : overview?.config.manual_balance_cu !== null &&
                      overview?.config.manual_balance_cu !== undefined
                    ? `上次校准 ${overview.config.manual_balance_cu} CU（输入新值以重新校准）`
                    : "留空则优先使用 Live API"
                }
                value={manualBalance}
                onChange={(e) => {
                  setClearManualBalance(false);
                  setManualBalance(e.target.value);
                }}
                className="font-mono tabular-nums"
              />
            </div>

            <div className="space-y-2 rounded-md border bg-muted/20 p-3">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium text-foreground">
                  高级：自定义硬件规格消耗速率（CU/h）
                </span>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-6 px-2 text-xs"
                  onClick={() => setShowCustomRates((v) => !v)}
                >
                  {showCustomRates ? "收起" : "展开编辑"}
                </Button>
              </div>
              {showCustomRates && (
                <ScrollArea className="h-44 pr-2">
                  <div className="space-y-2 pt-1">
                    {(overview?.rate_catalog ?? []).map((item) => (
                      <div
                        key={item.rate_key}
                        className="flex items-center justify-between gap-3 text-xs"
                      >
                        <div className="min-w-0">
                          <div className="truncate text-foreground">{item.label}</div>
                          <div className="font-mono text-[10px] text-muted-foreground">
                            默认 {item.default_cu_per_hour.toFixed(2)} CU/h
                          </div>
                        </div>
                        <Input
                          type="number"
                          step="0.01"
                          min="0"
                          max="1000"
                          placeholder={item.default_cu_per_hour.toFixed(2)}
                          value={customRateInputs[item.rate_key] ?? ""}
                          onChange={(e) =>
                            setCustomRateInputs((prev) => ({
                              ...prev,
                              [item.rate_key]: e.target.value,
                            }))
                          }
                          className="h-7 w-24 shrink-0 font-mono text-xs tabular-nums"
                        />
                      </div>
                    ))}
                  </div>
                </ScrollArea>
              )}
            </div>

            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setShowConfig(false)}
                disabled={savingConfig}
              >
                取消
              </Button>
              <Button type="submit" size="sm" disabled={savingConfig}>
                {savingConfig ? "保存中…" : "保存配置"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
