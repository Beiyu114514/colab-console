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
import type { MetricSample } from "@/lib/types";

export function MetricChart({
  data,
  height = 240,
}: {
  data: MetricSample[];
  height?: number;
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
      <div
        className="flex items-center justify-center rounded-lg border border-dashed border-slate-800 text-sm text-slate-500"
        style={{ height }}
      >
        暂无监控采样数据，等待下一轮探针上报…
      </div>
    );
  }

  return (
    <div style={{ width: "100%", height }}>
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={rows} margin={{ top: 8, right: 12, left: -16, bottom: 0 }}>
          <defs>
            <linearGradient id="gpuGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="5%" stopColor="#3b82f6" stopOpacity={0.35} />
              <stop offset="95%" stopColor="#3b82f6" stopOpacity={0} />
            </linearGradient>
            <linearGradient id="vramGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="5%" stopColor="#06b6d4" stopOpacity={0.3} />
              <stop offset="95%" stopColor="#06b6d4" stopOpacity={0} />
            </linearGradient>
          </defs>
          <CartesianGrid strokeDasharray="3 3" stroke="#1f2937" />
          <XAxis
            dataKey="time"
            tick={{ fill: "#64748b", fontSize: 11 }}
            axisLine={{ stroke: "#1f2937" }}
            tickLine={false}
          />
          <YAxis
            domain={[0, 100]}
            tick={{ fill: "#64748b", fontSize: 11 }}
            axisLine={false}
            tickLine={false}
            unit="%"
          />
          <Tooltip
            contentStyle={{
              backgroundColor: "#0f172a",
              borderColor: "#1e293b",
              borderRadius: "8px",
              fontSize: "12px",
            }}
          />
          <Area
            type="monotone"
            dataKey="gpu"
            name="GPU 利用率"
            stroke="#3b82f6"
            strokeWidth={2}
            fill="url(#gpuGrad)"
            isAnimationActive={false}
          />
          <Area
            type="monotone"
            dataKey="vramPct"
            name="显存占比"
            stroke="#06b6d4"
            strokeWidth={2}
            fill="url(#vramGrad)"
            isAnimationActive={false}
          />
          <Area
            type="monotone"
            dataKey="cpu"
            name="CPU 利用率"
            stroke="#a855f7"
            strokeWidth={1.5}
            fill="none"
            isAnimationActive={false}
          />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}
