"use client";

import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { Activity, Lock, ShieldCheck, UserPlus } from "lucide-react";
import { api, setUnauthorizedHandler } from "@/lib/api";
import type { ConsoleUser, UserRole } from "@/lib/types";

const ROLE_WEIGHT: Record<UserRole, number> = {
  viewer: 1,
  operator: 2,
  admin: 3,
};

interface AuthContextValue {
  user: ConsoleUser | null;
  setupRequired: boolean;
  loading: boolean;
  hasRole: (minRole: UserRole) => boolean;
  refreshAuth: () => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue>({
  user: null,
  setupRequired: false,
  loading: true,
  hasRole: () => false,
  refreshAuth: async () => {},
  logout: async () => {},
});

export function useAuth() {
  return useContext(AuthContext);
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<ConsoleUser | null>(null);
  const [setupRequired, setSetupRequired] = useState(false);
  const [loading, setLoading] = useState(true);
  const [authError, setAuthError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  // Login / Setup form fields
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");

  const refreshAuth = useCallback(async () => {
    try {
      const st = await api.getConsoleAuthStatus();
      setSetupRequired(st.setup_required);
      setUser(st.authenticated ? st.user : null);
      setAuthError("");
    } catch (e) {
      setAuthError(e instanceof Error ? e.message : "无法连接到控制面后端");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refreshAuth();
    setUnauthorizedHandler(() => {
      setUser(null);
    });
    return () => setUnauthorizedHandler(null);
  }, [refreshAuth]);

  const hasRole = useCallback(
    (minRole: UserRole) => {
      if (!user) return false;
      return (ROLE_WEIGHT[user.role] || 0) >= ROLE_WEIGHT[minRole];
    },
    [user]
  );

  const logout = useCallback(async () => {
    await api.logoutConsole();
    setUser(null);
    setPassword("");
  }, []);

  const handleSetup = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError("");
    if (password.length < 8) {
      setAuthError("管理员密码至少需要 8 位字符");
      return;
    }
    if (password !== confirmPassword) {
      setAuthError("两次输入的密码不一致");
      return;
    }
    setSubmitting(true);
    try {
      const res = await api.setupInitialAdmin({
        username: username.trim(),
        display_name: displayName.trim() || username.trim(),
        password,
      });
      setUser(res.user);
      setSetupRequired(false);
      setPassword("");
      setConfirmPassword("");
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "初始化失败");
    } finally {
      setSubmitting(false);
    }
  };

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError("");
    setSubmitting(true);
    try {
      const res = await api.loginConsole({
        username: username.trim(),
        password,
      });
      setUser(res.user);
      setPassword("");
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setSubmitting(false);
    }
  };

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#0b0f17] text-sm text-slate-400">
        正在验证控制台会话…
      </div>
    );
  }

  if (!user) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#0b0f17] px-4 py-12">
        <div className="w-full max-w-md rounded-2xl border border-slate-800 bg-[#111827] p-7 shadow-2xl">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-gradient-to-br from-blue-500 to-cyan-400 text-slate-950 shadow">
              <Activity className="h-5 w-5 stroke-[2.5]" />
            </div>
            <div>
              <h1 className="text-base font-semibold text-slate-100">Colab Console</h1>
              <p className="text-xs text-slate-400">
                {setupRequired
                  ? "首次公网部署引导 · 初始化超级管理员"
                  : "多用户安全控制面板登录"}
              </p>
            </div>
          </div>

          {setupRequired && (
            <div className="mt-4 rounded-lg border border-blue-500/30 bg-blue-500/10 p-3 text-xs text-blue-200">
              检测到当前控制面尚未创建任何账号。完成本次初始化后，注册引导接口将被永久锁定，后续成员仅可由管理员在后台创建。
            </div>
          )}

          {authError && (
            <div className="mt-4 rounded-lg border border-rose-500/30 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-300">
              {authError}
            </div>
          )}

          <form
            onSubmit={setupRequired ? handleSetup : handleLogin}
            className="mt-5 space-y-4 text-xs"
          >
            <div>
              <label className="mb-1.5 block font-medium text-slate-300">
                用户名（字母/数字/._-）
              </label>
              <input
                required
                autoFocus
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder={setupRequired ? "例如：admin" : "输入用户名"}
                className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2.5 text-sm text-slate-100 focus:border-blue-500 focus:outline-none"
              />
            </div>

            {setupRequired && (
              <div>
                <label className="mb-1.5 block font-medium text-slate-300">
                  显示名称（可选）
                </label>
                <input
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                  placeholder="例如：系统管理员"
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2.5 text-sm text-slate-100 focus:border-blue-500 focus:outline-none"
                />
              </div>
            )}

            <div>
              <label className="mb-1.5 block font-medium text-slate-300">
                密码 {setupRequired ? "（至少 8 位）" : ""}
              </label>
              <input
                required
                type="password"
                autoComplete={setupRequired ? "new-password" : "current-password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2.5 text-sm text-slate-100 focus:border-blue-500 focus:outline-none"
              />
            </div>

            {setupRequired && (
              <div>
                <label className="mb-1.5 block font-medium text-slate-300">
                  确认密码
                </label>
                <input
                  required
                  type="password"
                  autoComplete="new-password"
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  placeholder="再次输入密码"
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2.5 text-sm text-slate-100 focus:border-blue-500 focus:outline-none"
                />
              </div>
            )}

            <button
              type="submit"
              disabled={submitting}
              className="flex w-full items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-medium text-white transition hover:bg-blue-500 disabled:opacity-50"
            >
              {setupRequired ? (
                <>
                  <UserPlus className="h-4 w-4" />
                  {submitting ? "正在初始化…" : "创建管理员并进入控制台"}
                </>
              ) : (
                <>
                  <Lock className="h-4 w-4" />
                  {submitting ? "验证中…" : "登录控制面板"}
                </>
              )}
            </button>
          </form>

          <div className="mt-5 flex items-center justify-between border-t border-slate-800 pt-4 text-[11px] text-slate-500">
            <span className="inline-flex items-center gap-1">
              <ShieldCheck className="h-3.5 w-3.5 text-emerald-400" />
              Scrypt 加密 · 暴力爆破保护
            </span>
            <span>RBAC: Admin / Operator / Viewer</span>
          </div>
        </div>
      </div>
    );
  }

  return (
    <AuthContext.Provider
      value={{ user, setupRequired, loading, hasRole, refreshAuth, logout }}
    >
      {children}
    </AuthContext.Provider>
  );
}
