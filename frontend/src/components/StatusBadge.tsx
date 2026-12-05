"use client";

import React from "react";

const STYLES: Record<string, string> = {
  READY: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  RUNNING: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  SUCCEEDED: "bg-sky-500/15 text-sky-300 border-sky-500/30",
  healthy: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  PROVISIONING: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  SYNCING: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  BUILDING: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  PENDING: "bg-slate-500/20 text-slate-300 border-slate-500/30",
  STOPPED: "bg-slate-500/20 text-slate-300 border-slate-500/30",
  FAILED: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  LOST: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  UNREACHABLE: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  unhealthy: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  critical: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  warn: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  JOB: "bg-indigo-500/15 text-indigo-300 border-indigo-500/30",
  SERVICE: "bg-cyan-500/15 text-cyan-300 border-cyan-500/30",
};

export function StatusBadge({ value, pulse }: { value: string; pulse?: boolean }) {
  const cls = STYLES[value] || "bg-slate-700/40 text-slate-300 border-slate-600/40";
  const shouldPulse =
    pulse ?? ["RUNNING", "PROVISIONING", "SYNCING", "BUILDING"].includes(value);
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium tracking-wide ${cls}`}
    >
      {shouldPulse && (
        <span className="h-1.5 w-1.5 rounded-full bg-current animate-pulse" />
      )}
      {value}
    </span>
  );
}
