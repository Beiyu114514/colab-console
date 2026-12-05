"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  Cpu,
  ExternalLink,
  RefreshCw,
  Rocket,
  Square,
} from "lucide-react";
import { api, safeExternalHttpUrl } from "@/lib/api";
import type {
  AlertEvent,
  DashboardSummary,
  DeploymentItem,
  MetricSample,
  RuntimeItem,
} from "@/lib/types";
import { useConsoleEvents } from "@/components/AppShell";
import { useAuth } from "@/components/AuthProvider";
import { MetricChart } from "@/components/MetricChart";
import { StatusBadge } from "@/components/StatusBadge";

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
  const [error, setError] = useState("");

  const loadAll = useCallback(async () => {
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
    }
  }, []);

  useEffect(() => {
    loadAll();
    const timer = setInterval(loadAll, 8000);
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
        "deployment_updated",
        "runtime_updated",
        "runtime_deleted",
        "runtime_lost",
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

  const handleStopDeployment = async (depId: string) => {
    try {
      await api.stopDeployment(depId);
      await loadAll();
    } catch (e) {
      setError(e instanceof Error ? e.message : "停止失败");
    }
  };

  const vramUsedGb = summary ? (summary.total_vram_used_mb / 1024).toFixed(1) : "0.0";
  const vramTotalGb = summary ? (summary.total_vram_total_mb / 1024).toFixed(1) : "0.0";

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            总览监控仪表盘
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            实时聚合 Google Colab 算力节点状态、GPU 显存曲线与项目部署动态
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => loadAll()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            刷新
          </button>
          <Link
            href="/projects"
            className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-blue-500"
          >
            <Rocket className="h-3.5 w-3.5" />
            部署项目
          </Link>
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      {/* KPI Row */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>活跃算力节点</span>
            <Cpu className="h-4 w-4 text-blue-400" />
          </div>
          <div className="mt-2 flex items-baseline gap-2">
            <span className="text-2xl font-semibold tabular-nums text-slate-100">
              {loading ? "—" : summary?.ready_runtimes ?? 0}
            </span>
            <span className="text-xs text-slate-500">
              / {summary?.total_runtimes ?? 0} 总计
            </span>
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>运行中部署</span>
            <Rocket className="h-4 w-4 text-emerald-400" />
          </div>
          <div className="mt-2 flex items-baseline gap-2">
            <span className="text-2xl font-semibold tabular-nums text-slate-100">
              {loading ? "—" : summary?.running_deployments ?? 0}
            </span>
            <span className="text-xs text-slate-500">
              共 {summary?.total_projects ?? 0} 个项目配方
            </span>
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>平均 GPU 利用率</span>
            <Activity className="h-4 w-4 text-cyan-400" />
          </div>
          <div className="mt-2 flex items-baseline gap-2">
            <span className="text-2xl font-semibold tabular-nums text-slate-100">
              {loading ? "—" : `${summary?.avg_gpu_util_pct ?? 0}%`}
            </span>
            <span className="text-xs tabular-nums text-slate-500">
              显存 {vramUsedGb} / {vramTotalGb} GB
            </span>
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>24h 告警事件</span>
            <AlertTriangle className="h-4 w-4 text-amber-400" />
          </div>
          <div className="mt-2 flex items-baseline gap-2">
            <span className="text-2xl font-semibold tabular-nums text-slate-100">
              {loading ? "—" : summary?.active_alerts_24h ?? 0}
            </span>
            <Link
              href="/settings"
              className="text-xs text-blue-400 hover:underline"
            >
              配置告警规则
            </Link>
          </div>
        </div>
      </div>

      {/* Telemetry Chart & Alerts */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 lg:col-span-2">
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-slate-100">
                实时 GPU / 显存 / CPU 遥测趋势
              </h2>
              <p className="text-xs text-slate-400">
                通过轻量探针 Session 周期采集（支持手动立即采样）
              </p>
            </div>
            <div className="flex items-center gap-2">
              <select
                value={selectedRtId}
                onChange={(e) => setSelectedRtId(e.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-200 focus:border-blue-500 focus:outline-none"
              >
                {runtimes.map((rt) => (
                  <option key={rt.id} value={rt.id}>
                    {rt.display_name} ({rt.accelerator || "CPU"})
                  </option>
                ))}
              </select>
              {selectedRtId && canOperate && (
                <button
                  onClick={async () => {
                    try {
                      setError("");
                      await api.sampleRuntime(selectedRtId);
                      await loadAll();
                    } catch (e) {
                      setError(e instanceof Error ? e.message : "采样失败");
                    }
                  }}
                  className="rounded-lg border border-slate-700 bg-slate-800 px-2.5 py-1.5 text-xs text-slate-200 hover:bg-slate-700"
                >
                  立即采样
                </button>
              )}
            </div>
          </div>
          <MetricChart data={metrics} height={250} />
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-5">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-sm font-semibold text-slate-100">最近告警动态</h2>
            <Link href="/settings" className="text-xs text-blue-400 hover:underline">
              全部
            </Link>
          </div>
          {alerts.length === 0 ? (
            <div className="flex h-56 flex-col items-center justify-center rounded-lg border border-dashed border-slate-800 text-center text-xs text-slate-500">
              <span>暂无告警事件</span>
              <span className="mt-1 text-[11px] text-slate-600">
                运行时 404 回收、显存超限或任务失败将自动记录
              </span>
            </div>
          ) : (
            <div className="space-y-2.5 max-h-60 overflow-y-auto pr-1">
              {alerts.map((ev) => (
                <div
                  key={ev.id}
                  className="rounded-lg border border-slate-800 bg-slate-900/70 p-3 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <StatusBadge value={ev.severity} pulse={false} />
                    <span className="font-mono text-[10px] text-slate-500">
                      {new Date(ev.created_at).toLocaleTimeString()}
                    </span>
                  </div>
                  <div className="mt-1.5 font-medium text-slate-200">{ev.title}</div>
                  {ev.detail && (
                    <div className="mt-0.5 line-clamp-2 text-[11px] text-slate-400">
                      {ev.detail}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Recent Deployments */}
      <div className="rounded-xl border border-slate-800 bg-[#111827]">
        <div className="flex items-center justify-between border-b border-slate-800 px-5 py-4">
          <h2 className="text-sm font-semibold text-slate-100">近期项目部署记录</h2>
          <Link
            href="/projects"
            className="inline-flex items-center gap-1 text-xs text-blue-400 hover:underline"
          >
            管理全部项目
            <ArrowUpRight className="h-3.5 w-3.5" />
          </Link>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-800 bg-slate-900/50 text-slate-400">
              <tr>
                <th className="px-5 py-3 font-medium">项目</th>
                <th className="px-4 py-3 font-medium">类型</th>
                <th className="px-4 py-3 font-medium">目标运行时</th>
                <th className="px-4 py-3 font-medium">状态</th>
                <th className="px-4 py-3 font-medium">访问入口 / 健康</th>
                <th className="px-4 py-3 font-medium">开始时间</th>
                <th className="px-5 py-3 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/80">
              {deployments.length === 0 ? (
                <tr>
                  <td colSpan={7} className="px-5 py-8 text-center text-slate-500">
                    尚未触发任何部署。前往「项目部署」一键运行内置微调或推理服务示例。
                  </td>
                </tr>
              ) : (
                deployments.map((dep) => {
                  const safePublicUrl = safeExternalHttpUrl(dep.public_url);
                  return (
                  <tr key={dep.id} className="hover:bg-slate-800/30">
                    <td className="px-5 py-3 font-medium text-slate-200">
                      <Link
                        href={`/projects/${dep.project_id}`}
                        className="hover:text-blue-400 hover:underline"
                      >
                        {dep.project_name}
                      </Link>
                    </td>
                    <td className="px-4 py-3">
                      <StatusBadge value={dep.project_kind} pulse={false} />
                    </td>
                    <td className="px-4 py-3 font-mono text-slate-300">
                      {dep.runtime_label}
                    </td>
                    <td className="px-4 py-3">
                      <StatusBadge value={dep.status} />
                    </td>
                    <td className="px-4 py-3">
                      {safePublicUrl ? (
                        <a
                          href={safePublicUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex items-center gap-1 font-mono text-cyan-400 hover:underline"
                        >
                          {safePublicUrl}
                          <ExternalLink className="h-3 w-3" />
                        </a>
                      ) : (
                        <StatusBadge value={dep.health_status} pulse={false} />
                      )}
                    </td>
                    <td className="px-4 py-3 font-mono text-slate-400">
                      {new Date(dep.started_at).toLocaleString()}
                    </td>
                    <td className="px-5 py-3 text-right">
                      <div className="inline-flex items-center gap-2">
                        <Link
                          href={`/projects/${dep.project_id}?dep=${dep.id}`}
                          className="rounded border border-slate-700 px-2 py-1 text-slate-300 hover:bg-slate-800"
                        >
                          日志
                        </Link>
                        {canOperate && ["SYNCING", "BUILDING", "RUNNING"].includes(dep.status) && (
                          <button
                            onClick={() => handleStopDeployment(dep.id)}
                            className="inline-flex items-center gap-1 rounded border border-rose-500/40 bg-rose-500/10 px-2 py-1 text-rose-300 hover:bg-rose-500/20"
                          >
                            <Square className="h-3 w-3" />
                            停止
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
