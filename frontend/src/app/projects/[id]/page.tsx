"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import {
  ArrowLeft,
  Copy,
  ExternalLink,
  HardDriveUpload,
  Play,
  RotateCcw,
  Search,
  Square,
} from "lucide-react";
import { api, safeExternalHttpUrl, sseUrl } from "@/lib/api";
import type { DeploymentItem, MetricSample, ProjectItem } from "@/lib/types";
import { useAuth } from "@/components/AuthProvider";
import { MetricChart } from "@/components/MetricChart";
import { StatusBadge } from "@/components/StatusBadge";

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
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");

  const logEndRef = useRef<HTMLDivElement>(null);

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
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载项目详情失败");
    }
  }, [projectId]);

  useEffect(() => {
    load();
    const timer = setInterval(load, 5000);
    return () => clearInterval(timer);
  }, [load]);

  const activeDep = deployments.find((d) => d.id === selectedDepId) || null;
  const activeDepSafeUrl = safeExternalHttpUrl(activeDep?.public_url);

  // Live SSE log streaming for selected deployment (bounded buffer & reset on reconnect)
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
    if (autoScroll && logEndRef.current) {
      logEndRef.current.scrollIntoView({ behavior: "smooth" });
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
    setNotice("");
    try {
      await fn();
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusy("");
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <Link
            href="/projects"
            className="rounded-lg border border-slate-800 bg-slate-900 p-2 text-slate-400 hover:text-slate-100"
          >
            <ArrowLeft className="h-4 w-4" />
          </Link>
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-slate-100">
                {project?.name || "加载中…"}
              </h1>
              {project && <StatusBadge value={project.kind} pulse={false} />}
            </div>
            <p className="text-xs text-slate-400">{project?.description}</p>
          </div>
        </div>

        {canOperate && (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <button
            onClick={() =>
              runAction("deploy", async () => {
                const dep = await api.deployProject(projectId, {});
                setSelectedDepId(dep.id);
                setNotice(`已发起新部署 ${dep.id}`);
              })
            }
            disabled={!!busy}
            className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500 disabled:opacity-50"
          >
            <Play className="h-3.5 w-3.5" />
            新部署
          </button>

          {activeDep && ["SYNCING", "BUILDING", "RUNNING"].includes(activeDep.status) && (
            <button
              onClick={() =>
                runAction("stop", async () => {
                  await api.stopDeployment(activeDep.id);
                  setNotice("已发送终止信号停止进程");
                })
              }
              disabled={!!busy}
              className="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-1.5 font-medium text-rose-300 hover:bg-rose-500/20"
            >
              <Square className="h-3.5 w-3.5" />
              停止
            </button>
          )}

          {activeDep && project?.checkpoint_dir && (
            <button
              onClick={() =>
                runAction("ckpt", async () => {
                  const res = await api.syncCheckpoint(activeDep.id);
                  setNotice(`Checkpoint 同步完成：${res.message}`);
                })
              }
              disabled={!!busy}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-slate-200 hover:bg-slate-800"
            >
              <HardDriveUpload className="h-3.5 w-3.5" />
              备份 Checkpoint
            </button>
          )}

          {activeDep && (
            <button
              onClick={() =>
                runAction("redeploy", async () => {
                  const dep = await api.redeployDeployment(activeDep.id, true, true);
                  setSelectedDepId(dep.id);
                  setNotice(`已新建运行时并恢复部署 ${dep.id}`);
                })
              }
              disabled={!!busy}
              className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-amber-200 hover:bg-amber-500/20"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              重建运行时并恢复
            </button>
          )}
        </div>
        )}
      </div>

      {notice && (
        <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-4 py-2.5 text-xs text-emerald-300">
          {notice}
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-2.5 text-xs text-rose-300">
          {error}
        </div>
      )}

      {/* Deployment selector & info bar */}
      {activeDep && (
        <div className="grid grid-cols-1 gap-3 rounded-xl border border-slate-800 bg-[#111827] p-4 text-xs sm:grid-cols-2 lg:grid-cols-5">
          <div>
            <div className="text-slate-500">部署记录</div>
            <select
              value={selectedDepId}
              onChange={(e) => setSelectedDepId(e.target.value)}
              className="mt-1 w-full rounded border border-slate-700 bg-slate-900 px-2 py-1 font-mono text-slate-200"
            >
              {deployments.map((d) => (
                <option key={d.id} value={d.id}>
                  {d.id} ({d.status})
                </option>
              ))}
            </select>
          </div>
          <div>
            <div className="text-slate-500">状态 / PID</div>
            <div className="mt-1.5 flex items-center gap-2">
              <StatusBadge value={activeDep.status} />
              <span className="font-mono text-slate-400">
                PID {activeDep.pid ?? "—"}
              </span>
            </div>
          </div>
          <div>
            <div className="text-slate-500">运行节点</div>
            <div className="mt-1.5 font-mono text-slate-200">
              {activeDep.runtime_label}
            </div>
          </div>
          <div>
            <div className="text-slate-500">调度策略</div>
            <div className="mt-1.5 truncate font-mono text-slate-300">
              {activeDep.trigger_reason}
            </div>
          </div>
          <div>
            <div className="text-slate-500">服务访问 / 健康</div>
            <div className="mt-1.5 flex items-center gap-2">
              {activeDepSafeUrl ? (
                <>
                  <a
                    href={activeDepSafeUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1 truncate font-mono text-cyan-400 hover:underline"
                  >
                    {activeDepSafeUrl}
                    <ExternalLink className="h-3 w-3 shrink-0" />
                  </a>
                  <button
                    onClick={() => navigator.clipboard.writeText(activeDepSafeUrl)}
                    className="text-slate-400 hover:text-slate-200"
                    title="复制 URL"
                  >
                    <Copy className="h-3.5 w-3.5" />
                  </button>
                </>
              ) : (
                <StatusBadge value={activeDep.health_status} pulse={false} />
              )}
            </div>
          </div>
        </div>
      )}

      {/* Main Split: Live SSE Logs + Runtime Telemetry */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
        <div className="flex flex-col rounded-xl border border-slate-800 bg-[#0d121d] lg:col-span-2">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-4 py-3">
            <div className="flex items-center gap-2 text-xs font-semibold text-slate-200">
              <span>实时流式日志（SSE）</span>
              {activeDep && (
                <span className="font-mono font-normal text-slate-500">
                  {activeDep.log_path}
                </span>
              )}
            </div>
            <div className="flex items-center gap-2">
              <div className="relative">
                <Search className="pointer-events-none absolute left-2 top-1.5 h-3.5 w-3.5 text-slate-500" />
                <input
                  value={logFilter}
                  onChange={(e) => setLogFilter(e.target.value)}
                  placeholder="过滤关键词…"
                  className="rounded border border-slate-700 bg-slate-900 py-1 pl-7 pr-2 text-xs text-slate-200 focus:border-blue-500 focus:outline-none"
                />
              </div>
              <label className="flex items-center gap-1 text-xs text-slate-400">
                <input
                  type="checkbox"
                  checked={autoScroll}
                  onChange={(e) => setAutoScroll(e.target.checked)}
                  className="accent-blue-500"
                />
                跟随滚动
              </label>
            </div>
          </div>
          <div className="h-[460px] overflow-y-auto p-4 font-mono text-xs leading-relaxed text-slate-200">
            {filteredLines.length === 0 || (filteredLines.length === 1 && !filteredLines[0]) ? (
              <div className="text-slate-500">
                {activeDep
                  ? "等待日志输出…"
                  : "暂无部署记录，点击右上角「新部署」立即启动。"}
              </div>
            ) : (
              filteredLines.map((line, i) => (
                <div
                  key={i}
                  className={
                    line.includes("[ERROR]") || line.toLowerCase().includes("traceback")
                      ? "text-rose-400"
                      : line.includes("[TUNNEL]") || line.includes("[CKPT]")
                      ? "text-cyan-300"
                      : line.includes("[CONTROL]")
                      ? "text-blue-300"
                      : "text-slate-200"
                  }
                >
                  {line || " "}
                </div>
              ))
            )}
            <div ref={logEndRef} />
          </div>
        </div>

        <div className="space-y-4">
          <div className="rounded-xl border border-slate-800 bg-[#111827] p-4">
            <h3 className="mb-3 text-xs font-semibold text-slate-200">
              关联节点实时资源曲线
            </h3>
            <MetricChart data={rtMetrics} height={210} />
          </div>

          {project && (
            <div className="rounded-xl border border-slate-800 bg-[#111827] p-4 text-xs">
              <h3 className="mb-2.5 font-semibold text-slate-200">项目配方摘要</h3>
              <dl className="space-y-2 text-slate-400">
                <div className="flex justify-between gap-2">
                  <dt>Slug</dt>
                  <dd className="font-mono text-slate-200">{project.slug}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt>代码源</dt>
                  <dd className="font-mono text-slate-200">{project.source_type}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt>启动命令</dt>
                  <dd className="truncate font-mono text-slate-200">{project.start_cmd}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt>Checkpoint</dt>
                  <dd className="truncate font-mono text-slate-200">
                    {project.checkpoint_dir || "未启用"}
                  </dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt>Secrets 键</dt>
                  <dd className="font-mono text-slate-200">
                    {project.env_keys.length > 0 ? project.env_keys.join(", ") : "无"}
                  </dd>
                </div>
              </dl>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
