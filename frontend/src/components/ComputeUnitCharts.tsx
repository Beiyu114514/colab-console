"use client";

import React, { useMemo, useState } from "react";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { BarChart3, TrendingDown } from "lucide-react";
import type { ComputeUnitBucket, ComputeUnitSample } from "@/lib/types";
import { cn } from "@/lib/utils";
import { EmptyState } from "@/components/EmptyState";
import { Button } from "@/components/ui/button";

function formatAxisTime(iso: string, hours: number): string {
  const d = new Date(iso);
  if (hours > 48) {
    return `${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${String(
      d.getHours()
    ).padStart(2, "0")}:00`;
  }
  return d.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatBucketTooltipLabel(bucket: ComputeUnitBucket, hours: number): string {
  const d = new Date(bucket.bucket_start);
  if (Number.isNaN(d.getTime())) {
    return bucket.label;
  }
  if (hours > 72) {
    return d.toLocaleDateString();
  }
  return `${d.toLocaleDateString()} ${bucket.label}`;
}

export function ComputeUnitTrendChart({
  samples,
  hours,
  height = 240,
}: {
  samples: ComputeUnitSample[];
  hours: number;
  height?: number;
}) {
  const hasBalance = useMemo(
    () => samples.some((s) => s.balance !== null && s.balance !== undefined),
    [samples]
  );
  const [metric, setMetric] = useState<"balance" | "rate">(hasBalance ? "balance" : "rate");
  const activeMetric = metric === "balance" && !hasBalance ? "rate" : metric;

  const rows = useMemo(
    () =>
      samples.map((s) => ({
        time: formatAxisTime(s.ts, hours),
        fullTime: new Date(s.ts).toLocaleString(),
        balance: s.balance !== null ? Number(s.balance.toFixed(2)) : null,
        rate: Number(s.consumption_rate_hourly.toFixed(2)),
        estimatedRate: Number(s.estimated_rate_hourly.toFixed(2)),
        assignments: s.active_assignments,
      })),
    [samples, hours]
  );

  if (rows.length === 0) {
    return (
      <EmptyState
        compact
        icon={<TrendingDown className="size-4" />}
        title="暂无点数走势采样数据"
        description="等待下一轮后台采集，或点击右上角「立即采样」写入首条记录。"
        className="min-h-[240px]"
      />
    );
  }

  const latest = rows[rows.length - 1];
  const maxRate = rows.reduce((acc, r) => Math.max(acc, r.rate, r.estimatedRate), 0);

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-4 text-xs">
          {activeMetric === "balance" ? (
            <span className="inline-flex items-center gap-1.5 text-muted-foreground">
              <span
                aria-hidden="true"
                className="size-2 rounded-full"
                style={{ backgroundColor: "hsl(var(--chart-3))" }}
              />
              当前余额
              <span className="font-mono font-medium tabular-nums text-foreground">
                {latest.balance !== null ? `${latest.balance.toFixed(2)} CU` : "—"}
              </span>
            </span>
          ) : (
            <>
              <span className="inline-flex items-center gap-1.5 text-muted-foreground">
                <span
                  aria-hidden="true"
                  className="size-2 rounded-full"
                  style={{ backgroundColor: "hsl(var(--chart-4))" }}
                />
                当前消耗速率
                <span className="font-mono font-medium tabular-nums text-foreground">
                  {latest.rate.toFixed(2)} CU/h
                </span>
              </span>
              <span className="inline-flex items-center gap-1.5 text-muted-foreground">
                <span
                  aria-hidden="true"
                  className="size-2 rounded-full"
                  style={{ backgroundColor: "hsl(var(--chart-1))" }}
                />
                峰值速率
                <span className="font-mono font-medium tabular-nums text-foreground">
                  {maxRate.toFixed(2)} CU/h
                </span>
              </span>
            </>
          )}
        </div>

        <div className="inline-flex items-center rounded-md border bg-muted/40 p-0.5">
          <Button
            type="button"
            variant={activeMetric === "balance" ? "secondary" : "ghost"}
            size="sm"
            className={cn("h-6 px-2.5 text-xs", !hasBalance && "opacity-50")}
            disabled={!hasBalance}
            onClick={() => setMetric("balance")}
          >
            余额走势
          </Button>
          <Button
            type="button"
            variant={activeMetric === "rate" ? "secondary" : "ghost"}
            size="sm"
            className="h-6 px-2.5 text-xs"
            onClick={() => setMetric("rate")}
          >
            消耗速率
          </Button>
        </div>
      </div>

      <div style={{ width: "100%", height }}>
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart data={rows} margin={{ top: 8, right: 12, left: -12, bottom: 0 }}>
            <CartesianGrid
              strokeDasharray="3 3"
              vertical={false}
              stroke="hsl(var(--border))"
            />
            <XAxis
              dataKey="time"
              tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 11 }}
              axisLine={{ stroke: "hsl(var(--border))" }}
              tickLine={false}
              minTickGap={24}
            />
            <YAxis
              domain={activeMetric === "balance" ? ["auto", "auto"] : [0, "auto"]}
              tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 11 }}
              axisLine={false}
              tickLine={false}
              width={52}
            />
            <Tooltip
              contentStyle={{
                backgroundColor: "hsl(var(--popover))",
                borderColor: "hsl(var(--border))",
                borderRadius: "var(--radius)",
                color: "hsl(var(--popover-foreground))",
                fontSize: "12px",
              }}
              labelStyle={{
                color: "hsl(var(--muted-foreground))",
                marginBottom: "4px",
              }}
              labelFormatter={(_label, payload) =>
                payload?.[0]?.payload?.fullTime || String(_label)
              }
              formatter={(value, name) => {
                const num = typeof value === "number" ? value.toFixed(2) : String(value ?? "—");
                if (name === "剩余点数") return [`${num} CU`, name];
                return [`${num} CU/h`, name];
              }}
            />
            {activeMetric === "balance" ? (
              <Area
                type="monotone"
                dataKey="balance"
                name="剩余点数"
                stroke="hsl(var(--chart-3))"
                strokeWidth={2}
                fill="hsl(var(--chart-3))"
                fillOpacity={0.14}
                connectNulls
                isAnimationActive={false}
              />
            ) : (
              <>
                <Area
                  type="monotone"
                  dataKey="rate"
                  name="实测速率"
                  stroke="hsl(var(--chart-4))"
                  strokeWidth={2}
                  fill="hsl(var(--chart-4))"
                  fillOpacity={0.16}
                  isAnimationActive={false}
                />
                <Area
                  type="monotone"
                  dataKey="estimatedRate"
                  name="规格估算速率"
                  stroke="hsl(var(--chart-1))"
                  strokeWidth={1.5}
                  strokeDasharray="4 4"
                  fill="none"
                  isAnimationActive={false}
                />
              </>
            )}
          </AreaChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}

export function ComputeUnitBucketChart({
  buckets,
  hours,
  unitPriceUsd,
  height = 240,
}: {
  buckets: ComputeUnitBucket[];
  hours: number;
  unitPriceUsd: number;
  height?: number;
}) {
  const rows = useMemo(
    () =>
      buckets.map((b) => ({
        label: b.label,
        fullLabel: formatBucketTooltipLabel(b, hours),
        consumed: Number(b.consumed_cu.toFixed(3)),
        costUsd: Number((b.consumed_cu * unitPriceUsd).toFixed(3)),
        avgRate: Number(b.avg_rate_hourly.toFixed(2)),
      })),
    [buckets, hours, unitPriceUsd]
  );

  if (rows.length === 0) {
    return (
      <EmptyState
        compact
        icon={<BarChart3 className="size-4" />}
        title="暂无分时段用量统计"
        description="随着持续监测采样，此处会自动按小时或按天聚合展示计算点数消耗。"
        className="min-h-[240px]"
      />
    );
  }

  const totalConsumed = rows.reduce((acc, r) => acc + r.consumed, 0);

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <span className="inline-flex items-center gap-1.5 text-muted-foreground">
          <span
            aria-hidden="true"
            className="size-2 rounded-full"
            style={{ backgroundColor: "hsl(var(--chart-1))" }}
          />
          窗口内累计消耗
          <span className="font-mono font-medium tabular-nums text-foreground">
            {totalConsumed.toFixed(2)} CU
          </span>
          <span className="font-mono tabular-nums text-muted-foreground">
            (≈ ${(totalConsumed * unitPriceUsd).toFixed(2)})
          </span>
        </span>
        <span className="text-[11px] text-muted-foreground">
          {hours > 72 ? "按天聚合" : "按小时聚合"}
        </span>
      </div>

      <div style={{ width: "100%", height }}>
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={rows} margin={{ top: 8, right: 12, left: -12, bottom: 0 }}>
            <CartesianGrid
              strokeDasharray="3 3"
              vertical={false}
              stroke="hsl(var(--border))"
            />
            <XAxis
              dataKey="label"
              tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 11 }}
              axisLine={{ stroke: "hsl(var(--border))" }}
              tickLine={false}
              minTickGap={18}
            />
            <YAxis
              domain={[0, "auto"]}
              tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 11 }}
              axisLine={false}
              tickLine={false}
              width={48}
            />
            <Tooltip
              contentStyle={{
                backgroundColor: "hsl(var(--popover))",
                borderColor: "hsl(var(--border))",
                borderRadius: "var(--radius)",
                color: "hsl(var(--popover-foreground))",
                fontSize: "12px",
              }}
              labelStyle={{
                color: "hsl(var(--muted-foreground))",
                marginBottom: "4px",
              }}
              labelFormatter={(_label, payload) =>
                payload?.[0]?.payload?.fullLabel || String(_label)
              }
              formatter={(value, name, item) => {
                const num = typeof value === "number" ? value : Number(value ?? 0);
                const cost = item?.payload?.costUsd;
                const costText = typeof cost === "number" ? ` (≈ $${cost.toFixed(2)})` : "";
                return [`${num.toFixed(3)} CU${costText}`, name];
              }}
            />
            <Bar
              dataKey="consumed"
              name="区间消耗"
              fill="hsl(var(--chart-1))"
              radius={[4, 4, 0, 0]}
              maxBarSize={36}
              isAnimationActive={false}
            />
          </BarChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}
