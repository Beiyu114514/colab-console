"use client";

import React, { useCallback, useEffect, useState } from "react";
import { KeyRound, Plus, Shield, Trash2, Users, X } from "lucide-react";
import { api } from "@/lib/api";
import type { ConsoleUser, UserRole } from "@/lib/types";
import { useAuth } from "@/components/AuthProvider";

const ROLE_DESC: { role: UserRole; label: string; scope: string; badge: string }[] = [
  {
    role: "admin",
    label: "Admin（超级管理员）",
    scope: "全部权限：多用户与权限管理、切换 Sandbox/Live 模式、Google OAuth 绑定、告警规则编辑",
    badge: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  },
  {
    role: "operator",
    label: "Operator（运维 / 开发者）",
    scope: "可创建/销毁算力运行时、管理与部署项目、备份 Checkpoint、上传删除文件、使用在线终端",
    badge: "bg-blue-500/15 text-blue-300 border-blue-500/30",
  },
  {
    role: "viewer",
    label: "Viewer（只读监控员）",
    scope: "仅可查看总览仪表盘、实时 GPU/显存曲线、算力状态、项目部署日志、浏览和下载产物",
    badge: "bg-slate-600/20 text-slate-300 border-slate-600/40",
  },
];

export default function UsersPage() {
  const { user: currentUser, hasRole, refreshAuth } = useAuth();
  const [users, setUsers] = useState<ConsoleUser[]>([]);
  const [showCreate, setShowCreate] = useState(false);
  const [resetTarget, setResetTarget] = useState<ConsoleUser | null>(null);
  const [resetPassword, setResetPassword] = useState("");
  const [error, setError] = useState("");
  const [modalError, setModalError] = useState("");
  const [notice, setNotice] = useState("");

  // Create form
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<UserRole>("operator");

  const load = useCallback(async () => {
    if (!hasRole("admin")) return;
    try {
      const list = await api.listUsers();
      setUsers(list);
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载成员列表失败");
    }
  }, [hasRole]);

  useEffect(() => {
    load();
  }, [load]);

  if (!hasRole("admin")) {
    return (
      <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-6 text-sm text-amber-200">
        仅 <span className="font-mono font-semibold">admin</span> 管理员可以访问成员与权限管理页面。
      </div>
    );
  }

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    setModalError("");
    setNotice("");
    try {
      await api.createUser({
        username: username.trim(),
        display_name: displayName.trim() || username.trim(),
        password,
        role,
        is_active: true,
      });
      setUsername("");
      setDisplayName("");
      setPassword("");
      setRole("operator");
      setModalError("");
      setShowCreate(false);
      setNotice("新成员账号已创建");
      await load();
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "创建成员失败");
    }
  };

  const handleResetPassword = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!resetTarget) return;
    setModalError("");
    setNotice("");
    try {
      await api.updateUser(resetTarget.id, { new_password: resetPassword });
      setNotice(`已重置 ${resetTarget.username} 的密码并强制吊销其旧登录会话`);
      setModalError("");
      setResetTarget(null);
      setResetPassword("");
      await load();
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "重置密码失败");
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            成员与多用户权限管理（RBAC）
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            为团队成员分配最小必要权限；禁用账号或重置密码会立即吊销对应用户的全端会话
          </p>
        </div>
        <button
          onClick={() => {
            setModalError("");
            setShowCreate(true);
          }}
          className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white hover:bg-blue-500"
        >
          <Plus className="h-3.5 w-3.5" />
          新增成员
        </button>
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

      {/* Role reference cards */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        {ROLE_DESC.map((item) => (
          <div
            key={item.role}
            className="rounded-xl border border-slate-800 bg-[#111827] p-4 text-xs"
          >
            <div className="flex items-center gap-2">
              <Shield className="h-4 w-4 text-slate-400" />
              <span className={`rounded border px-2 py-0.5 font-mono text-[11px] ${item.badge}`}>
                {item.role.toUpperCase()}
              </span>
            </div>
            <div className="mt-2 font-medium text-slate-200">{item.label}</div>
            <p className="mt-1 leading-relaxed text-slate-400">{item.scope}</p>
          </div>
        ))}
      </div>

      {/* Users Table */}
      <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
        <div className="flex items-center gap-2 border-b border-slate-800 px-5 py-3.5 text-sm font-semibold text-slate-100">
          <Users className="h-4 w-4 text-blue-400" />
          <span>控制台成员列表 ({users.length})</span>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-800 bg-slate-900/50 text-slate-400">
              <tr>
                <th className="px-5 py-3 font-medium">用户</th>
                <th className="px-4 py-3 font-medium">角色权限</th>
                <th className="px-4 py-3 font-medium">账号状态</th>
                <th className="px-4 py-3 font-medium">最近登录</th>
                <th className="px-4 py-3 font-medium">创建来源</th>
                <th className="px-5 py-3 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/80">
              {users.map((u) => {
                const isSelf = currentUser?.id === u.id;
                return (
                  <tr key={u.id} className="hover:bg-slate-800/30">
                    <td className="px-5 py-3">
                      <div className="font-medium text-slate-100">
                        {u.display_name}
                        {isSelf && (
                          <span className="ml-2 rounded bg-blue-500/20 px-1.5 py-0.5 text-[10px] text-blue-300">
                            当前账号
                          </span>
                        )}
                      </div>
                      <div className="font-mono text-[11px] text-slate-400">@{u.username}</div>
                    </td>
                    <td className="px-4 py-3">
                      <select
                        value={u.role}
                        onChange={async (e) => {
                          const nextRole = e.target.value as UserRole;
                          setError("");
                          setNotice("");
                          try {
                            await api.updateUser(u.id, { role: nextRole });
                            setNotice(`已更新 ${u.username} 角色为 ${nextRole}`);
                            if (isSelf) {
                              await refreshAuth();
                              if (nextRole !== "admin") {
                                return;
                              }
                            }
                            await load();
                          } catch (err) {
                            setError(err instanceof Error ? err.message : "修改角色失败");
                          }
                        }}
                        className="rounded border border-slate-700 bg-slate-900 px-2 py-1 font-mono text-xs text-slate-200"
                      >
                        <option value="admin">admin</option>
                        <option value="operator">operator</option>
                        <option value="viewer">viewer</option>
                      </select>
                    </td>
                    <td className="px-4 py-3">
                      <label className="inline-flex cursor-pointer items-center gap-2">
                        <input
                          type="checkbox"
                          checked={u.is_active}
                          onChange={async (e) => {
                            setError("");
                            setNotice("");
                            try {
                              await api.updateUser(u.id, { is_active: e.target.checked });
                              setNotice(
                                e.target.checked
                                  ? `已启用账号 ${u.username}`
                                  : `已禁用账号 ${u.username} 并立即下线`
                              );
                              await load();
                            } catch (err) {
                              setError(err instanceof Error ? err.message : "更新状态失败");
                            }
                          }}
                          className="accent-emerald-500"
                        />
                        <span className={u.is_active ? "text-emerald-300" : "text-rose-300"}>
                          {u.is_active ? "启用" : "已禁用"}
                        </span>
                      </label>
                    </td>
                    <td className="px-4 py-3 font-mono text-slate-400">
                      {u.last_login_at ? new Date(u.last_login_at).toLocaleString() : "从未登录"}
                    </td>
                    <td className="px-4 py-3 font-mono text-slate-500">{u.created_by || "—"}</td>
                    <td className="px-5 py-3 text-right">
                      <div className="inline-flex items-center gap-2">
                        <button
                          onClick={() => {
                            setModalError("");
                            setResetTarget(u);
                            setResetPassword("");
                          }}
                          className="inline-flex items-center gap-1 rounded border border-slate-700 px-2 py-1 text-slate-300 hover:bg-slate-800"
                        >
                          <KeyRound className="h-3 w-3" />
                          重置密码
                        </button>
                        {!isSelf && (
                          <button
                            onClick={async () => {
                              if (!confirm(`确认永久删除账号 @${u.username}？`)) return;
                              setError("");
                              try {
                                await api.deleteUser(u.id);
                                setNotice(`已删除账号 @${u.username}`);
                                await load();
                              } catch (err) {
                                setError(err instanceof Error ? err.message : "删除失败");
                              }
                            }}
                            className="rounded border border-rose-500/30 p-1.5 text-rose-400 hover:bg-rose-500/10"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      {/* Create User Modal */}
      {showCreate && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm">
          <div className="w-full max-w-md rounded-xl border border-slate-700 bg-[#111827] p-6 shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <h2 className="text-base font-semibold text-slate-100">新增控制台成员</h2>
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
              <div>
                <label className="mb-1 block text-slate-300">用户名 *</label>
                <input
                  required
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="3-64 位字母/数字/._-"
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                />
              </div>
              <div>
                <label className="mb-1 block text-slate-300">显示名称</label>
                <input
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                  placeholder="如：算法工程师张三"
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                />
              </div>
              <div>
                <label className="mb-1 block text-slate-300">初始密码 *（至少 8 位）</label>
                <input
                  required
                  type="password"
                  minLength={8}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                />
              </div>
              <div>
                <label className="mb-1 block text-slate-300">角色权限</label>
                <select
                  value={role}
                  onChange={(e) => setRole(e.target.value as UserRole)}
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                >
                  <option value="operator">operator（运维/部署/终端）</option>
                  <option value="viewer">viewer（只读监控与日志）</option>
                  <option value="admin">admin（超级管理员）</option>
                </select>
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
                  创建成员
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Reset Password Modal */}
      {resetTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm">
          <div className="w-full max-w-sm rounded-xl border border-slate-700 bg-[#111827] p-6 shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <h2 className="text-sm font-semibold text-slate-100">
                重置密码：@{resetTarget.username}
              </h2>
              <button
                onClick={() => {
                  setModalError("");
                  setResetTarget(null);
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
            <form onSubmit={handleResetPassword} className="mt-4 space-y-4 text-xs">
              <div>
                <label className="mb-1 block text-slate-300">新密码（至少 8 位）</label>
                <input
                  required
                  type="password"
                  minLength={8}
                  value={resetPassword}
                  onChange={(e) => setResetPassword(e.target.value)}
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-slate-100"
                />
              </div>
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setResetTarget(null)}
                  className="rounded-lg border border-slate-700 px-3 py-1.5 text-slate-300"
                >
                  取消
                </button>
                <button
                  type="submit"
                  className="rounded-lg bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500"
                >
                  确认重置
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
