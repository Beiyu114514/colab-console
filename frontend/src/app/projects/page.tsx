"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  ArrowRight,
  ExternalLink,
  Play,
  Plus,
  Rocket,
  Trash2,
  X,
} from "lucide-react";
import { api, safeExternalHttpUrl } from "@/lib/api";
import type { ProjectItem, RuntimeItem } from "@/lib/types";
import { useAuth } from "@/components/AuthProvider";
import { StatusBadge } from "@/components/StatusBadge";

export default function ProjectsPage() {
  const router = useRouter();
  const { hasRole } = useAuth();
  const canOperate = hasRole("operator");
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [deployTargetByProj, setDeployTargetByProj] = useState<Record<string, string>>({});
  const [deployingId, setDeployingId] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [error, setError] = useState("");
  const [modalError, setModalError] = useState("");

  // Create form fields
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [kind, setKind] = useState<"JOB" | "SERVICE">("JOB");
  const [sourceType, setSourceType] = useState<"INLINE" | "GIT" | "UPLOAD">("INLINE");
  const [repoUrl, setRepoUrl] = useState("");
  const [branch, setBranch] = useState("main");
  const [inlineScript, setInlineScript] = useState(
    "import time\nfor i in range(1, 6):\n    print(f'[STEP {i}/5] Running workload...', flush=True)\n    time.sleep(1)\nprint('Done!', flush=True)\n"
  );
  const [installCmd, setInstallCmd] = useState("");
  const [startCmd, setStartCmd] = useState("python3 -u main.py");
  const [preferredAccelerator, setPreferredAccelerator] = useState("T4");
  const [exclusiveRuntime, setExclusiveRuntime] = useState(false);
  const [healthPort, setHealthPort] = useState("8080");
  const [enableTunnel, setEnableTunnel] = useState(true);
  const [checkpointDir, setCheckpointDir] = useState("");
  const [checkpointUri, setCheckpointUri] = useState("");
  const [envText, setEnvText] = useState("");

  const load = useCallback(async () => {
    try {
      const [ps, rts] = await Promise.all([api.listProjects(), api.listRuntimes()]);
      setProjects(ps);
      setRuntimes(rts.filter((r) => r.status === "READY"));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载项目失败");
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const handleDeploy = async (proj: ProjectItem) => {
    setDeployingId(proj.id);
    setError("");
    try {
      const sel = deployTargetByProj[proj.id] || "auto";
      const dep = await api.deployProject(proj.id, {
        runtime_id: sel === "auto" || sel === "new" ? null : sel,
        force_new_runtime: sel === "new",
        trigger_reason: "manual",
      });
      router.push(`/projects/${proj.id}?dep=${dep.id}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "触发部署失败");
    } finally {
      setDeployingId("");
    }
  };

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    setModalError("");
    const envVars: Record<string, string> = {};
    for (const line of envText.split("\n")) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith("#")) continue;
      const eq = trimmed.indexOf("=");
      if (eq > 0) {
        envVars[trimmed.slice(0, eq).trim()] = trimmed.slice(eq + 1).trim();
      }
    }

    try {
      await api.createProject({
        name,
        description,
        kind,
        source_type: sourceType,
        repo_url: sourceType === "GIT" ? repoUrl : "",
        branch,
        inline_script: sourceType === "INLINE" ? inlineScript : "",
        install_cmd: installCmd,
        start_cmd: startCmd,
        preferred_variant: preferredAccelerator === "CPU" ? "VARIANT_CPU" : "VARIANT_GPU",
        preferred_accelerator: preferredAccelerator === "CPU" ? "" : preferredAccelerator,
        preferred_shape: ["A100", "H100"].includes(preferredAccelerator)
          ? "SHAPE_HIGHMEM"
          : "SHAPE_STANDARD",
        exclusive_runtime: exclusiveRuntime,
        health_port: kind === "SERVICE" && healthPort ? Number(healthPort) : null,
        health_path: "/health",
        enable_tunnel: kind === "SERVICE" && enableTunnel,
        checkpoint_dir: kind === "JOB" ? checkpointDir : "",
        checkpoint_target_uri: kind === "JOB" ? checkpointUri : "",
        env_vars: envVars,
      });
      setName("");
      setDescription("");
      setRepoUrl("");
      setCheckpointDir("");
      setCheckpointUri("");
      setEnvText("");
      setModalError("");
      setShowCreate(false);
      await load();
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "创建项目失败");
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            项目库与部署流水线
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            支持训练/批处理（JOB）与推理 Web API（SERVICE）双模式托管，自动复用空闲算力或按需扩容
          </p>
        </div>
        {canOperate && (
        <button
          onClick={() => {
            setModalError("");
            setShowCreate(true);
          }}
          className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white hover:bg-blue-500"
        >
          <Plus className="h-3.5 w-3.5" />
          新建项目配方
        </button>
        )}
      </div>

      {error && (
        <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        {projects.map((p) => {
          const latest = p.latest_deployment;
          const safePublicUrl = safeExternalHttpUrl(latest?.public_url);
          return (
            <div
              key={p.id}
              className="flex flex-col justify-between rounded-xl border border-slate-800 bg-[#111827] p-5"
            >
              <div>
                <div className="flex items-start justify-between gap-3">
                  <div>
                    <div className="flex items-center gap-2">
                      <Rocket className="h-4 w-4 text-blue-400" />
                      <Link
                        href={`/projects/${p.id}`}
                        className="text-sm font-semibold text-slate-100 hover:text-blue-400"
                      >
                        {p.name}
                      </Link>
                      <StatusBadge value={p.kind} pulse={false} />
                    </div>
                    <p className="mt-1 text-xs text-slate-400">
                      {p.description || "无描述"}
                    </p>
                  </div>
                  {latest && <StatusBadge value={latest.status} />}
                </div>

                <div className="mt-4 grid grid-cols-2 gap-2 rounded-lg border border-slate-800/80 bg-slate-900/50 p-3 text-[11px]">
                  <div>
                    <span className="text-slate-500">代码来源：</span>
                    <span className="font-mono text-slate-200">{p.source_type}</span>
                  </div>
                  <div>
                    <span className="text-slate-500">偏好算力：</span>
                    <span className="font-mono text-slate-200">
                      {p.preferred_accelerator || "CPU"} {p.exclusive_runtime ? "(独占)" : "(可复用)"}
                    </span>
                  </div>
                  <div className="col-span-2 truncate">
                    <span className="text-slate-500">启动命令：</span>
                    <span className="font-mono text-slate-300">{p.start_cmd}</span>
                  </div>
                  {p.kind === "SERVICE" && p.health_port && (
                    <div className="col-span-2">
                      <span className="text-slate-500">探活端口：</span>
                      <span className="font-mono text-cyan-300">
                        :{p.health_port}
                        {p.health_path}
                      </span>
                      {p.enable_tunnel && (
                        <span className="ml-2 rounded bg-cyan-500/15 px-1.5 py-0.5 text-[10px] text-cyan-300">
                          Tunnel 已开启
                        </span>
                      )}
                    </div>
                  )}
                  {p.env_keys.length > 0 && (
                    <div className="col-span-2">
                      <span className="text-slate-500">加密 Secrets：</span>
                      <span className="font-mono text-slate-300">
                        {p.env_keys.join(", ")}
                      </span>
                    </div>
                  )}
                </div>

                {safePublicUrl && (
                  <div className="mt-3 flex items-center justify-between rounded-lg border border-cyan-500/20 bg-cyan-500/10 px-3 py-2 text-xs">
                    <span className="text-cyan-200">服务访问地址</span>
                    <a
                      href={safePublicUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 font-mono text-cyan-300 hover:underline"
                    >
                      {safePublicUrl}
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  </div>
                )}
              </div>

              <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-slate-800 pt-3.5 text-xs">
                {canOperate ? (
                <div className="flex items-center gap-2">
                  <select
                    value={deployTargetByProj[p.id] || "auto"}
                    onChange={(e) =>
                      setDeployTargetByProj((prev) => ({ ...prev, [p.id]: e.target.value }))
                    }
                    className="rounded border border-slate-700 bg-slate-900 px-2 py-1 text-xs text-slate-200"
                  >
                    <option value="auto">智能调度（优先复用同规格）</option>
                    <option value="new">强制申请新运行时</option>
                    {runtimes.map((r) => (
                      <option key={r.id} value={r.id}>
                        指定：{r.display_name} ({r.accelerator || "CPU"})
                      </option>
                    ))}
                  </select>
                  <button
                    onClick={() => handleDeploy(p)}
                    disabled={deployingId === p.id}
                    className="inline-flex items-center gap-1 rounded bg-blue-600 px-3 py-1 font-medium text-white hover:bg-blue-500 disabled:opacity-50"
                  >
                    <Play className="h-3 w-3" />
                    {deployingId === p.id ? "调度中…" : "部署"}
                  </button>
                </div>
                ) : (
                  <span className="text-[11px] text-slate-500">只读视图（需 Operator 权限部署）</span>
                )}

                <div className="flex items-center gap-2">
                  <Link
                    href={`/projects/${p.id}`}
                    className="inline-flex items-center gap-1 rounded border border-slate-700 px-2.5 py-1 text-slate-300 hover:bg-slate-800"
                  >
                    控制室
                    <ArrowRight className="h-3 w-3" />
                  </Link>
                  {canOperate && (
                  <button
                    onClick={async () => {
                      if (!confirm(`确认删除项目 ${p.name}？`)) return;
                      try {
                        setError("");
                        await api.deleteProject(p.id);
                        await load();
                      } catch (err) {
                        setError(err instanceof Error ? err.message : "删除项目失败");
                      }
                    }}
                    className="rounded border border-rose-500/30 p-1.5 text-rose-400 hover:bg-rose-500/10"
                    title="删除项目"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                  )}
                </div>
              </div>
            </div>
          );
        })}
      </div>

      {/* Create Project Modal */}
      {showCreate && (
        <div className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-black/75 p-4 backdrop-blur-sm">
          <div className="my-8 w-full max-w-2xl rounded-xl border border-slate-700 bg-[#111827] p-6 shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <h2 className="text-base font-semibold text-slate-100">新建项目部署配方</h2>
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
            <form onSubmit={handleCreate} className="mt-4 space-y-4 text-xs">
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-slate-300">项目名称 *</label>
                  <input
                    required
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    placeholder="如：vLLM Qwen3 推理服务"
                    className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100 focus:border-blue-500 focus:outline-none"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-slate-300">工作负载类型</label>
                  <select
                    value={kind}
                    onChange={(e) => setKind(e.target.value as "JOB" | "SERVICE")}
                    className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                  >
                    <option value="JOB">JOB · 模型训练 / 微调 / 批处理脚本</option>
                    <option value="SERVICE">SERVICE · 常驻推理 API / Web 应用</option>
                  </select>
                </div>
              </div>

              <div>
                <label className="mb-1 block text-slate-300">简介</label>
                <input
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="一句话说明用途"
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                />
              </div>

              <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                <div>
                  <label className="mb-1 block text-slate-300">代码交付方式</label>
                  <select
                    value={sourceType}
                    onChange={(e) =>
                      setSourceType(e.target.value as "INLINE" | "GIT" | "UPLOAD")
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                  >
                    <option value="INLINE">内联 Python 脚本</option>
                    <option value="GIT">Git 仓库拉取</option>
                    <option value="UPLOAD">使用已上传目录文件</option>
                  </select>
                </div>
                <div>
                  <label className="mb-1 block text-slate-300">偏好算力加速器</label>
                  <select
                    value={preferredAccelerator}
                    onChange={(e) => setPreferredAccelerator(e.target.value)}
                    className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                  >
                    <option value="T4">NVIDIA T4 (16GB)</option>
                    <option value="L4">NVIDIA L4 (24GB)</option>
                    <option value="A100">NVIDIA A100 (40GB)</option>
                    <option value="H100">NVIDIA H100 (80GB)</option>
                    <option value="CPU">CPU Only</option>
                  </select>
                </div>
                <div className="flex items-end pb-2">
                  <label className="flex items-center gap-2 text-slate-300">
                    <input
                      type="checkbox"
                      checked={exclusiveRuntime}
                      onChange={(e) => setExclusiveRuntime(e.target.checked)}
                      className="accent-blue-500"
                    />
                    独占运行时（不与其他项目混部）
                  </label>
                </div>
              </div>

              {sourceType === "GIT" && (
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                  <div className="sm:col-span-2">
                    <label className="mb-1 block text-slate-300">Git 仓库地址</label>
                    <input
                      value={repoUrl}
                      onChange={(e) => setRepoUrl(e.target.value)}
                      placeholder="https://github.com/org/repo.git"
                      className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 font-mono text-slate-100"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-slate-300">分支</label>
                    <input
                      value={branch}
                      onChange={(e) => setBranch(e.target.value)}
                      className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 font-mono text-slate-100"
                    />
                  </div>
                </div>
              )}

              {sourceType === "INLINE" && (
                <div>
                  <label className="mb-1 block text-slate-300">内联脚本（写入 main.py）</label>
                  <textarea
                    rows={5}
                    value={inlineScript}
                    onChange={(e) => setInlineScript(e.target.value)}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 p-3 font-mono text-[11px] text-slate-100"
                  />
                </div>
              )}

              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-slate-300">依赖安装命令（可选）</label>
                  <input
                    value={installCmd}
                    onChange={(e) => setInstallCmd(e.target.value)}
                    placeholder="如：pip install -r requirements.txt"
                    className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-slate-300">启动命令 *</label>
                  <input
                    required
                    value={startCmd}
                    onChange={(e) => setStartCmd(e.target.value)}
                    placeholder="如：python3 -u train.py"
                    className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 font-mono text-slate-100"
                  />
                </div>
              </div>

              {kind === "SERVICE" ? (
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <div>
                    <label className="mb-1 block text-slate-300">监听端口（健康探活）</label>
                    <input
                      value={healthPort}
                      onChange={(e) => setHealthPort(e.target.value)}
                      className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 font-mono text-slate-100"
                    />
                  </div>
                  <div className="flex items-end pb-2">
                    <label className="flex items-center gap-2 text-slate-300">
                      <input
                        type="checkbox"
                        checked={enableTunnel}
                        onChange={(e) => setEnableTunnel(e.target.checked)}
                        className="accent-blue-500"
                      />
                      自动拉起 Cloudflare Tunnel 暴露公网 URL
                    </label>
                  </div>
                </div>
              ) : (
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <div>
                    <label className="mb-1 block text-slate-300">Checkpoint 本地子目录</label>
                    <input
                      value={checkpointDir}
                      onChange={(e) => setCheckpointDir(e.target.value)}
                      placeholder="如：checkpoints"
                      className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 font-mono text-slate-100"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-slate-300">远端同步目标（Drive / S3 / GCS）</label>
                    <input
                      value={checkpointUri}
                      onChange={(e) => setCheckpointUri(e.target.value)}
                      placeholder="/content/drive/MyDrive/ckpts 或 s3://bucket/path"
                      className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 font-mono text-slate-100"
                    />
                  </div>
                </div>
              )}

              <div>
                <label className="mb-1 block text-slate-300">
                  加密环境变量 / Secrets（每行 KEY=VALUE，Fernet 加密落库）
                </label>
                <textarea
                  rows={3}
                  value={envText}
                  onChange={(e) => setEnvText(e.target.value)}
                  placeholder={"HF_TOKEN=hf_xxxx\nWANDB_API_KEY=xxxx"}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 p-2.5 font-mono text-[11px] text-slate-100"
                />
              </div>

              <div className="flex justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={() => setShowCreate(false)}
                  className="rounded-lg border border-slate-700 px-4 py-2 text-slate-300 hover:bg-slate-800"
                >
                  取消
                </button>
                <button
                  type="submit"
                  className="rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-500"
                >
                  保存项目配方
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
