"use client";

import React, { Suspense, useEffect, useRef, useState } from "react";
import dynamic from "next/dynamic";
import { useSearchParams } from "next/navigation";
import { Play, RefreshCw, Terminal as TerminalIcon } from "lucide-react";
import { api } from "@/lib/api";
import type { RuntimeItem } from "@/lib/types";
import { useAuth } from "@/components/AuthProvider";
import type { TerminalHandle } from "@/components/TerminalPane";

const DynamicTerminalPane = dynamic(
  () => import("@/components/TerminalPane").then((m) => m.TerminalPane),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-[520px] items-center justify-center bg-[#090d16] text-xs text-slate-500">
        正在初始化 xterm.js 终端…
      </div>
    ),
  }
);

const QUICK_CMDS = [
  { label: "ls -la", cmd: "ls -la" },
  { label: "nvidia-smi", cmd: "nvidia-smi || echo 'No physical GPU (Sandbox)'" },
  { label: "ps aux", cmd: "ps aux | head -n 20" },
  { label: "df -h", cmd: "df -h" },
];

function TerminalContent() {
  const { hasRole } = useAuth();
  const canOperate = hasRole("operator");
  const searchParams = useSearchParams();
  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [rtId, setRtId] = useState(searchParams.get("rt") || "");
  const [connState, setConnState] = useState<"connecting" | "open" | "closed">("connecting");
  const termRef = useRef<TerminalHandle>(null);

  // Quick Python snippet runner
  const [pyCode, setPyCode] = useState(
    "import os, platform\nprint('Host:', platform.node(), 'Accelerator:', os.environ.get('COLAB_ACCELERATOR', 'N/A'))\nprint('Files in /content:', os.listdir('.'))"
  );
  const [pyOut, setPyOut] = useState("");
  const [runningPy, setRunningPy] = useState(false);

  useEffect(() => {
    if (!canOperate) return;
    api
      .listRuntimes()
      .then((rts) => {
        const ready = rts.filter((r) => r.status === "READY");
        setRuntimes(ready);
        setRtId((prev) => (prev && ready.some((r) => r.id === prev) ? prev : ready[0]?.id || ""));
      })
      .catch(() => {
        setRuntimes([]);
      });
  }, [canOperate]);

  if (!canOperate) {
    return (
      <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-6 text-sm text-amber-200">
        在线终端与代码执行需要 <span className="font-mono font-semibold">operator</span> 或{" "}
        <span className="font-mono font-semibold">admin</span> 角色权限。
      </div>
    );
  }

  const handleRunPython = async () => {
    if (!rtId) return;
    setRunningPy(true);
    try {
      const res = await api.executeCode(rtId, pyCode);
      setPyOut(
        [res.stdout, res.result, res.stderr, res.error_name ? `${res.error_name}: ${res.error_value}` : ""]
          .filter(Boolean)
          .join("\n") || "(无输出)"
      );
    } catch (e) {
      setPyOut(`Error: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setRunningPy(false);
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            在线终端与快速排错
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            双模终端桥接：Live 模式优先直连 /colab/tty，不可用时无缝降级至 Jupyter Kernel 交互 Shell
          </p>
        </div>

        <div className="flex items-center gap-2 text-xs">
          <select
            value={rtId}
            onChange={(e) => setRtId(e.target.value)}
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-slate-200"
          >
            {runtimes.map((r) => (
              <option key={r.id} value={r.id}>
                {r.display_name} ({r.accelerator || "CPU"})
              </option>
            ))}
          </select>
          <button
            onClick={() => termRef.current?.reconnect()}
            className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-slate-200 hover:bg-slate-800"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            重连
          </button>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
        <div className="rounded-xl border border-slate-800 bg-[#111827] lg:col-span-2">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-4 py-2.5 text-xs">
            <div className="flex items-center gap-2">
              <TerminalIcon className="h-4 w-4 text-cyan-400" />
              <span className="font-medium text-slate-200">WebSocket 交互终端</span>
              <span
                className={`rounded-full px-2 py-0.5 text-[10px] ${
                  connState === "open"
                    ? "bg-emerald-500/15 text-emerald-300"
                    : connState === "connecting"
                    ? "bg-amber-500/15 text-amber-300"
                    : "bg-rose-500/15 text-rose-300"
                }`}
              >
                {connState}
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {QUICK_CMDS.map((q) => (
                <button
                  key={q.label}
                  onClick={() => termRef.current?.sendCommand(q.cmd)}
                  className="rounded border border-slate-700 bg-slate-900 px-2 py-0.5 font-mono text-[11px] text-slate-300 hover:bg-slate-800"
                >
                  {q.label}
                </button>
              ))}
            </div>
          </div>
          {rtId ? (
            <DynamicTerminalPane
              ref={termRef}
              runtimeId={rtId}
              onStateChange={setConnState}
            />
          ) : (
            <div className="flex h-[520px] items-center justify-center text-xs text-slate-500">
              暂无可用的 READY 运行时
            </div>
          )}
        </div>

        {/* Quick Python Kernel Executor */}
        <div className="flex flex-col rounded-xl border border-slate-800 bg-[#111827] p-4">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-xs font-semibold text-slate-200">
              Jupyter Kernel 快速代码执行
            </h2>
            <button
              onClick={handleRunPython}
              disabled={runningPy || !rtId}
              className="inline-flex items-center gap-1 rounded bg-blue-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-blue-500 disabled:opacity-50"
            >
              <Play className="h-3 w-3" />
              {runningPy ? "执行中…" : "运行"}
            </button>
          </div>
          <textarea
            rows={8}
            value={pyCode}
            onChange={(e) => setPyCode(e.target.value)}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 p-3 font-mono text-xs text-slate-100 focus:border-blue-500 focus:outline-none"
          />
          <div className="mt-3 text-[11px] font-medium text-slate-400">执行输出</div>
          <pre className="mt-1.5 flex-1 overflow-auto rounded-lg border border-slate-800 bg-[#090d16] p-3 font-mono text-xs text-emerald-300 whitespace-pre-wrap">
            {pyOut || "点击「运行」测试当前运行时的 Jupyter Kernel 通道"}
          </pre>
        </div>
      </div>
    </div>
  );
}

export default function TerminalPage() {
  return (
    <Suspense fallback={<div className="text-sm text-slate-400">加载在线终端…</div>}>
      <TerminalContent />
    </Suspense>
  );
}
