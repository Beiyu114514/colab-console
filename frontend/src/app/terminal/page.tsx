"use client";

import React, { Suspense, useCallback, useEffect, useRef, useState } from "react";
import dynamic from "next/dynamic";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import {
  AlertCircle,
  Cpu,
  Eraser,
  Lock,
  Play,
  RefreshCw,
  Terminal as TerminalIcon,
} from "lucide-react";
import { api } from "@/lib/api";
import type { RuntimeItem } from "@/lib/types";
import { useAuth } from "@/components/AuthProvider";
import { EmptyState } from "@/components/EmptyState";
import { PageHeader } from "@/components/PageHeader";
import { StatusBadge } from "@/components/StatusBadge";
import type { TerminalHandle } from "@/components/TerminalPane";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";

const DynamicTerminalPane = dynamic(
  () => import("@/components/TerminalPane").then((m) => m.TerminalPane),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-[520px] flex-col gap-3 rounded-b-lg bg-background p-4">
        <Skeleton className="h-4 w-56" />
        <Skeleton className="h-4 w-80" />
        <Skeleton className="h-4 w-44" />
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
  const [loadingRts, setLoadingRts] = useState(true);
  const [error, setError] = useState("");
  const [rtId, setRtId] = useState(searchParams.get("rt") || "");
  const [connState, setConnState] = useState<"connecting" | "open" | "closed">("connecting");
  const termRef = useRef<TerminalHandle>(null);

  const [pyCode, setPyCode] = useState(
    "import os, platform\nprint('Host:', platform.node(), 'Accelerator:', os.environ.get('COLAB_ACCELERATOR', 'N/A'))\nprint('Files in /content:', os.listdir('.'))"
  );
  const [pyOut, setPyOut] = useState("");
  const [runningPy, setRunningPy] = useState(false);

  const loadRuntimes = useCallback(async () => {
    if (!canOperate) {
      setLoadingRts(false);
      return;
    }
    setLoadingRts(true);
    try {
      const rts = await api.listRuntimes();
      const ready = rts.filter((r) => r.status === "READY");
      setRuntimes(ready);
      setRtId((prev) => (prev && ready.some((r) => r.id === prev) ? prev : ready[0]?.id || ""));
      setError("");
    } catch (e) {
      setRuntimes([]);
      setRtId("");
      setError(e instanceof Error ? e.message : "加载运行时列表失败");
    } finally {
      setLoadingRts(false);
    }
  }, [canOperate]);

  useEffect(() => {
    void loadRuntimes();
  }, [loadRuntimes]);

  if (!canOperate) {
    return (
      <div className="space-y-6">
        <PageHeader
          title="在线终端与快速排错"
          description="WebSocket 交互终端与 Jupyter Kernel 快速执行环境"
        />
        <EmptyState
          icon={<Lock className="size-5" />}
          title="权限不足"
          description={
            <>
              在线终端与代码执行需要 <span className="font-mono text-foreground">operator</span>{" "}
              或 <span className="font-mono text-foreground">admin</span> 角色权限。
            </>
          }
          action={
            <Button variant="outline" size="sm" asChild>
              <Link href="/">返回总览仪表盘</Link>
            </Button>
          }
        />
      </div>
    );
  }

  const handleRunPython = async () => {
    if (!rtId) return;
    setRunningPy(true);
    try {
      const res = await api.executeCode(rtId, pyCode);
      setPyOut(
        [
          res.stdout,
          res.result,
          res.stderr,
          res.error_name ? `${res.error_name}: ${res.error_value}` : "",
        ]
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
    <div className="space-y-6">
      <PageHeader
        title="在线终端与快速排错"
        description="双模终端桥接：Live 模式优先直连 /colab/tty，不可用时自动降级至 Jupyter Kernel 交互 Shell"
        actions={
          <>
            {runtimes.length > 0 && (
              <Select value={rtId} onValueChange={setRtId}>
                <SelectTrigger
                  aria-label="选择终端目标运行时"
                  className="h-8 w-[220px] text-xs"
                >
                  <SelectValue placeholder="选择运行时" />
                </SelectTrigger>
                <SelectContent>
                  {runtimes.map((r) => (
                    <SelectItem key={r.id} value={r.id}>
                      {r.display_name} ({r.accelerator || "CPU"})
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
            <Button
              variant="outline"
              size="sm"
              disabled={!rtId}
              onClick={() => termRef.current?.reconnect()}
            >
              <RefreshCw className="size-3.5" />
              重连
            </Button>
          </>
        }
      />

      {error && (
        <Alert variant="destructive">
          <AlertCircle className="size-4" />
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      {loadingRts ? (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
          <Skeleton className="h-[580px] lg:col-span-2" />
          <Skeleton className="h-[580px]" />
        </div>
      ) : !rtId ? (
        <EmptyState
          icon={<Cpu className="size-5" />}
          title={error ? "无法加载运行时列表" : "暂无可用的 READY 运行时"}
          description={
            error
              ? "请检查控制面后端服务状态后重试加载。"
              : "请先前往「算力池」申请并等待至少一个运行节点就绪，再连接交互终端。"
          }
          action={
            error ? (
              <Button variant="outline" size="sm" onClick={() => void loadRuntimes()}>
                <RefreshCw className="size-3.5" />
                重试加载
              </Button>
            ) : (
              <Button size="sm" asChild>
                <Link href="/runtimes">前往算力池</Link>
              </Button>
            )
          }
        />
      ) : (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
          <Card className="lg:col-span-2">
            <CardHeader className="flex flex-col gap-3 border-b py-3.5 sm:flex-row sm:items-center sm:justify-between">
              <div className="flex items-center gap-2">
                <TerminalIcon className="size-4 text-muted-foreground" />
                <CardTitle>WebSocket 交互终端</CardTitle>
                <StatusBadge value={connState} />
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {QUICK_CMDS.map((q) => (
                  <Button
                    key={q.label}
                    variant="outline"
                    size="sm"
                    className="h-7 px-2 font-mono text-[11px]"
                    disabled={connState !== "open"}
                    onClick={() => termRef.current?.sendCommand(q.cmd)}
                  >
                    {q.label}
                  </Button>
                ))}
              </div>
            </CardHeader>
            <CardContent className="p-0">
              <DynamicTerminalPane
                ref={termRef}
                runtimeId={rtId}
                onStateChange={setConnState}
              />
            </CardContent>
          </Card>

          <Card className="flex flex-col">
            <CardHeader className="flex flex-row items-center justify-between space-y-0 border-b py-3.5">
              <div className="space-y-1">
                <CardTitle>Jupyter Kernel 快速执行</CardTitle>
                <CardDescription>直接通过 Kernel 通道执行 Python 片段</CardDescription>
              </div>
              <Button
                size="sm"
                onClick={handleRunPython}
                disabled={runningPy || !rtId}
              >
                <Play className="size-3.5" />
                {runningPy ? "执行中…" : "运行"}
              </Button>
            </CardHeader>
            <CardContent className="flex flex-1 flex-col gap-3 pt-4">
              <div className="space-y-1.5">
                <Label htmlFor="quick-py-code">Python 代码</Label>
                <Textarea
                  id="quick-py-code"
                  rows={8}
                  value={pyCode}
                  onChange={(e) => setPyCode(e.target.value)}
                  className="font-mono text-xs"
                />
              </div>

              <div className="flex flex-1 flex-col space-y-1.5">
                <div className="flex items-center justify-between">
                  <Label>执行输出</Label>
                  {pyOut && (
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-6 px-2 text-xs text-muted-foreground"
                      onClick={() => setPyOut("")}
                    >
                      <Eraser className="size-3" />
                      清空
                    </Button>
                  )}
                </div>
                <pre
                  className={
                    pyOut
                      ? "min-h-[180px] flex-1 overflow-auto whitespace-pre-wrap rounded-md border bg-background p-3 font-mono text-xs text-emerald-400"
                      : "min-h-[180px] flex-1 overflow-auto whitespace-pre-wrap rounded-md border bg-background p-3 font-mono text-xs text-muted-foreground"
                  }
                >
                  {pyOut || "点击「运行」测试当前运行时的 Jupyter Kernel 通道"}
                </pre>
              </div>
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  );
}

export default function TerminalPage() {
  return (
    <Suspense
      fallback={
        <div className="space-y-6">
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-[520px] w-full" />
        </div>
      }
    >
      <TerminalContent />
    </Suspense>
  );
}
