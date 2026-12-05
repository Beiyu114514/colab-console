"use client";

import React from "react";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { cn } from "@/lib/utils";

const VARIANT_MAP: Record<string, BadgeProps["variant"]> = {
  READY: "success",
  RUNNING: "success",
  healthy: "success",
  open: "success",
  SUCCEEDED: "info",
  PROVISIONING: "warning",
  SYNCING: "warning",
  BUILDING: "warning",
  connecting: "warning",
  warn: "warning",
  PENDING: "secondary",
  STOPPED: "secondary",
  unknown: "secondary",
  FAILED: "destructive",
  LOST: "destructive",
  UNREACHABLE: "destructive",
  unhealthy: "destructive",
  critical: "destructive",
  closed: "destructive",
  JOB: "outline",
  SERVICE: "info",
  admin: "destructive",
  operator: "info",
  viewer: "secondary",
};

const ACTIVE_STATES = new Set(["RUNNING", "PROVISIONING", "SYNCING", "BUILDING", "connecting"]);

export function StatusBadge({
  value,
  showDot,
  className,
}: {
  value: string;
  showDot?: boolean;
  className?: string;
}) {
  const variant = VARIANT_MAP[value] ?? "secondary";
  const hasDot = showDot ?? ACTIVE_STATES.has(value);
  return (
    <Badge variant={variant} className={cn("font-mono text-[11px]", className)}>
      {hasDot && (
        <span
          aria-hidden="true"
          className="size-1.5 rounded-full bg-current"
        />
      )}
      {value}
    </Badge>
  );
}
