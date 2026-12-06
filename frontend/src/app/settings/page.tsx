"use client";

import React, { Suspense, useCallback, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import {
  AlertCircle,
  Bell,
  CheckCircle2,
  KeyRound,
  Lock,
  Plus,
  Shield,
  Trash2,
} from "lucide-react";
import { toast } from "sonner";
import { api, formatTier } from "@/lib/api";
import type { AlertEvent, AlertRule, SystemStatus } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useConsoleEvents } from "@/components/AppShell";
import { useAuth } from "@/components/AuthProvider";
import { ConfirmDialog } from "@/components/ConfirmDialog";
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

type SettingsTab = "integration" | "alerts" | "security";

const RULE_TYPE_LABELS: Record<AlertRule["rule_type"], string> = {
  GPU_MEM_HIGH: "GPU 显存超阈值 (%)",
  RUNTIME_LOST: "运行时失联 / 404 回收",
  JOB_FAILED: "部署任务异常退出",
  HEALTH_FAILED: "服务健康检查失败",
  CCU_BALANCE_LOW: "计算点数余额低于阈值 (CU)",
  CCU_BURN_RATE_HIGH: "计算点数消耗速率超阈值 (CU/h)",
  CCU_DAILY_USAGE_HIGH: "24h 计算点数累计用量超阈值 (CU)",
};

const RULE_TYPE_DEFAULTS: Record<AlertRule["rule_type"], { threshold: string; unit: string }> = {
  GPU_MEM_HIGH: { threshold: "90", unit: "%" },
  RUNTIME_LOST: { threshold: "1", unit: "次" },
  JOB_FAILED: { threshold: "1", unit: "次" },
  HEALTH_FAILED: { threshold: "1", unit: "次" },
  CCU_BALANCE_LOW: { threshold: "20", unit: "CU" },
  CCU_BURN_RATE_HIGH: { threshold: "15", unit: "CU/h" },
  CCU_DAILY_USAGE_HIGH: { threshold: "50", unit: "CU" },
};

function parseTab(raw: string | null): SettingsTab {
  if (raw === "alerts" || raw === "security" || raw === "integration") return raw;
  return "integration";
}

function SettingsContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const activeTab = parseTab(searchParams.get("tab"));

  const { user, hasRole } = useAuth();
  const { setSystemStatus, refreshSystemStatus } = useConsoleEvents();
  const isAdmin = hasRole("admin");

  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [rules, setRules] = useState<AlertRule[]>([]);
  const [events, setEvents] = useState<AlertEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  // Mode switch confirmation
  const [pendingMode, setPendingMode] = useState<"mock" | "live" | null>(null);
  const [switchingMode, setSwitchingMode] = useState(false);

  // Password change form
  const [curPwd, setCurPwd] = useState("");
  const [newPwd, setNewPwd] = useState("");
  const [confirmPwd, setConfirmPwd] = useState("");
  const [pwdError, setPwdError] = useState("");
  const [savingPwd, setSavingPwd] = useState(false);

  // Alert rule creation dialog
  const [showAddRule, setShowAddRule] = useState(false);
  const [ruleName, setRuleName] = useState("");
  const [ruleType, setRuleType] = useState<AlertRule["rule_type"]>("GPU_MEM_HIGH");
  const [threshold, setThreshold] = useState("90");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [ruleModalError, setRuleModalError] = useState("");
  const [savingRule, setSavingRule] = useState(false);

  // Delete alert rule confirmation
  const [deleteRuleTarget, setDeleteRuleTarget] = useState<AlertRule | null>(null);
  const [deletingRule, setDeletingRule] = useState(false);

  const load = useCallback(async () => {
    try {
      const [st, rls, evs] = await Promise.all([
        api.getAuthStatus(),
        api.listAlertRules(),
        api.listAlertEvents(30),
      ]);
      setStatus(st);
      setRules(rls);
      setEvents(evs);
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载设置失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const handleTabChange = (next: string) => {
    router.replace(`/settings?tab=${next}`, { scroll: false });
  };

  const handleConfirmModeSwitch = async () => {
    if (!pendingMode) return;
    setSwitchingMode(true);
    setError("");
    try {
      const st = await api.switchMode(pendingMode);
      setStatus(st);
      setSystemStatus(st);
      void refreshSystemStatus();
      toast.success(`已切换至 ${pendingMode.toUpperCase()} 模式`);
      setPendingMode(null);
    } catch (e) {
      const msg = e instanceof Error ? e.message : "切换失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setSwitchingMode(false);
    }
  };

  const handleGoogleLogin = async () => {
    setError("");
    try {
      const { authorize_url } = await api.getGoogleLoginUrl();
      window.location.href = authorize_url;
    } catch (e) {
      const msg = e instanceof Error ? e.message : "发起 OAuth 登录失败";
      setError(msg);
      toast.error(msg);
    }
  };

  const handleChangePassword = async (e: React.FormEvent) => {
    e.preventDefault();
    setPwdError("");
    if (newPwd.length < 8) {
      setPwdError("新密码至少需要 8 位字符");
      return;
    }
    if (newPwd !== confirmPwd) {
      setPwdError("两次输入的新密码不一致");
      return;
    }
    setSavingPwd(true);
    try {
      await api.changePassword({ current_password: curPwd, new_password: newPwd });
      setCurPwd("");
      setNewPwd("");
      setConfirmPwd("");
      toast.success("密码修改成功，其他设备的旧会话已自动失效");
    } catch (err) {
      setPwdError(err instanceof Error ? err.message : "修改密码失败");
    } finally {
      setSavingPwd(false);
    }
  };

  const handleCreateRule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ruleName.trim()) return;
    setRuleModalError("");
    setSavingRule(true);
    try {
      await api.createAlertRule({
        name: ruleName.trim(),
        rule_type: ruleType,
        threshold:
          threshold.trim() !== "" && Number.isFinite(Number(threshold))
            ? Number(threshold)
            : Number(RULE_TYPE_DEFAULTS[ruleType].threshold),
        webhook_url: webhookUrl.trim(),
        enabled: true,
      });
      toast.success(`告警规则「${ruleName.trim()}」已添加`);
      setRuleName("");
      setWebhookUrl("");
      setShowAddRule(false);
      await load();
    } catch (err) {
      setRuleModalError(err instanceof Error ? err.message : "新增告警规则失败");
    } finally {
      setSavingRule(false);
    }
  };

  const handleConfirmDeleteRule = async () => {
    if (!deleteRuleTarget) return;
    setDeletingRule(true);
    try {
      await api.deleteAlertRule(deleteRuleTarget.id);
      toast.success(`已删除告警规则「${deleteRuleTarget.name}」`);
      setDeleteRuleTarget(null);
      await load();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "删除告警规则失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setDeletingRule(false);
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title="告警与接入设置"
        description="统一管理 Google Colab API 接入模式、OAuth 2.0 绑定、告警 Webhook 规则与个人账号安全"
      />

      {error && (
        <Alert variant="destructive">
          <AlertCircle className="size-4" />
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      <Tabs value={activeTab} onValueChange={handleTabChange}>
        <TabsList>
          <TabsTrigger value="integration">
            <KeyRound className="size-3.5" />
            Colab API 接入
          </TabsTrigger>
          <TabsTrigger value="alerts" className="tabular-nums">
            <Bell className="size-3.5" />
            告警规则与历史 ({rules.length})
          </TabsTrigger>
          <TabsTrigger value="security">
            <Lock className="size-3.5" />
            账号安全
          </TabsTrigger>
        </TabsList>

        {/* Tab 1: Integration & OAuth */}
        <TabsContent value="integration" className="space-y-6">
          {loading ? (
            <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
              <Skeleton className="h-56 w-full" />
              <Skeleton className="h-56 w-full" />
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
              <Card>
                <CardHeader className="flex flex-row items-start justify-between space-y-0">
                  <div className="space-y-1">
                    <CardTitle>Colab API 连接模式与 OAuth 2.0</CardTitle>
                    <CardDescription>
                      在本地 Sandbox 模拟与真实 Google Colab API 之间切换
                    </CardDescription>
                  </div>
                  {!isAdmin && <Badge variant="secondary">仅 Admin 可修改</Badge>}
                </CardHeader>
                <CardContent className="space-y-3 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border bg-background/60 p-3.5">
                    <div className="space-y-1">
                      <div className="text-muted-foreground">当前接入模式</div>
                      <div className="flex items-center gap-2 font-mono text-sm font-semibold text-foreground">
                        <Badge
                          variant={
                            !status ? "secondary" : status.mode === "live" ? "success" : "warning"
                          }
                          className="font-mono uppercase"
                        >
                          {status?.mode ?? "未知"}
                        </Badge>
                        <span>
                          {!status
                            ? "未能获取接入状态"
                            : status.mode === "live"
                            ? "colaboratory.googleapis.com"
                            : "本地沙箱模式"}
                        </span>
                      </div>
                    </div>
                    {isAdmin && (
                      <div className="inline-flex items-center rounded-md border bg-muted/50 p-0.5">
                        <Button
                          variant={status?.mode === "mock" ? "secondary" : "ghost"}
                          size="sm"
                          className={cn("h-7 px-3", status?.mode === "mock" && "disabled:opacity-100")}
                          disabled={!status || status.mode === "mock"}
                          aria-pressed={status?.mode === "mock"}
                          onClick={() => setPendingMode("mock")}
                        >
                          Sandbox
                        </Button>
                        <Button
                          variant={status?.mode === "live" ? "secondary" : "ghost"}
                          size="sm"
                          className={cn("h-7 px-3", status?.mode === "live" && "disabled:opacity-100")}
                          disabled={!status || status.mode === "live"}
                          aria-pressed={status?.mode === "live"}
                          onClick={() => setPendingMode("live")}
                        >
                          Live API
                        </Button>
                      </div>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border bg-background/60 p-3.5">
                    <div className="space-y-1">
                      <div className="text-muted-foreground">已绑定的 Colab 账号</div>
                      <div className="flex flex-wrap items-center gap-2 font-medium text-foreground">
                        <span>{status?.account_email || "未绑定"}</span>
                        {status && (
                          <Badge variant="outline">
                            {formatTier(status.subscription_tier)}
                          </Badge>
                        )}
                      </div>
                    </div>
                    {isAdmin && (
                      <Button size="sm" onClick={handleGoogleLogin}>
                        Google OAuth 登录
                      </Button>
                    )}
                  </div>
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <div className="flex items-center gap-2">
                    <Shield className="size-4 text-emerald-400" />
                    <CardTitle>公网部署与真实 API 接入要点</CardTitle>
                  </div>
                  <CardDescription>生产环境安全运行检查清单</CardDescription>
                </CardHeader>
                <CardContent>
                  <ol className="space-y-2.5 text-xs text-muted-foreground">
                    <li className="flex items-start gap-2.5">
                      <CheckCircle2 className="mt-0.5 size-3.5 shrink-0 text-emerald-400" />
                      <span className="text-pretty">
                        公网必须通过 Nginx / Caddy 配置 HTTPS，并在{" "}
                        <span className="font-mono text-foreground">.env</span> 中开启{" "}
                        <span className="font-mono text-foreground">COOKIE_SECURE=true</span>
                      </span>
                    </li>
                    <li className="flex items-start gap-2.5">
                      <CheckCircle2 className="mt-0.5 size-3.5 shrink-0 text-emerald-400" />
                      <span className="text-pretty">
                        将前端公网域名写入{" "}
                        <span className="font-mono text-foreground">FRONTEND_URL</span> 与{" "}
                        <span className="font-mono text-foreground">CORS_ALLOW_ORIGINS</span>
                      </span>
                    </li>
                    <li className="flex items-start gap-2.5">
                      <CheckCircle2 className="mt-0.5 size-3.5 shrink-0 text-emerald-400" />
                      <span className="text-pretty">
                        在 GCP 启用{" "}
                        <span className="font-mono text-foreground">
                          colaboratory.googleapis.com
                        </span>{" "}
                        并将 OAuth 回调地址配置至公网 HTTPS 域名
                      </span>
                    </li>
                    <li className="flex items-start gap-2.5">
                      <CheckCircle2 className="mt-0.5 size-3.5 shrink-0 text-emerald-400" />
                      <span className="text-pretty">
                        连续 5 次输错密码将自动触发 60s 登录锁定，防止公网暴力破解
                      </span>
                    </li>
                  </ol>
                </CardContent>
              </Card>
            </div>
          )}
        </TabsContent>

        {/* Tab 2: Alert Rules & Event History */}
        <TabsContent value="alerts" className="space-y-6">
          <Card>
            <CardHeader className="flex flex-col gap-3 border-b sm:flex-row sm:items-center sm:justify-between">
              <div className="space-y-1">
                <CardTitle>告警规则配置</CardTitle>
                <CardDescription>
                  支持飞书、钉钉或任意通用 JSON Webhook 推送运行时与任务异常通知
                </CardDescription>
              </div>
              {isAdmin ? (
                <Button
                  size="sm"
                  onClick={() => {
                    setRuleModalError("");
                    setShowAddRule(true);
                  }}
                >
                  <Plus className="size-3.5" />
                  添加规则
                </Button>
              ) : (
                <Badge variant="secondary">仅 Admin 可编辑</Badge>
              )}
            </CardHeader>
            <CardContent className="pt-4">
              {loading ? (
                <div className="space-y-2.5">
                  <Skeleton className="h-14 w-full" />
                  <Skeleton className="h-14 w-full" />
                </div>
              ) : rules.length === 0 ? (
                <EmptyState
                  compact
                  icon={<Bell className="size-4" />}
                  title="尚未配置告警规则"
                  description="添加显存超限、运行时失联或任务失败告警规则，可选配 Webhook 通知。"
                />
              ) : (
                <div className="space-y-2.5">
                  {rules.map((r) => (
                    <div
                      key={r.id}
                      className="flex flex-wrap items-center justify-between gap-3 rounded-md border bg-background/60 px-4 py-3 text-xs"
                    >
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-medium text-foreground">{r.name}</span>
                          <Badge variant="outline" className="font-mono text-[10px]">
                            {r.rule_type}
                          </Badge>
                        </div>
                        <div className="truncate font-mono text-[11px] tabular-nums text-muted-foreground">
                          阈值 {r.threshold} {RULE_TYPE_DEFAULTS[r.rule_type]?.unit ?? ""}
                          {r.webhook_url ? ` · Webhook: ${r.webhook_url}` : " · 仅面板内记录"}
                        </div>
                      </div>

                      <div className="flex items-center gap-3">
                        {isAdmin ? (
                          <>
                            <div className="flex items-center gap-2">
                              <Switch
                                checked={r.enabled}
                                aria-label={`${r.enabled ? "停用" : "启用"}规则 ${r.name}`}
                                onCheckedChange={async (checked) => {
                                  try {
                                    setError("");
                                    await api.updateAlertRule(r.id, { enabled: checked });
                                    toast.success(
                                      checked
                                        ? `已启用规则「${r.name}」`
                                        : `已停用规则「${r.name}」`
                                    );
                                    await load();
                                  } catch (err) {
                                    const msg =
                                      err instanceof Error
                                        ? err.message
                                        : "更新告警规则失败";
                                    setError(msg);
                                    toast.error(msg);
                                  }
                                }}
                              />
                              <span className="text-xs text-muted-foreground">
                                {r.enabled ? "启用" : "停用"}
                              </span>
                            </div>
                            <Button
                              variant="outline"
                              size="icon-sm"
                              className="size-7 text-red-400 hover:border-destructive/40 hover:bg-destructive/10 hover:text-red-300"
                              aria-label={`删除告警规则 ${r.name}`}
                              onClick={() => setDeleteRuleTarget(r)}
                            >
                              <Trash2 className="size-3.5" />
                            </Button>
                          </>
                        ) : (
                          <Badge variant={r.enabled ? "success" : "secondary"}>
                            {r.enabled ? "已启用" : "已停用"}
                          </Badge>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="border-b">
              <CardTitle>历史告警事件</CardTitle>
              <CardDescription>最近 30 条告警触发与 Webhook 投递记录</CardDescription>
            </CardHeader>
            <CardContent className="p-0">
              {loading ? (
                <div className="space-y-3 p-5">
                  <Skeleton className="h-10 w-full" />
                  <Skeleton className="h-10 w-full" />
                </div>
              ) : events.length === 0 ? (
                <div className="p-5">
                  <EmptyState
                    compact
                    icon={<Bell className="size-4" />}
                    title="暂无告警触发记录"
                    description="当运行时失联、显存超限或任务异常退出时，事件会记录在此处。"
                  />
                </div>
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow className="hover:bg-transparent">
                      <TableHead className="pl-5">级别</TableHead>
                      <TableHead>标题与详情</TableHead>
                      <TableHead>类型</TableHead>
                      <TableHead className="pr-5 text-right">触发时间</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {events.map((ev) => (
                      <TableRow key={ev.id}>
                        <TableCell className="pl-5">
                          <StatusBadge value={ev.severity} showDot={false} />
                        </TableCell>
                        <TableCell>
                          <div className="font-medium text-foreground">{ev.title}</div>
                          {ev.detail && (
                            <div className="mt-0.5 text-[11px] text-muted-foreground text-pretty">
                              {ev.detail}
                            </div>
                          )}
                        </TableCell>
                        <TableCell className="font-mono text-muted-foreground">
                          {ev.rule_type}
                        </TableCell>
                        <TableCell className="pr-5 text-right font-mono tabular-nums text-muted-foreground">
                          {new Date(ev.created_at).toLocaleString()}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )}
            </CardContent>
          </Card>
        </TabsContent>

        {/* Tab 3: Personal Account Security */}
        <TabsContent value="security">
          <Card className="max-w-2xl">
            <CardHeader className="flex flex-row items-start justify-between space-y-0">
              <div className="space-y-1">
                <CardTitle>修改我的控制台登录密码</CardTitle>
                <CardDescription>
                  当前账号 <span className="font-mono text-foreground">@{user?.username}</span>
                  ，修改密码后其他设备的旧登录会话将自动失效
                </CardDescription>
              </div>
              {user && <StatusBadge value={user.role} showDot={false} />}
            </CardHeader>
            <CardContent className="space-y-4">
              {pwdError && (
                <Alert variant="destructive">
                  <AlertCircle className="size-4" />
                  <AlertDescription>{pwdError}</AlertDescription>
                </Alert>
              )}

              <form onSubmit={handleChangePassword} className="space-y-4">
                <div className="space-y-1.5">
                  <Label htmlFor="sec-cur-pwd">当前密码 *</Label>
                  <Input
                    id="sec-cur-pwd"
                    required
                    type="password"
                    autoComplete="current-password"
                    value={curPwd}
                    onChange={(e) => setCurPwd(e.target.value)}
                    placeholder="输入当前使用的密码"
                  />
                </div>
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <Label htmlFor="sec-new-pwd">新密码 *（至少 8 位）</Label>
                    <Input
                      id="sec-new-pwd"
                      required
                      type="password"
                      minLength={8}
                      autoComplete="new-password"
                      value={newPwd}
                      onChange={(e) => setNewPwd(e.target.value)}
                      placeholder="至少 8 位字符"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="sec-confirm-pwd">确认新密码 *</Label>
                    <Input
                      id="sec-confirm-pwd"
                      required
                      type="password"
                      minLength={8}
                      autoComplete="new-password"
                      value={confirmPwd}
                      onChange={(e) => setConfirmPwd(e.target.value)}
                      placeholder="再次输入新密码"
                    />
                  </div>
                </div>
                <div className="flex justify-end pt-1">
                  <Button type="submit" size="sm" disabled={savingPwd}>
                    {savingPwd ? "更新中…" : "更新密码并刷新会话"}
                  </Button>
                </div>
              </form>
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>

      {/* Add Alert Rule Dialog */}
      <Dialog
        open={showAddRule}
        onOpenChange={(open) => {
          if (savingRule && !open) return;
          setShowAddRule(open);
          if (!open) setRuleModalError("");
        }}
      >
        <DialogContent className="max-w-md" preventClose={savingRule}>
          <DialogHeader>
            <DialogTitle>添加告警规则</DialogTitle>
            <DialogDescription>
              配置触发条件与可选 Webhook 地址（支持飞书、钉钉及通用 JSON 回调）。
            </DialogDescription>
          </DialogHeader>

          {ruleModalError && (
            <Alert variant="destructive">
              <AlertCircle className="size-4" />
              <AlertDescription>{ruleModalError}</AlertDescription>
            </Alert>
          )}

          <form onSubmit={handleCreateRule} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="rule-name">规则名称 *</Label>
              <Input
                id="rule-name"
                required
                value={ruleName}
                onChange={(e) => setRuleName(e.target.value)}
                placeholder="例如：A100 显存告警"
              />
            </div>

            <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
              <div className="space-y-1.5 sm:col-span-2">
                <Label htmlFor="rule-type">规则类型</Label>
                <Select
                  value={ruleType}
                  onValueChange={(v) => {
                    const next = v as AlertRule["rule_type"];
                    setRuleType(next);
                    setThreshold(RULE_TYPE_DEFAULTS[next].threshold);
                  }}
                >
                  <SelectTrigger id="rule-type">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {(Object.keys(RULE_TYPE_LABELS) as AlertRule["rule_type"][]).map(
                      (key) => (
                        <SelectItem key={key} value={key}>
                          {RULE_TYPE_LABELS[key]}
                        </SelectItem>
                      )
                    )}
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="rule-threshold">
                  阈值 ({RULE_TYPE_DEFAULTS[ruleType].unit})
                </Label>
                <Input
                  id="rule-threshold"
                  type="number"
                  step="any"
                  min="0"
                  value={threshold}
                  onChange={(e) => setThreshold(e.target.value)}
                  className="font-mono tabular-nums"
                />
              </div>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="rule-webhook">Webhook URL（可选）</Label>
              <Input
                id="rule-webhook"
                value={webhookUrl}
                onChange={(e) => setWebhookUrl(e.target.value)}
                placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..."
                className="font-mono text-xs"
              />
            </div>

            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setShowAddRule(false)}
                disabled={savingRule}
              >
                取消
              </Button>
              <Button type="submit" size="sm" disabled={savingRule}>
                {savingRule ? "保存中…" : "保存规则"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Confirm Mode Switch */}
      <ConfirmDialog
        open={!!pendingMode}
        onOpenChange={(open) => {
          if (!open) setPendingMode(null);
        }}
        title={
          pendingMode === "live"
            ? "切换至真实 Google Colab Live API？"
            : "切换至本地 Sandbox 模拟模式？"
        }
        description={
          pendingMode === "live"
            ? "切换后，算力申请、文件与终端操作将直连真实的 Google Colab API，请确认已完成 Google OAuth 绑定。"
            : "切换至 Sandbox 模式后，新建的算力与部署将运行在本地模拟环境，不会消耗真实 Colab 额度。"
        }
        confirmLabel="确认切换"
        variant="default"
        busy={switchingMode}
        onConfirm={handleConfirmModeSwitch}
      />

      {/* Confirm Delete Alert Rule */}
      <ConfirmDialog
        open={!!deleteRuleTarget}
        onOpenChange={(open) => {
          if (!open) setDeleteRuleTarget(null);
        }}
        title="删除告警规则？"
        description={
          deleteRuleTarget
            ? `确认删除告警规则「${deleteRuleTarget.name}」？删除后将不再按该条件触发通知。`
            : ""
        }
        confirmLabel="确认删除"
        busy={deletingRule}
        onConfirm={handleConfirmDeleteRule}
      />
    </div>
  );
}

export default function SettingsPage() {
  return (
    <Suspense
      fallback={
        <div className="space-y-6">
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-64 w-full" />
        </div>
      }
    >
      <SettingsContent />
    </Suspense>
  );
}
