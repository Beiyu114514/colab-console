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
  ChevronRight,
  ChevronsUpDown,
  Coins,
  Cpu,
  FolderOpen,
  KeyRound,
  LayoutDashboard,
  Lock,
  LogOut,
  Menu,
  Rocket,
  Settings,
  Sparkles,
  Terminal,
  Users,
  Wifi,
  WifiOff,
} from "lucide-react";
import { api, formatComputeUnits, formatTier, sseUrl } from "@/lib/api";
import type { SystemStatus } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useAuth } from "@/components/AuthProvider";
import { StatusBadge } from "@/components/StatusBadge";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

const GLOBAL_SSE_EVENTS = [
  "metric_sampled",
  "compute_units_updated",
  "deployment_updated",
  "runtime_updated",
  "runtime_deleted",
  "runtime_lost",
  "runtime_reset",
  "runtime_token_refreshed",
  "alert_triggered",
  "recipes_synced",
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

interface NavItem {
  href: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
  show: boolean;
}

interface NavGroup {
  title: string;
  items: NavItem[];
}

function getBreadcrumbs(pathname: string): { label: string; href?: string }[] {
  if (pathname === "/") return [{ label: "总览监控" }];
  if (pathname.startsWith("/runtimes")) return [{ label: "算力池" }];
  if (pathname.startsWith("/usage")) return [{ label: "计算点数" }];
  if (pathname === "/projects") return [{ label: "项目部署" }];
  if (pathname.startsWith("/projects/")) {
    return [{ label: "项目部署", href: "/projects" }, { label: "项目控制室" }];
  }
  if (pathname.startsWith("/recipes")) return [{ label: "一键配方" }];
  if (pathname.startsWith("/files")) return [{ label: "远程文件" }];
  if (pathname.startsWith("/terminal")) return [{ label: "在线终端" }];
  if (pathname.startsWith("/users")) return [{ label: "成员权限" }];
  if (pathname.startsWith("/settings")) return [{ label: "告警与接入" }];
  return [{ label: "控制台" }];
}

function getInitials(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return "U";
  const parts = trimmed.split(/\s+/);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return trimmed.slice(0, 2).toUpperCase();
}

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const { user, hasRole, logout } = useAuth();
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [ccuSnap, setCcuSnap] = useState<{
    balance: number | null;
    rate: number;
  } | null>(null);
  const [sseConnected, setSseConnected] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const listenersRef = useRef<Map<string, Set<EventListenerFn>>>(new Map());
  const modeRef = useRef<string | null>(null);

  const updateSystemStatus = useCallback((st: SystemStatus) => {
    modeRef.current = st.mode;
    setStatus(st);
  }, []);

  const refreshSystemStatus = useCallback(async () => {
    try {
      const [st, summary] = await Promise.all([
        api.getAuthStatus(),
        api.getDashboardSummary().catch(() => null),
      ]);
      modeRef.current = st.mode;
      setStatus(st);
      if (summary) {
        setCcuSnap({
          balance: summary.compute_units_balance,
          rate: summary.compute_units_rate_hourly,
        });
      }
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

  const navGroups: NavGroup[] = [
    {
      title: "算力与部署",
      items: [
        { href: "/", label: "总览监控", icon: LayoutDashboard, show: true },
        { href: "/runtimes", label: "算力池", icon: Cpu, show: true },
        { href: "/usage", label: "计算点数", icon: Coins, show: true },
        { href: "/projects", label: "项目部署", icon: Rocket, show: true },
        { href: "/recipes", label: "一键配方", icon: Sparkles, show: true },
      ],
    },
    {
      title: "工作区工具",
      items: [
        { href: "/files", label: "远程文件", icon: FolderOpen, show: true },
        { href: "/terminal", label: "在线终端", icon: Terminal, show: hasRole("operator") },
      ],
    },
    {
      title: "系统管理",
      items: [
        { href: "/users", label: "成员权限", icon: Users, show: hasRole("admin") },
        { href: "/settings", label: "告警与接入", icon: Settings, show: true },
      ],
    },
  ]
    .map((group) => ({ ...group, items: group.items.filter((i) => i.show) }))
    .filter((group) => group.items.length > 0);

  useEffect(() => {
    if (!user) return;
    let active = true;
    api
      .getAuthStatus()
      .then((st) => {
        if (active) {
          modeRef.current = st.mode;
          setStatus(st);
        }
      })
      .catch(() => {
        // Backend may still be booting
      });
    api
      .getDashboardSummary()
      .then((sum) => {
        if (active) {
          setCcuSnap({
            balance: sum.compute_units_balance,
            rate: sum.compute_units_rate_hourly,
          });
        }
      })
      .catch(() => {
        // Ignore initial fetch errors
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
        if (
          eventType === "compute_units_updated" &&
          active &&
          payload &&
          typeof payload === "object"
        ) {
          const data = (payload as { data?: Record<string, unknown> }).data;
          if (data && typeof data === "object") {
            const evMode = typeof data.mode === "string" ? data.mode : null;
            if (!evMode || !modeRef.current || evMode === modeRef.current) {
              const bal = typeof data.balance === "number" ? data.balance : null;
              const rate =
                typeof data.consumption_rate_hourly === "number"
                  ? data.consumption_rate_hourly
                  : 0;
              setCcuSnap({ balance: bal, rate });
            }
          }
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

  const breadcrumbs = getBreadcrumbs(pathname);

  const renderSidebarBody = (onNavigate?: () => void) => (
    <div className="flex h-full flex-col">
      {/* Brand */}
      <div className="flex h-14 shrink-0 items-center gap-2.5 border-b border-sidebar-border px-4">
        <div className="flex size-8 shrink-0 items-center justify-center rounded-md bg-primary text-primary-foreground">
          <Activity className="size-4" />
        </div>
        <div className="min-w-0">
          <div className="truncate text-sm font-semibold text-foreground">
            Colab Console
          </div>
          <div className="truncate text-[11px] text-muted-foreground">
            API 算力控制面板
          </div>
        </div>
      </div>

      {/* Grouped Navigation */}
      <nav aria-label="主导航" className="flex-1 space-y-5 overflow-y-auto px-3 py-4">
        {navGroups.map((group) => (
          <div key={group.title} className="space-y-1">
            <div className="px-2.5 pb-1 text-[11px] font-medium text-muted-foreground">
              {group.title}
            </div>
            {group.items.map((item) => {
              const Icon = item.icon;
              const isActive =
                item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={onNavigate}
                  aria-current={isActive ? "page" : undefined}
                  className={cn(
                    "flex items-center gap-2.5 rounded-md px-2.5 py-2 text-sm font-medium transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    isActive
                      ? "bg-sidebar-accent text-sidebar-accent-foreground"
                      : "text-sidebar-foreground hover:bg-sidebar-accent/60 hover:text-sidebar-accent-foreground"
                  )}
                >
                  <Icon className="size-4 shrink-0" />
                  <span className="truncate">{item.label}</span>
                </Link>
              );
            })}
          </div>
        ))}
      </nav>

      {/* Sidebar Footer */}
      <div className="shrink-0 space-y-2 border-t border-sidebar-border p-3 safe-bottom">
        <Link
          href="/settings?tab=integration"
          onClick={onNavigate}
          className="block rounded-md border border-sidebar-border bg-background/60 p-2.5 transition-colors duration-150 hover:bg-sidebar-accent"
        >
          <div className="flex items-center justify-between gap-2 text-xs">
            <span className="text-muted-foreground">Colab 接入</span>
            <Badge
              variant={!status ? "secondary" : status.mode === "live" ? "success" : "warning"}
              className="px-1.5 py-0 font-mono text-[10px] uppercase"
            >
              {status?.mode || "..."}
            </Badge>
          </div>
          <div className="mt-1 truncate text-xs font-medium text-foreground">
            {status ? formatTier(status.subscription_tier) : "连接控制面中…"}
          </div>
        </Link>

        <Link
          href="/usage"
          onClick={onNavigate}
          className="block rounded-md border border-sidebar-border bg-background/60 p-2.5 transition-colors duration-150 hover:bg-sidebar-accent"
        >
          <div className="flex items-center justify-between gap-2 text-xs">
            <span className="inline-flex items-center gap-1.5 text-muted-foreground">
              <Coins className="size-3.5" />
              计算点数
            </span>
            <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
              {ccuSnap ? `${ccuSnap.rate.toFixed(2)}/h` : "—"}
            </span>
          </div>
          <div
            className={cn(
              "mt-1 truncate font-mono text-xs font-medium tabular-nums",
              ccuSnap?.balance !== null &&
                ccuSnap?.balance !== undefined &&
                ccuSnap.balance <= 20
                ? "text-amber-300"
                : "text-foreground"
            )}
          >
            {!ccuSnap
              ? "读取用量中…"
              : ccuSnap.balance !== null
              ? `${formatComputeUnits(ccuSnap.balance, 2)} CU 剩余`
              : "未校准余额"}
          </div>
        </Link>

        {user && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                aria-label="打开当前账号菜单"
                className="flex w-full items-center gap-2.5 rounded-md border border-sidebar-border bg-background/60 px-2.5 py-2 text-left transition-colors duration-150 hover:bg-sidebar-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <div className="flex size-8 shrink-0 items-center justify-center rounded-md bg-secondary font-mono text-xs font-semibold text-secondary-foreground">
                  {getInitials(user.display_name || user.username)}
                </div>
                <div className="min-w-0 flex-1">
                  <div className="truncate text-xs font-medium text-foreground">
                    {user.display_name}
                  </div>
                  <div className="mt-0.5 flex items-center gap-1.5">
                    <span className="truncate font-mono text-[10px] text-muted-foreground">
                      @{user.username}
                    </span>
                    <StatusBadge
                      value={user.role}
                      showDot={false}
                      className="px-1.5 py-0 text-[10px]"
                    />
                  </div>
                </div>
                <ChevronsUpDown className="size-3.5 shrink-0 text-muted-foreground" />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent side="top" align="start" className="w-56">
              <DropdownMenuLabel className="font-normal">
                <div className="truncate text-xs font-medium text-foreground">
                  {user.display_name}
                </div>
                <div className="truncate font-mono text-[11px] text-muted-foreground">
                  @{user.username} · {user.role}
                </div>
              </DropdownMenuLabel>
              <DropdownMenuSeparator />
              <DropdownMenuItem asChild>
                <Link href="/settings?tab=security" onClick={onNavigate}>
                  <Lock className="size-3.5" />
                  修改密码与账号安全
                </Link>
              </DropdownMenuItem>
              <DropdownMenuItem asChild>
                <Link href="/settings?tab=integration" onClick={onNavigate}>
                  <KeyRound className="size-3.5" />
                  Colab API 接入设置
                </Link>
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                onSelect={() => {
                  onNavigate?.();
                  void logout();
                }}
                className="text-red-400 focus:text-red-300"
              >
                <LogOut className="size-3.5" />
                退出登录
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
    </div>
  );

  return (
    <ConsoleEventsContext.Provider
      value={{
        systemStatus: status,
        sseConnected,
        setSystemStatus: updateSystemStatus,
        refreshSystemStatus,
        subscribeEvents,
      }}
    >
      <div className="flex min-h-dvh bg-background text-foreground">
        {/* Desktop Sidebar */}
        <aside className="sticky top-0 hidden h-dvh w-64 shrink-0 flex-col border-r border-sidebar-border bg-sidebar text-sidebar-foreground lg:flex">
          {renderSidebarBody()}
        </aside>

        {/* Main Viewport */}
        <div className="flex min-w-0 flex-1 flex-col">
          <header className="sticky top-0 z-20 flex h-14 shrink-0 items-center justify-between gap-3 border-b bg-background/95 px-4 safe-top sm:px-6">
            <div className="flex min-w-0 items-center gap-2">
              <Sheet open={mobileOpen} onOpenChange={setMobileOpen}>
                <SheetTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon-sm"
                    className="lg:hidden"
                    aria-label="打开导航菜单"
                  >
                    <Menu className="size-4" />
                  </Button>
                </SheetTrigger>
                <SheetContent side="left" className="p-0">
                  <SheetTitle className="sr-only">Colab Console 导航菜单</SheetTitle>
                  <SheetDescription className="sr-only">
                    选择要访问的控制面板模块
                  </SheetDescription>
                  {renderSidebarBody(() => setMobileOpen(false))}
                </SheetContent>
              </Sheet>

              <nav aria-label="页面位置" className="flex min-w-0 items-center gap-1.5 text-xs">
                <span className="hidden text-muted-foreground sm:inline">Colab Console</span>
                {breadcrumbs.map((crumb, idx) => (
                  <React.Fragment key={crumb.label}>
                    <ChevronRight className="hidden size-3.5 shrink-0 text-muted-foreground sm:inline" />
                    {idx > 0 && (
                      <ChevronRight className="size-3.5 shrink-0 text-muted-foreground sm:hidden" />
                    )}
                    {crumb.href ? (
                      <Link
                        href={crumb.href}
                        className="truncate text-muted-foreground transition-colors duration-150 hover:text-foreground"
                      >
                        {crumb.label}
                      </Link>
                    ) : (
                      <span className="truncate font-medium text-foreground">
                        {crumb.label}
                      </span>
                    )}
                  </React.Fragment>
                ))}
              </nav>
            </div>

            <div className="flex shrink-0 items-center gap-2">
              <Tooltip>
                <TooltipTrigger asChild>
                  <Link
                    href="/settings?tab=integration"
                    className="hidden items-center gap-1.5 rounded-md border bg-card px-2.5 py-1 text-xs text-muted-foreground transition-colors duration-150 hover:bg-accent hover:text-foreground md:inline-flex"
                  >
                    <span className="font-mono text-[11px]">
                      {!status ? "连接中…" : status.mode === "live" ? "Live API" : "Sandbox"}
                    </span>
                  </Link>
                </TooltipTrigger>
                <TooltipContent>
                  <p>
                    {!status
                      ? "正在获取 Google Colab API 接入状态"
                      : status.mode === "live"
                      ? "已接入真实 Google Colab API (colaboratory.googleapis.com)"
                      : "当前运行在本地 Sandbox 模拟模式，管理员可在「告警与接入」切换至 Live"}
                  </p>
                </TooltipContent>
              </Tooltip>

              <Tooltip>
                <TooltipTrigger asChild>
                  <div
                    role="status"
                    aria-live="polite"
                    className={cn(
                      "inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs",
                      sseConnected
                        ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
                        : "border-border bg-muted text-muted-foreground"
                    )}
                  >
                    {sseConnected ? (
                      <Wifi className="size-3.5" />
                    ) : (
                      <WifiOff className="size-3.5" />
                    )}
                    <span className="hidden sm:inline">
                      {sseConnected ? "实时流在线" : "重连中"}
                    </span>
                  </div>
                </TooltipTrigger>
                <TooltipContent>
                  <p>
                    {sseConnected
                      ? "全局 SSE 实时事件流已连接，遥测与部署状态自动同步"
                      : "正在尝试重新连接后端实时事件流"}
                  </p>
                </TooltipContent>
              </Tooltip>
            </div>
          </header>

          <main className="mx-auto w-full max-w-7xl flex-1 px-4 py-6 sm:px-6 lg:px-8">
            {children}
          </main>
        </div>
      </div>
    </ConsoleEventsContext.Provider>
  );
}
