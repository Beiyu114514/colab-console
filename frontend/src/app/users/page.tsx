"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import {
  AlertCircle,
  KeyRound,
  Lock,
  Plus,
  RefreshCw,
  Shield,
  Trash2,
  Users,
} from "lucide-react";
import { toast } from "sonner";
import { api } from "@/lib/api";
import type { ConsoleUser, UserRole } from "@/lib/types";
import { cn } from "@/lib/utils";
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

const ROLE_DESC: { role: UserRole; label: string; scope: string }[] = [
  {
    role: "admin",
    label: "超级管理员",
    scope: "全部权限：多用户与权限管理、切换 Sandbox/Live 模式、Google OAuth 绑定、告警规则编辑",
  },
  {
    role: "operator",
    label: "运维 / 开发者",
    scope: "可创建/销毁算力运行时、管理与部署项目、备份 Checkpoint、上传删除文件、使用在线终端",
  },
  {
    role: "viewer",
    label: "只读监控员",
    scope: "仅可查看总览仪表盘、实时 GPU/显存曲线、算力状态、项目部署日志、浏览和下载产物",
  },
];

export default function UsersPage() {
  const { user: currentUser, hasRole, refreshAuth } = useAuth();
  const isAdmin = hasRole("admin");

  const [users, setUsers] = useState<ConsoleUser[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);

  const [showCreate, setShowCreate] = useState(false);
  const [creating, setCreating] = useState(false);
  const [resetTarget, setResetTarget] = useState<ConsoleUser | null>(null);
  const resetTargetSnapshotRef = useRef<ConsoleUser | null>(null);
  if (resetTarget) {
    resetTargetSnapshotRef.current = resetTarget;
  }
  const displayResetTarget = resetTarget ?? resetTargetSnapshotRef.current;
  const [resetPassword, setResetPassword] = useState("");
  const [resetting, setResetting] = useState(false);

  const [deleteTarget, setDeleteTarget] = useState<ConsoleUser | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [demoteSelfRole, setDemoteSelfRole] = useState<UserRole | null>(null);
  const [demoting, setDemoting] = useState(false);

  const [error, setError] = useState("");
  const [modalError, setModalError] = useState("");

  // Create form
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<UserRole>("operator");

  const load = useCallback(
    async (manual = false) => {
      if (!isAdmin) {
        setLoading(false);
        return;
      }
      if (manual) setRefreshing(true);
      try {
        const list = await api.listUsers();
        setUsers(list);
        setError("");
      } catch (e) {
        setError(e instanceof Error ? e.message : "加载成员列表失败");
      } finally {
        setLoading(false);
        if (manual) setRefreshing(false);
      }
    },
    [isAdmin]
  );

  useEffect(() => {
    load();
  }, [load]);

  if (!isAdmin) {
    return (
      <div className="space-y-6">
        <PageHeader
          title="成员与多用户权限管理"
          description="基于角色的最小权限控制（RBAC）"
        />
        <EmptyState
          icon={<Lock className="size-5" />}
          title="需要管理员权限"
          description={
            <>
              仅 <span className="font-mono text-foreground">admin</span> 管理员可以访问成员与权限管理页面。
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

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    setModalError("");
    setCreating(true);
    try {
      await api.createUser({
        username: username.trim(),
        display_name: displayName.trim() || username.trim(),
        password,
        role,
        is_active: true,
      });
      toast.success(`新成员 @${username.trim()} 已创建`);
      setUsername("");
      setDisplayName("");
      setPassword("");
      setRole("operator");
      setShowCreate(false);
      await load();
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "创建成员失败");
    } finally {
      setCreating(false);
    }
  };

  const handleResetPassword = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!resetTarget) return;
    setModalError("");
    setResetting(true);
    try {
      await api.updateUser(resetTarget.id, { new_password: resetPassword });
      toast.success(`已重置 @${resetTarget.username} 的密码并吊销旧会话`);
      setResetTarget(null);
      setResetPassword("");
      await load();
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "重置密码失败");
    } finally {
      setResetting(false);
    }
  };

  const applyRoleChange = async (u: ConsoleUser, nextRole: UserRole) => {
    const isSelf = currentUser?.id === u.id;
    setError("");
    try {
      await api.updateUser(u.id, { role: nextRole });
      toast.success(`已将 @${u.username} 角色更新为 ${nextRole}`);
      if (isSelf) {
        await refreshAuth();
        if (nextRole !== "admin") return;
      }
      await load();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "修改角色失败";
      setError(msg);
      toast.error(msg);
    }
  };

  const handleToggleActive = async (u: ConsoleUser, nextActive: boolean) => {
    setError("");
    try {
      await api.updateUser(u.id, { is_active: nextActive });
      toast.success(
        nextActive
          ? `已启用账号 @${u.username}`
          : `已禁用账号 @${u.username} 并立即吊销会话`
      );
      await load();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "更新状态失败";
      setError(msg);
      toast.error(msg);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await api.deleteUser(deleteTarget.id);
      toast.success(`已永久删除账号 @${deleteTarget.username}`);
      setDeleteTarget(null);
      await load();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "删除失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title="成员与多用户权限管理"
        description="为团队成员分配最小必要权限；禁用账号或重置密码将立即吊销对应用户的全端会话"
        actions={
          <>
            <Button
              variant="outline"
              size="sm"
              onClick={() => load(true)}
              disabled={refreshing}
            >
              <RefreshCw
                className={cn(
                  "size-3.5",
                  refreshing && "animate-spin motion-reduce:animate-none"
                )}
              />
              刷新
            </Button>
            <Button
              size="sm"
              onClick={() => {
                setModalError("");
                setShowCreate(true);
              }}
            >
              <Plus className="size-3.5" />
              新增成员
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

      {/* Role Reference Cards */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        {ROLE_DESC.map((item) => (
          <Card key={item.role}>
            <CardHeader className="pb-2">
              <div className="flex items-center gap-2">
                <Shield className="size-4 text-muted-foreground" />
                <StatusBadge value={item.role} showDot={false} />
                <CardTitle className="text-xs font-medium text-foreground">
                  {item.label}
                </CardTitle>
              </div>
            </CardHeader>
            <CardContent>
              <p className="text-xs leading-relaxed text-muted-foreground text-pretty">
                {item.scope}
              </p>
            </CardContent>
          </Card>
        ))}
      </div>

      {/* Users Table */}
      <Card>
        <CardHeader className="flex flex-row items-center justify-between space-y-0 border-b">
          <div className="flex items-center gap-2">
            <Users className="size-4 text-muted-foreground" />
            <CardTitle>控制台成员列表</CardTitle>
            <Badge variant="secondary" className="font-mono text-[11px] tabular-nums">
              {users.length}
            </Badge>
          </div>
          <CardDescription>修改角色或状态即时生效</CardDescription>
        </CardHeader>
        <CardContent className="p-0">
          {loading ? (
            <div className="space-y-3 p-5">
              {Array.from({ length: 3 }).map((_, i) => (
                <Skeleton key={i} className="h-11 w-full" />
              ))}
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow className="hover:bg-transparent">
                  <TableHead className="pl-5">用户</TableHead>
                  <TableHead>角色权限</TableHead>
                  <TableHead>账号状态</TableHead>
                  <TableHead>最近登录</TableHead>
                  <TableHead>创建来源</TableHead>
                  <TableHead className="pr-5 text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {users.map((u) => {
                  const isSelf = currentUser?.id === u.id;
                  return (
                    <TableRow key={u.id}>
                      <TableCell className="pl-5">
                        <div className="flex items-center gap-2 font-medium text-foreground">
                          <span>{u.display_name}</span>
                          {isSelf && <Badge variant="info">当前账号</Badge>}
                        </div>
                        <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                          @{u.username}
                        </div>
                      </TableCell>
                      <TableCell>
                        <Select
                          value={u.role}
                          onValueChange={(val) => {
                            const nextRole = val as UserRole;
                            if (isSelf && nextRole !== "admin") {
                              setDemoteSelfRole(nextRole);
                            } else {
                              void applyRoleChange(u, nextRole);
                            }
                          }}
                        >
                          <SelectTrigger
                            aria-label={`修改 ${u.username} 的角色`}
                            className="h-8 w-32 font-mono text-xs"
                          >
                            <SelectValue />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="admin" className="font-mono">
                              admin
                            </SelectItem>
                            <SelectItem value="operator" className="font-mono">
                              operator
                            </SelectItem>
                            <SelectItem value="viewer" className="font-mono">
                              viewer
                            </SelectItem>
                          </SelectContent>
                        </Select>
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-2">
                          <Switch
                            checked={u.is_active}
                            disabled={isSelf}
                            aria-label={`${u.is_active ? "禁用" : "启用"}账号 ${u.username}`}
                            onCheckedChange={(checked) => handleToggleActive(u, checked)}
                          />
                          <span
                            className={cn(
                              "text-xs",
                              u.is_active ? "text-emerald-400" : "text-red-400"
                            )}
                          >
                            {u.is_active ? "启用" : "已禁用"}
                          </span>
                        </div>
                      </TableCell>
                      <TableCell className="font-mono tabular-nums text-muted-foreground">
                        {u.last_login_at
                          ? new Date(u.last_login_at).toLocaleString()
                          : "从未登录"}
                      </TableCell>
                      <TableCell className="font-mono text-muted-foreground">
                        {u.created_by || "—"}
                      </TableCell>
                      <TableCell className="pr-5 text-right">
                        <div className="inline-flex items-center gap-1.5">
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-7 px-2.5"
                            onClick={() => {
                              setModalError("");
                              setResetTarget(u);
                              setResetPassword("");
                            }}
                          >
                            <KeyRound className="size-3" />
                            重置密码
                          </Button>
                          {!isSelf && (
                            <Button
                              variant="outline"
                              size="icon-sm"
                              className="size-7 text-red-400 hover:border-destructive/40 hover:bg-destructive/10 hover:text-red-300"
                              aria-label={`删除账号 ${u.username}`}
                              onClick={() => setDeleteTarget(u)}
                            >
                              <Trash2 className="size-3.5" />
                            </Button>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      {/* Create User Dialog */}
      <Dialog
        open={showCreate}
        onOpenChange={(open) => {
          if (creating && !open) return;
          setShowCreate(open);
          if (!open) setModalError("");
        }}
      >
        <DialogContent className="max-w-md" preventClose={creating}>
          <DialogHeader>
            <DialogTitle>新增控制台成员</DialogTitle>
            <DialogDescription>
              创建团队成员账号并分配 RBAC 角色权限。
            </DialogDescription>
          </DialogHeader>

          {modalError && (
            <Alert variant="destructive">
              <AlertCircle className="size-4" />
              <AlertDescription>{modalError}</AlertDescription>
            </Alert>
          )}

          <form onSubmit={handleCreate} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="new-user-username">用户名 *</Label>
              <Input
                id="new-user-username"
                required
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="3-64 位字母/数字/._-"
              />
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="new-user-display">显示名称</Label>
              <Input
                id="new-user-display"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="如：算法工程师张三"
              />
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="new-user-password">初始密码 *（至少 8 位）</Label>
              <Input
                id="new-user-password"
                required
                type="password"
                minLength={8}
                autoComplete="new-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="new-user-role">角色权限</Label>
              <Select value={role} onValueChange={(v) => setRole(v as UserRole)}>
                <SelectTrigger id="new-user-role">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="operator">operator（运维 / 部署 / 终端）</SelectItem>
                  <SelectItem value="viewer">viewer（只读监控与日志）</SelectItem>
                  <SelectItem value="admin">admin（超级管理员）</SelectItem>
                </SelectContent>
              </Select>
            </div>

            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setShowCreate(false)}
                disabled={creating}
              >
                取消
              </Button>
              <Button type="submit" size="sm" disabled={creating}>
                {creating ? "创建中…" : "创建成员"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Reset Password Dialog */}
      <Dialog
        open={!!resetTarget}
        onOpenChange={(open) => {
          if (resetting && !open) return;
          if (!open) {
            setResetTarget(null);
            setModalError("");
          }
        }}
      >
        <DialogContent className="max-w-sm" preventClose={resetting}>
          <DialogHeader>
            <DialogTitle>重置成员密码</DialogTitle>
            <DialogDescription>
              为 <span className="font-mono text-foreground">@{displayResetTarget?.username}</span>{" "}
              设置新密码后，其所有已登录会话将被立即吊销。
            </DialogDescription>
          </DialogHeader>

          {modalError && (
            <Alert variant="destructive">
              <AlertCircle className="size-4" />
              <AlertDescription>{modalError}</AlertDescription>
            </Alert>
          )}

          <form onSubmit={handleResetPassword} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="reset-user-password">新密码（至少 8 位）</Label>
              <Input
                id="reset-user-password"
                required
                type="password"
                minLength={8}
                autoComplete="new-password"
                value={resetPassword}
                onChange={(e) => setResetPassword(e.target.value)}
              />
            </div>
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setResetTarget(null)}
                disabled={resetting}
              >
                取消
              </Button>
              <Button type="submit" size="sm" disabled={resetting}>
                {resetting ? "重置中…" : "确认重置"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Confirm Delete User */}
      <ConfirmDialog
        open={!!deleteTarget}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
        title="永久删除成员账号？"
        description={
          deleteTarget
            ? `确认永久删除成员 @${deleteTarget.username}（${deleteTarget.display_name}）？其会话将立即失效且不可恢复。`
            : ""
        }
        confirmLabel="确认删除"
        busy={deleting}
        onConfirm={handleConfirmDelete}
      />

      {/* Confirm Self Role Demotion */}
      <ConfirmDialog
        open={!!demoteSelfRole}
        onOpenChange={(open) => {
          if (!open) setDemoteSelfRole(null);
        }}
        title="降级当前管理员账号权限？"
        description={
          demoteSelfRole
            ? `将自己的角色修改为 ${demoteSelfRole} 后，您将立即失去成员管理与系统模式切换权限。确认继续？`
            : ""
        }
        confirmLabel="确认降级"
        busy={demoting}
        onConfirm={async () => {
          if (!currentUser || !demoteSelfRole) return;
          setDemoting(true);
          try {
            await applyRoleChange(currentUser, demoteSelfRole);
            setDemoteSelfRole(null);
          } finally {
            setDemoting(false);
          }
        }}
      />
    </div>
  );
}
