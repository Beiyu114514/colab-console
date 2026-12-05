"use client";

import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Activity,
  Cpu,
  FolderOpen,
  LayoutDashboard,
  LogOut,
  Rocket,
  Settings,
  Terminal,
  Users,
  Wifi,
  WifiOff,
} from "lucide-react";
import { api, formatTier, sseUrl } from "@/lib/api";
import type { SystemStatus } from "@/lib/types";
import { useAuth } from "@/components/AuthProvider";

const ROLE_BADGE_STYLE: Record<string, string> = {
  admin: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  operator: "bg-blue-500/15 text-blue-300 border-blue-500/30",
  viewer: "bg-slate-500/20 text-slate-300 border-slate-600/40",
};

const GLOBAL_SSE_EVENTS = [
  "metric_sampled",
  "deployment_updated",
  "runtime_updated",
  "runtime_deleted",
  "runtime_lost",
  "runtime_token_refreshed",
  "alert_triggered",
] as const;

type EventListenerFn = (eventType: string, payload: unknown) => void;

interface ConsoleEventsContextValue {
  systemStatus: SystemStatus | null;
  sseConnected: boolean;
  setSystemStatus: (st: SystemStatus) => void;
  refreshSystemStatus: () => Promise<void>;
  subscribeEvents: (eventTypes: string[], fn: EventListenerFn) => () => void;
}

const ConsoleEventsContext = createContext<ConsoleEventsContextValue>({
  systemStatus: null,
  sseConnected: false,
  setSystemStatus: () => {},
  refreshSystemStatus: async () => {},
  subscribeEvents: () => () => {},
});

export function useConsoleEvents() {
  return useContext(ConsoleEventsContext);
}

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const { user, hasRole, logout } = useAuth();
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [sseConnected, setSseConnected] = useState(false);
  const listenersRef = useRef<Map<string, Set<EventListenerFn>>>(new Map());

  const refreshSystemStatus = useCallback(async () => {
    try {
      const st = await api.getAuthStatus();
      setStatus(st);
    } catch {
      // Backend may still be booting
    }
  }, []);

  const subscribeEvents = useCallback((eventTypes: string[], fn: EventListenerFn) => {
    for (const t of eventTypes) {
      let set = listenersRef.current.get(t);
      if (!set) {
        set = new Set();
        listenersRef.current.set(t, set);
      }
      set.add(fn);
    }
    return () => {
      for (const t of eventTypes) {
        const set = listenersRef.current.get(t);
        if (set) {
          set.delete(fn);
          if (set.size === 0) listenersRef.current.delete(t);
        }
      }
    };
  }, []);

  const navItems = [
    { href: "/", label: "总览监控", icon: LayoutDashboard, show: true },
    { href: "/runtimes", label: "算力池", icon: Cpu, show: true },
    { href: "/projects", label: "项目部署", icon: Rocket, show: true },
    { href: "/files", label: "远程文件", icon: FolderOpen, show: true },
    { href: "/terminal", label: "在线终端", icon: Terminal, show: hasRole("operator") },
    { href: "/users", label: "成员权限", icon: Users, show: hasRole("admin") },
    { href: "/settings", label: "告警与接入", icon: Settings, show: true },
  ].filter((i) => i.show);

  useEffect(() => {
    if (!user) return;
    let active = true;
    api
      .getAuthStatus()
      .then((st) => {
        if (active) setStatus(st);
      })
      .catch(() => {
        // Backend may still be booting
      });

    const es = new EventSource(sseUrl("/api/v1/events/stream"), { withCredentials: true });
    es.onopen = () => {
      if (active) setSseConnected(true);
    };
    es.onerror = () => {
      if (active) setSseConnected(false);
    };
    const handlers: Array<[string, EventListener]> = [];
    for (const eventType of GLOBAL_SSE_EVENTS) {
      const handler: EventListener = (ev) => {
        let payload: unknown = null;
        try {
          payload = JSON.parse((ev as MessageEvent).data);
        } catch {
          payload = (ev as MessageEvent).data;
        }
        const subs = listenersRef.current.get(eventType);
        if (subs) {
          for (const fn of Array.from(subs)) {
            fn(eventType, payload);
          }
        }
      };
      es.addEventListener(eventType, handler);
      handlers.push([eventType, handler]);
    }
    return () => {
      active = false;
      for (const [eventType, handler] of handlers) {
        es.removeEventListener(eventType, handler);
      }
      es.close();
    };
  }, [user]);

  return (
    <ConsoleEventsContext.Provider
      value={{
        systemStatus: status,
        sseConnected,
        setSystemStatus: setStatus,
        refreshSystemStatus,
        subscribeEvents,
      }}
    >
      <div className="flex min-h-screen bg-[#0b0f17] text-slate-100">
      {/* Sidebar */}
      <aside className="sticky top-0 flex h-screen w-60 shrink-0 flex-col border-r border-slate-800/80 bg-[#0e1420]">
        <div className="flex items-center gap-2.5 border-b border-slate-800/80 px-5 py-4">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-gradient-to-br from-blue-500 to-cyan-400 text-slate-950 shadow-sm">
            <Activity className="h-4 w-4 stroke-[2.5]" />
          </div>
          <div>
            <div className="text-sm font-semibold tracking-tight text-slate-100">
              Colab Console
            </div>
            <div className="text-[11px] text-slate-400">API 算力控制面板</div>
          </div>
        </div>

        <nav className="flex-1 space-y-1 px-3 py-4">
          {navItems.map((item) => {
            const Icon = item.icon;
            const isActive =
              item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
            return (
              <Link
                key={item.href}
                href={item.href}
                className={`flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium transition ${
                  isActive
                    ? "bg-blue-500/15 text-blue-300 ring-1 ring-inset ring-blue-500/30"
                    : "text-slate-400 hover:bg-slate-800/60 hover:text-slate-100"
                }`}
              >
                <Icon className="h-4 w-4 shrink-0" />
                <span>{item.label}</span>
              </Link>
            );
          })}
        </nav>

        <div className="space-y-2.5 border-t border-slate-800/80 p-3 text-xs">
          {/* Colab API status */}
          <div className="rounded-lg border border-slate-800 bg-slate-900/60 p-3">
            <div className="flex items-center justify-between">
              <span className="text-slate-400">Colab 模式</span>
              <span
                className={`rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase ${
                  status?.mode === "live"
                    ? "bg-emerald-500/20 text-emerald-300"
                    : "bg-amber-500/20 text-amber-300"
                }`}
              >
                {status?.mode || "..."}
              </span>
            </div>
            <div className="mt-1.5 truncate text-[11px] text-slate-300">
              {status ? formatTier(status.subscription_tier) : "连接控制面中…"}
            </div>
          </div>

          {/* Signed-in Console User */}
          {user && (
            <div className="flex items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-900/80 px-3 py-2.5">
              <div className="min-w-0">
                <div className="truncate font-medium text-slate-100">
                  {user.display_name}
                </div>
                <div className="mt-1 flex items-center gap-1.5">
                  <span
                    className={`rounded border px-1.5 py-0.5 font-mono text-[10px] uppercase ${
                      ROLE_BADGE_STYLE[user.role] || ROLE_BADGE_STYLE.viewer
                    }`}
                  >
                    {user.role}
                  </span>
                  <span className="truncate font-mono text-[10px] text-slate-500">
                    @{user.username}
                  </span>
                </div>
              </div>
              <button
                onClick={() => logout()}
                title="退出登录"
                className="rounded-lg border border-slate-700 p-1.5 text-slate-400 hover:bg-slate-800 hover:text-rose-300"
              >
                <LogOut className="h-3.5 w-3.5" />
              </button>
            </div>
          )}
        </div>
      </aside>

      {/* Main Content */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex h-14 items-center justify-between border-b border-slate-800/80 bg-[#0b0f17]/90 px-6 backdrop-blur">
          <div className="flex items-center gap-2 text-xs text-slate-400">
            <span className="font-mono text-slate-500">colaboratory.googleapis.com</span>
            <span>·</span>
            <span>
              {status?.mode === "live"
                ? "已接入真实 Google Colab API"
                : "Sandbox 模拟模式（管理员可在「告警与接入」切换至 Live）"}
            </span>
          </div>
          <div className="flex items-center gap-3 text-xs">
            <div
              className={`flex items-center gap-1.5 rounded-full border px-2.5 py-1 ${
                sseConnected
                  ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                  : "border-slate-700 bg-slate-800/60 text-slate-400"
              }`}
            >
              {sseConnected ? (
                <Wifi className="h-3.5 w-3.5" />
              ) : (
                <WifiOff className="h-3.5 w-3.5" />
              )}
              <span>{sseConnected ? "实时事件流在线" : "重连中"}</span>
            </div>
          </div>
        </header>

        <main className="mx-auto w-full max-w-7xl flex-1 p-6">{children}</main>
      </div>
    </div>
    </ConsoleEventsContext.Provider>
  );
}
