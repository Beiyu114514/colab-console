"use client";

import React from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Activity } from "lucide-react";
import type { MetricSample } from "@/lib/types";
import { EmptyState } from "@/components/EmptyState";

export function MetricChart({
  data,
  height = 240,
  emptyDescription = "等待下一轮探针自动上报监控指标。",
}: {
  data: MetricSample[];
  height?: number;
  emptyDescription?: string;
}) {
  const rows = data.map((m) => ({
    time: new Date(m.ts).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    }),
    gpu: Number(m.gpu_util_pct.toFixed(1)),
    vramPct:
      m.gpu_mem_total_mb > 0
        ? Number(((m.gpu_mem_used_mb / m.gpu_mem_total_mb) * 100).toFixed(1))
        : 0,
    cpu: Number(m.cpu_pct.toFixed(1)),
  }));

  if (rows.length === 0) {
    return (
      <EmptyState
        compact
        icon={<Activity className="size-4" />}
        title="暂无监控采样数据"
        description={emptyDescription}
        className="min-h-[210px]"
      />
    );
  }

  const latest = rows[rows.length - 1];

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-4 text-xs">
        <span className="inline-flex items-center gap-1.5 text-muted-foreground">
          <span
            aria-hidden="true"
            className="size-2 rounded-full"
            style={{ backgroundColor: "hsl(var(--chart-1))" }}
          />
          GPU 利用率
          <span className="font-mono font-medium tabular-nums text-foreground">
            {latest.gpu}%
          </span>
        </span>
        <span className="inline-flex items-center gap-1.5 text-muted-foreground">
          <span
            aria-hidden="true"
            className="size-2 rounded-full"
            style={{ backgroundColor: "hsl(var(--chart-2))" }}
          />
          显存占比
          <span className="font-mono font-medium tabular-nums text-foreground">
            {latest.vramPct}%
          </span>
        </span>
        <span className="inline-flex items-center gap-1.5 text-muted-foreground">
          <span
            aria-hidden="true"
            className="size-2 rounded-full"
            style={{ backgroundColor: "hsl(var(--chart-3))" }}
          />
          CPU 利用率
          <span className="font-mono font-medium tabular-nums text-foreground">
            {latest.cpu}%
          </span>
        </span>
      </div>

      <div style={{ width: "100%", height }}>
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart data={rows} margin={{ top: 8, right: 8, left: -16, bottom: 0 }}>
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
            />
            <YAxis
              domain={[0, 100]}
              tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 11 }}
              axisLine={false}
              tickLine={false}
              unit="%"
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
            />
            <Area
              type="monotone"
              dataKey="gpu"
              name="GPU 利用率"
              stroke="hsl(var(--chart-1))"
              strokeWidth={2}
              fill="hsl(var(--chart-1))"
              fillOpacity={0.14}
              isAnimationActive={false}
            />
            <Area
              type="monotone"
              dataKey="vramPct"
              name="显存占比"
              stroke="hsl(var(--chart-2))"
              strokeWidth={2}
              fill="hsl(var(--chart-2))"
              fillOpacity={0.1}
              isAnimationActive={false}
            />
            <Area
              type="monotone"
              dataKey="cpu"
              name="CPU 利用率"
              stroke="hsl(var(--chart-3))"
              strokeWidth={1.5}
              fill="none"
              isAnimationActive={false}
            />
          </AreaChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}
