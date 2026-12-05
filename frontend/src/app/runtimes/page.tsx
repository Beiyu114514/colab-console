"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import {
  Cpu,
  FolderOpen,
  KeyRound,
  Plus,
  RefreshCw,
  Terminal,
  Trash2,
  X,
} from "lucide-react";
import { api, formatTtl } from "@/lib/api";
import type { KernelItem, RuntimeItem, RuntimeSpec } from "@/lib/types";
import { useAuth } from "@/components/AuthProvider";
import { StatusBadge } from "@/components/StatusBadge";

function ProgressBar({
  label,
  used,
  total,
  unit,
  color = "bg-blue-500",
}: {
  label: string;
  used: number;
  total: number;
  unit: string;
  color?: string;
}) {
  const pct = total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 0;
  return (
    <div>
      <div className="mb-1 flex items-center justify-between text-[11px]">
        <span className="text-slate-400">{label}</span>
        <span className="font-mono tabular-nums text-slate-300">
          {used.toFixed(1)} / {total.toFixed(1)} {unit} ({pct}%)
        </span>
      </div>
      <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
        <div className={`h-full rounded-full ${color}`} style={{ width: `${pct}%` }} />
      </div>
    </div>
  );
}

export default function RuntimesPage() {
  const { hasRole } = useAuth();
  const canOperate = hasRole("operator");
  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [specs, setSpecs] = useState<RuntimeSpec[]>([]);
  const [kernelsByRt, setKernelsByRt] = useState<Record<string, KernelItem[]>>({});
  const [showCreate, setShowCreate] = useState(false);
  const [creating, setCreating] = useState(false);
  const [busyId, setBusyId] = useState("");
  const [error, setError] = useState("");
  const [modalError, setModalError] = useState("");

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
        return firstEligible >= 0 ? firstEligible : 0;
      });
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载算力池失败");
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, 10000);
    return () => clearInterval(timer);
  }, [load]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    const spec = specs[selectedSpecIdx];
    if (!spec) return;
    setCreating(true);
    setModalError("");
    try {
      await api.createRuntime({
        display_name: displayName.trim(),
        variant: spec.variant,
        accelerator: spec.accelerator,
        shape: spec.shape,
      });
      setDisplayName("");
      setModalError("");
      setShowCreate(false);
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
    } catch (err) {
      setError(err instanceof Error ? err.message : "同步远端实例失败");
    } finally {
      setBusyId("");
    }
  };

  const loadKernels = async (rtId: string) => {
    try {
      const ks = await api.listKernels(rtId);
      setKernelsByRt((prev) => ({ ...prev, [rtId]: ks }));
    } catch (err) {
      setError(err instanceof Error ? err.message : "获取 Kernel 失败");
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            算力池管理（Colab Runtimes）
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            直接映射 <span className="font-mono">v1beta.runtimes</span> 与{" "}
            <span className="font-mono">v1beta.runtimespecs</span>，支持自动续签 1h Proxy Token 与 Kernel 显存清理
          </p>
        </div>
        {canOperate && (
        <div className="flex items-center gap-2">
          <button
            onClick={handleSync}
            disabled={busyId === "sync"}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${busyId === "sync" ? "animate-spin" : ""}`} />
            同步远端实例
          </button>
          <button
            onClick={() => {
              setModalError("");
              setShowCreate(true);
            }}
            className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-blue-500"
          >
            <Plus className="h-3.5 w-3.5" />
            申请新运行时
          </button>
        </div>
        )}
      </div>

      {error && (
        <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      {/* Runtime Grid */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        {runtimes.map((rt) => {
          const m = rt.latest_metric;
          const kernels = kernelsByRt[rt.id];
          return (
            <div
              key={rt.id}
              className="flex flex-col justify-between rounded-xl border border-slate-800 bg-[#111827] p-5"
            >
              <div>
                <div className="flex items-start justify-between gap-3">
                  <div>
                    <div className="flex items-center gap-2">
                      <Cpu className="h-4 w-4 text-blue-400" />
                      <h3 className="text-sm font-semibold text-slate-100">
                        {rt.display_name}
                      </h3>
                      <StatusBadge value={rt.status} />
                    </div>
                    <div className="mt-1 font-mono text-[11px] text-slate-400">
                      {rt.resource_name} · {rt.accelerator || "CPU"} ·{" "}
                      {rt.shape.replace("SHAPE_", "")}
                    </div>
                  </div>
                  <div className="text-right text-[11px]">
                    <div className="text-slate-400">Proxy Token TTL</div>
                    <div
                      className={`font-mono font-medium tabular-nums ${
                        (rt.token_ttl_seconds ?? 0) < 600
                          ? "text-amber-300"
                          : "text-emerald-300"
                      }`}
                    >
                      {formatTtl(rt.token_ttl_seconds)}
                    </div>
                  </div>
                </div>

                {rt.last_error && (
                  <div className="mt-3 rounded border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
                    {rt.last_error}
                  </div>
                )}

                {/* Telemetry bars */}
                <div className="mt-4 space-y-3 rounded-lg border border-slate-800/80 bg-slate-900/50 p-3.5">
                  {m ? (
                    <>
                      {m.gpu_mem_total_mb > 0 && (
                        <ProgressBar
                          label={`GPU 显存 (${m.gpu_name || rt.accelerator} · ${m.gpu_util_pct.toFixed(0)}% · ${m.gpu_temp_c.toFixed(0)}°C)`}
                          used={m.gpu_mem_used_mb / 1024}
                          total={m.gpu_mem_total_mb / 1024}
                          unit="GB"
                          color="bg-cyan-500"
                        />
                      )}
                      <ProgressBar
                        label={`系统内存 (CPU ${m.cpu_pct.toFixed(0)}%)`}
                        used={m.ram_used_mb / 1024}
                        total={m.ram_total_mb / 1024}
                        unit="GB"
                        color="bg-blue-500"
                      />
                      <ProgressBar
                        label="工作区磁盘 (/content)"
                        used={m.disk_used_gb}
                        total={m.disk_total_gb}
                        unit="GB"
                        color="bg-indigo-500"
                      />
                    </>
                  ) : (
                    <div className="text-xs text-slate-500">尚未采集到资源指标</div>
                  )}
                </div>

                {/* Kernel drawer if opened */}
                {kernels && (
                  <div className="mt-3 rounded-lg border border-slate-800 bg-slate-950/70 p-3">
                    <div className="mb-2 flex items-center justify-between text-[11px] text-slate-400">
                      <span>活跃 Jupyter Kernels ({kernels.length})</span>
                      <button
                        onClick={() => loadKernels(rt.id)}
                        className="text-blue-400 hover:underline"
                      >
                        刷新
                      </button>
                    </div>
                    {kernels.length === 0 ? (
                      <div className="text-xs text-slate-500">当前无活跃 Kernel</div>
                    ) : (
                      <div className="space-y-1.5">
                        {kernels.map((k) => (
                          <div
                            key={k.id}
                            className="flex items-center justify-between rounded bg-slate-900 px-2.5 py-1.5 text-[11px]"
                          >
                            <span className="font-mono text-slate-300">
                              {k.name} · {k.id.slice(0, 10)} ({k.execution_state})
                            </span>
                            {canOperate && (
                            <button
                              onClick={async () => {
                                try {
                                  setError("");
                                  await api.killKernel(rt.id, k.id);
                                  await loadKernels(rt.id);
                                } catch (err) {
                                  setError(err instanceof Error ? err.message : "终止 Kernel 失败");
                                }
                              }}
                              className="text-rose-400 hover:underline"
                            >
                              终止释放
                            </button>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>

              {/* Actions */}
              <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-slate-800 pt-3.5 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  <Link
                    href={`/files?rt=${rt.id}`}
                    className="inline-flex items-center gap-1 rounded border border-slate-700 px-2.5 py-1 text-slate-300 hover:bg-slate-800"
                  >
                    <FolderOpen className="h-3.5 w-3.5" />
                    文件
                  </Link>
                  {canOperate && (
                  <Link
                    href={`/terminal?rt=${rt.id}`}
                    className="inline-flex items-center gap-1 rounded border border-slate-700 px-2.5 py-1 text-slate-300 hover:bg-slate-800"
                  >
                    <Terminal className="h-3.5 w-3.5" />
                    终端
                  </Link>
                  )}
                  <button
                    onClick={() => loadKernels(rt.id)}
                    className="rounded border border-slate-700 px-2.5 py-1 text-slate-300 hover:bg-slate-800"
                  >
                    Kernels ({m?.active_kernels ?? 0})
                  </button>
                </div>

                {canOperate && (
                <div className="flex items-center gap-2">
                  <button
                    onClick={async () => {
                      setBusyId(rt.id);
                      setError("");
                      try {
                        await api.refreshRuntimeToken(rt.id);
                        await load();
                      } catch (err) {
                        setError(err instanceof Error ? err.message : "续签 Token 失败");
                      } finally {
                        setBusyId("");
                      }
                    }}
                    disabled={busyId === rt.id}
                    className="inline-flex items-center gap-1 rounded border border-slate-700 px-2.5 py-1 text-slate-300 hover:bg-slate-800"
                    title="调用 GET /v1beta/runtimes/{id} 刷新代理 Token"
                  >
                    <KeyRound className="h-3.5 w-3.5" />
                    续签
                  </button>
                  <button
                    onClick={async () => {
                      if (!confirm(`确认永久销毁运行时 ${rt.display_name} 及上面的临时文件？`)) {
                        return;
                      }
                      setError("");
                      try {
                        await api.deleteRuntime(rt.id);
                        await load();
                      } catch (err) {
                        setError(err instanceof Error ? err.message : "销毁运行时失败");
                      }
                    }}
                    className="inline-flex items-center gap-1 rounded border border-rose-500/40 bg-rose-500/10 px-2.5 py-1 text-rose-300 hover:bg-rose-500/20"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    销毁
                  </button>
                </div>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {/* Create Runtime Modal */}
      {showCreate && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm">
          <div className="w-full max-w-lg rounded-xl border border-slate-700 bg-[#111827] p-6 shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <h2 className="text-base font-semibold text-slate-100">
                申请新的 Google Colab 运行时
              </h2>
              <button
                onClick={() => {
                  setModalError("");
                  setShowCreate(false);
                }}
                className="text-slate-400 hover:text-slate-200"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            {modalError && (
              <div className="mt-4 rounded-lg border border-rose-500/30 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-300">
                {modalError}
              </div>
            )}
            <form onSubmit={handleCreate} className="mt-4 space-y-4">
              <div>
                <label className="mb-1.5 block text-xs font-medium text-slate-300">
                  显示名称（可选）
                </label>
                <input
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                  placeholder="例如：a100-finetune-01"
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100 focus:border-blue-500 focus:outline-none"
                />
              </div>

              <div>
                <label className="mb-1.5 block text-xs font-medium text-slate-300">
                  硬件规格（来自 runtimespecs.list）
                </label>
                <div className="max-h-60 space-y-2 overflow-y-auto pr-1">
                  {specs.map((sp, idx) => (
                    <label
                      key={`${sp.variant}-${sp.accelerator}-${sp.shape}`}
                      className={`flex cursor-pointer items-center justify-between rounded-lg border px-3 py-2.5 text-xs transition ${
                        selectedSpecIdx === idx
                          ? "border-blue-500 bg-blue-500/10 text-blue-100"
                          : "border-slate-800 bg-slate-900/60 text-slate-300 hover:border-slate-700"
                      } ${!sp.eligible ? "opacity-50" : ""}`}
                    >
                      <div className="flex items-center gap-2.5">
                        <input
                          type="radio"
                          name="spec"
                          disabled={!sp.eligible}
                          checked={selectedSpecIdx === idx}
                          onChange={() => setSelectedSpecIdx(idx)}
                          className="accent-blue-500"
                        />
                        <div>
                          <div className="font-medium">{sp.label}</div>
                          <div className="font-mono text-[10px] text-slate-400">
                            {sp.variant} · {sp.accelerator || "CPU"} · {sp.shape}
                          </div>
                        </div>
                      </div>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] ${
                          sp.eligible
                            ? "bg-emerald-500/15 text-emerald-300"
                            : "bg-slate-700 text-slate-400"
                        }`}
                      >
                        {sp.eligible ? "可用" : "需升级订阅"}
                      </span>
                    </label>
                  ))}
                </div>
              </div>

              <div className="flex justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={() => setShowCreate(false)}
                  className="rounded-lg border border-slate-700 px-4 py-2 text-xs text-slate-300 hover:bg-slate-800"
                >
                  取消
                </button>
                <button
                  type="submit"
                  disabled={creating}
                  className="rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white hover:bg-blue-500 disabled:opacity-50"
                >
                  {creating ? "申请并等待就绪中…" : "确认创建"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
