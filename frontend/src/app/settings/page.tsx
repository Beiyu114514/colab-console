"use client";

import React, { useCallback, useEffect, useState } from "react";
import { Bell, CheckCircle2, KeyRound, Lock, Plus, Shield, Trash2 } from "lucide-react";
import { api, formatTier } from "@/lib/api";
import type { AlertEvent, AlertRule, SystemStatus } from "@/lib/types";
import { useConsoleEvents } from "@/components/AppShell";
import { useAuth } from "@/components/AuthProvider";
import { StatusBadge } from "@/components/StatusBadge";

export default function SettingsPage() {
  const { user, hasRole } = useAuth();
  const { setSystemStatus } = useConsoleEvents();
  const isAdmin = hasRole("admin");

  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [rules, setRules] = useState<AlertRule[]>([]);
  const [events, setEvents] = useState<AlertEvent[]>([]);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  // Password change form
  const [curPwd, setCurPwd] = useState("");
  const [newPwd, setNewPwd] = useState("");
  const [confirmPwd, setConfirmPwd] = useState("");

  // New alert rule form
  const [ruleName, setRuleName] = useState("");
  const [ruleType, setRuleType] = useState<AlertRule["rule_type"]>("GPU_MEM_HIGH");
  const [threshold, setThreshold] = useState("90");
  const [webhookUrl, setWebhookUrl] = useState("");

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
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载设置失败");
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const handleModeSwitch = async (mode: "mock" | "live") => {
    setError("");
    setNotice("");
    try {
      const st = await api.switchMode(mode);
      setStatus(st);
      setSystemStatus(st);
      setNotice(`已切换至 ${mode.toUpperCase()} 模式`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "切换失败");
    }
  };

  const handleGoogleLogin = async () => {
    setError("");
    try {
      const { authorize_url } = await api.getGoogleLoginUrl();
      window.location.href = authorize_url;
    } catch (e) {
      setError(e instanceof Error ? e.message : "发起 OAuth 登录失败");
    }
  };

  const handleChangePassword = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setNotice("");
    if (newPwd.length < 8) {
      setError("新密码至少需要 8 位字符");
      return;
    }
    if (newPwd !== confirmPwd) {
      setError("两次输入的新密码不一致");
      return;
    }
    try {
      await api.changePassword({ current_password: curPwd, new_password: newPwd });
      setCurPwd("");
      setNewPwd("");
      setConfirmPwd("");
      setNotice("密码修改成功，其他设备的旧会话已自动失效");
    } catch (err) {
      setError(err instanceof Error ? err.message : "修改密码失败");
    }
  };

  const handleCreateRule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ruleName.trim()) return;
    setError("");
    try {
      await api.createAlertRule({
        name: ruleName,
        rule_type: ruleType,
        threshold: Number(threshold) || 90,
        webhook_url: webhookUrl,
        enabled: true,
      });
      setRuleName("");
      setWebhookUrl("");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "新增告警规则失败");
    }
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-slate-100">
          账号安全、告警与 Google Colab API 接入
        </h1>
        <p className="mt-1 text-sm text-slate-400">
          修改个人登录密码，管理 OAuth 2.0 认证模式与运行时失联/显存告警 Webhook
        </p>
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

      {/* Personal Password Security */}
      <div className="rounded-xl border border-slate-800 bg-[#111827] p-5">
        <div className="mb-3 flex items-center justify-between">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
            <Lock className="h-4 w-4 text-cyan-400" />
            <span>修改我的控制台登录密码（@{user?.username}）</span>
          </div>
          <span className="font-mono text-xs text-slate-400">角色：{user?.role}</span>
        </div>
        <form
          onSubmit={handleChangePassword}
          className="grid grid-cols-1 gap-3 text-xs sm:grid-cols-4"
        >
          <input
            required
            type="password"
            value={curPwd}
            onChange={(e) => setCurPwd(e.target.value)}
            placeholder="当前密码"
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
          />
          <input
            required
            type="password"
            minLength={8}
            value={newPwd}
            onChange={(e) => setNewPwd(e.target.value)}
            placeholder="新密码（至少 8 位）"
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
          />
          <input
            required
            type="password"
            minLength={8}
            value={confirmPwd}
            onChange={(e) => setConfirmPwd(e.target.value)}
            placeholder="确认新密码"
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
          />
          <button
            type="submit"
            className="rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-500"
          >
            更新密码并刷新会话
          </button>
        </form>
      </div>

      {/* OAuth & Provider Mode Card */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <div className="rounded-xl border border-slate-800 bg-[#111827] p-5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <KeyRound className="h-4 w-4 text-blue-400" />
              <span>Colab API 连接模式与 OAuth 2.0</span>
            </div>
            {!isAdmin && (
              <span className="text-[11px] text-slate-500">仅 Admin 可修改</span>
            )}
          </div>
          <div className="mt-4 space-y-3 text-xs">
            <div className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-900/60 p-3">
              <div>
                <div className="text-slate-400">当前接入模式</div>
                <div className="mt-0.5 font-mono text-sm font-semibold text-slate-100">
                  {status?.mode === "live"
                    ? "LIVE (colaboratory.googleapis.com)"
                    : "MOCK (本地沙箱模式)"}
                </div>
              </div>
              {isAdmin && (
                <div className="flex items-center gap-2">
                  <button
                    onClick={() => handleModeSwitch("mock")}
                    className={`rounded-lg px-3 py-1.5 font-medium ${
                      status?.mode === "mock"
                        ? "bg-amber-500/20 text-amber-200 ring-1 ring-amber-500/40"
                        : "border border-slate-700 text-slate-300 hover:bg-slate-800"
                    }`}
                  >
                    Sandbox
                  </button>
                  <button
                    onClick={() => handleModeSwitch("live")}
                    className={`rounded-lg px-3 py-1.5 font-medium ${
                      status?.mode === "live"
                        ? "bg-emerald-500/20 text-emerald-200 ring-1 ring-emerald-500/40"
                        : "border border-slate-700 text-slate-300 hover:bg-slate-800"
                    }`}
                  >
                    Live API
                  </button>
                </div>
              )}
            </div>

            <div className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-900/60 p-3">
              <div>
                <div className="text-slate-400">当前绑定的 Colab 账号</div>
                <div className="mt-0.5 font-medium text-slate-100">
                  {status?.account_email || "未绑定"}{" "}
                  {status && (
                    <span className="ml-1 text-slate-400">
                      ({formatTier(status.subscription_tier)})
                    </span>
                  )}
                </div>
              </div>
              {isAdmin && (
                <button
                  onClick={handleGoogleLogin}
                  className="rounded-lg bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500"
                >
                  Google OAuth 登录
                </button>
              )}
            </div>
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 text-xs">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
            <Shield className="h-4 w-4 text-emerald-400" />
            <span>公网部署与真实 Colab API 接入要点</span>
          </div>
          <ol className="mt-3 space-y-2 text-slate-300">
            <li className="flex items-start gap-2">
              <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-blue-400" />
              <span>
                公网必须通过 Nginx / Caddy 配置 HTTPS，并在 <span className="font-mono">.env</span> 中开启{" "}
                <span className="font-mono text-cyan-300">COOKIE_SECURE=true</span>
              </span>
            </li>
            <li className="flex items-start gap-2">
              <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-blue-400" />
              <span>
                将前端公网域名写入 <span className="font-mono">FRONTEND_URL</span> 与{" "}
                <span className="font-mono">CORS_ALLOW_ORIGINS</span>
              </span>
            </li>
            <li className="flex items-start gap-2">
              <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-blue-400" />
              <span>
                在 GCP 启用 <span className="font-mono">colaboratory.googleapis.com</span> 并配置 OAuth 回调地址至公网 HTTPS 域名
              </span>
            </li>
            <li className="flex items-start gap-2">
              <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-blue-400" />
              <span>
                连续 5 次输错密码自动触发 60s 登录锁定，防止公网暴力破解
              </span>
            </li>
          </ol>
        </div>
      </div>

      {/* Alert Rules */}
      <div className="rounded-xl border border-slate-800 bg-[#111827] p-5">
        <div className="mb-4 flex items-center justify-between">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
            <Bell className="h-4 w-4 text-amber-400" />
            <span>告警规则配置（支持飞书 / 钉钉 / 通用 JSON Webhook）</span>
          </div>
          {!isAdmin && <span className="text-xs text-slate-500">仅 Admin 可编辑</span>}
        </div>

        {isAdmin && (
          <form
            onSubmit={handleCreateRule}
            className="mb-4 grid grid-cols-1 gap-2 rounded-lg border border-slate-800 bg-slate-900/50 p-3 text-xs sm:grid-cols-5"
          >
            <input
              required
              value={ruleName}
              onChange={(e) => setRuleName(e.target.value)}
              placeholder="规则名称"
              className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
            />
            <select
              value={ruleType}
              onChange={(e) => setRuleType(e.target.value as AlertRule["rule_type"])}
              className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
            >
              <option value="GPU_MEM_HIGH">GPU 显存超阈值 (%)</option>
              <option value="RUNTIME_LOST">运行时失联 / 404 回收</option>
              <option value="JOB_FAILED">部署任务异常退出</option>
              <option value="HEALTH_FAILED">服务健康检查失败</option>
            </select>
            <input
              type="number"
              value={threshold}
              onChange={(e) => setThreshold(e.target.value)}
              placeholder="阈值"
              className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
            />
            <input
              value={webhookUrl}
              onChange={(e) => setWebhookUrl(e.target.value)}
              placeholder="Webhook URL（可选）"
              className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
            />
            <button
              type="submit"
              className="inline-flex items-center justify-center gap-1 rounded bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500"
            >
              <Plus className="h-3.5 w-3.5" />
              添加规则
            </button>
          </form>
        )}

        <div className="space-y-2 text-xs">
          {rules.map((r) => (
            <div
              key={r.id}
              className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-800 bg-slate-900/40 px-4 py-3"
            >
              <div>
                <div className="font-medium text-slate-100">{r.name}</div>
                <div className="mt-0.5 font-mono text-[11px] text-slate-400">
                  {r.rule_type} · 阈值 {r.threshold}
                  {r.webhook_url ? ` · Webhook: ${r.webhook_url}` : " · 仅面板内记录"}
                </div>
              </div>
              <div className="flex items-center gap-3">
                {isAdmin ? (
                  <>
                    <label className="flex items-center gap-1.5 text-slate-300">
                      <input
                        type="checkbox"
                        checked={r.enabled}
                        onChange={async (e) => {
                          try {
                            setError("");
                            await api.updateAlertRule(r.id, { enabled: e.target.checked });
                            await load();
                          } catch (err) {
                            setError(err instanceof Error ? err.message : "更新告警规则失败");
                          }
                        }}
                        className="accent-blue-500"
                      />
                      启用
                    </label>
                    <button
                      onClick={async () => {
                        try {
                          setError("");
                          await api.deleteAlertRule(r.id);
                          await load();
                        } catch (err) {
                          setError(err instanceof Error ? err.message : "删除告警规则失败");
                        }
                      }}
                      className="rounded border border-rose-500/30 p-1 text-rose-400 hover:bg-rose-500/10"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </>
                ) : (
                  <span className={r.enabled ? "text-emerald-400" : "text-slate-500"}>
                    {r.enabled ? "已启用" : "已停用"}
                  </span>
                )}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Alert Event History */}
      <div className="rounded-xl border border-slate-800 bg-[#111827] p-5 text-xs">
        <h2 className="mb-3 text-sm font-semibold text-slate-100">历史告警事件</h2>
        {events.length === 0 ? (
          <div className="py-6 text-center text-slate-500">暂无告警触发记录</div>
        ) : (
          <div className="space-y-2">
            {events.map((ev) => (
              <div
                key={ev.id}
                className="flex items-start justify-between gap-3 rounded-lg border border-slate-800 bg-slate-900/50 p-3"
              >
                <div>
                  <div className="flex items-center gap-2">
                    <StatusBadge value={ev.severity} pulse={false} />
                    <span className="font-medium text-slate-200">{ev.title}</span>
                  </div>
                  <div className="mt-1 text-slate-400">{ev.detail}</div>
                </div>
                <span className="shrink-0 font-mono text-[11px] text-slate-500">
                  {new Date(ev.created_at).toLocaleString()}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
