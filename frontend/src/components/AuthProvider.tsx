"use client";

import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { Activity, AlertCircle, Info, Lock, ShieldCheck, UserPlus } from "lucide-react";
import { api, setUnauthorizedHandler } from "@/lib/api";
import type { ConsoleUser, UserRole } from "@/lib/types";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";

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
    try {
      await api.logoutConsole();
    } catch {
      // Clear local auth state even if backend logout fails or session already expired
    } finally {
      setUser(null);
      setPassword("");
    }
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
      <div className="flex min-h-dvh items-center justify-center bg-background px-4">
        <Card className="w-full max-w-md">
          <CardHeader className="space-y-3">
            <div className="flex items-center gap-3">
              <Skeleton className="size-9 rounded-md" />
              <div className="space-y-2">
                <Skeleton className="h-4 w-32" />
                <Skeleton className="h-3 w-44" />
              </div>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-9 w-full" />
          </CardContent>
        </Card>
      </div>
    );
  }

  if (!user) {
    return (
      <div className="flex min-h-dvh items-center justify-center bg-background px-4 py-12">
        <Card className="w-full max-w-md">
          <CardHeader className="space-y-4">
            <div className="flex items-center gap-3">
              <div className="flex size-9 shrink-0 items-center justify-center rounded-md bg-primary text-primary-foreground">
                <Activity className="size-4" />
              </div>
              <div className="min-w-0">
                <CardTitle className="text-base">Colab Console</CardTitle>
                <CardDescription className="mt-1">
                  {setupRequired
                    ? "首次公网部署引导 · 初始化超级管理员"
                    : "多用户安全控制面板登录"}
                </CardDescription>
              </div>
            </div>

            {setupRequired && (
              <Alert variant="info">
                <Info className="size-4" />
                <AlertDescription>
                  检测到当前控制面尚未创建任何账号。完成初始化后，引导接口将自动锁定，后续成员由管理员统一创建。
                </AlertDescription>
              </Alert>
            )}

            {authError && (
              <Alert variant="destructive">
                <AlertCircle className="size-4" />
                <AlertDescription>{authError}</AlertDescription>
              </Alert>
            )}
          </CardHeader>

          <CardContent>
            <form
              onSubmit={setupRequired ? handleSetup : handleLogin}
              className="space-y-4"
            >
              <div className="space-y-1.5">
                <Label htmlFor="auth-username">用户名（字母/数字/._-）</Label>
                <Input
                  id="auth-username"
                  required
                  autoFocus
                  autoComplete="username"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder={setupRequired ? "例如：admin" : "输入用户名"}
                />
              </div>

              {setupRequired && (
                <div className="space-y-1.5">
                  <Label htmlFor="auth-display-name">显示名称（可选）</Label>
                  <Input
                    id="auth-display-name"
                    value={displayName}
                    onChange={(e) => setDisplayName(e.target.value)}
                    placeholder="例如：系统管理员"
                  />
                </div>
              )}

              <div className="space-y-1.5">
                <Label htmlFor="auth-password">
                  密码{setupRequired ? "（至少 8 位）" : ""}
                </Label>
                <Input
                  id="auth-password"
                  required
                  type="password"
                  autoComplete={setupRequired ? "new-password" : "current-password"}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="••••••••"
                />
              </div>

              {setupRequired && (
                <div className="space-y-1.5">
                  <Label htmlFor="auth-confirm-password">确认密码</Label>
                  <Input
                    id="auth-confirm-password"
                    required
                    type="password"
                    autoComplete="new-password"
                    value={confirmPassword}
                    onChange={(e) => setConfirmPassword(e.target.value)}
                    placeholder="再次输入密码"
                  />
                </div>
              )}

              <Button type="submit" disabled={submitting} className="w-full">
                {setupRequired ? (
                  <>
                    <UserPlus className="size-4" />
                    {submitting ? "正在初始化…" : "创建管理员并进入控制台"}
                  </>
                ) : (
                  <>
                    <Lock className="size-4" />
                    {submitting ? "验证中…" : "登录控制面板"}
                  </>
                )}
              </Button>
            </form>
          </CardContent>

          <Separator />
          <CardFooter className="flex items-center justify-between pt-4 text-[11px] text-muted-foreground">
            <span className="inline-flex items-center gap-1.5">
              <ShieldCheck className="size-3.5 text-emerald-400" />
              Scrypt 加密 · 防爆破锁定
            </span>
            <span className="font-mono">RBAC</span>
          </CardFooter>
        </Card>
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
