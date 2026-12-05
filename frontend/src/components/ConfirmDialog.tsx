"use client";

import * as React from "react";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";

interface ConfirmDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description: React.ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  variant?: "destructive" | "default";
  busy?: boolean;
  onConfirm: () => void | Promise<void>;
}

export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel = "确认执行",
  cancelLabel = "取消",
  variant = "destructive",
  busy = false,
  onConfirm,
}: ConfirmDialogProps) {
  const snapshotRef = React.useRef({
    title,
    description,
    confirmLabel,
    cancelLabel,
    variant,
  });

  if (open) {
    snapshotRef.current = {
      title,
      description,
      confirmLabel,
      cancelLabel,
      variant,
    };
  }

  const display = open
    ? { title, description, confirmLabel, cancelLabel, variant }
    : snapshotRef.current;

  return (
    <AlertDialog
      open={open}
      onOpenChange={(next) => {
        if (!busy) onOpenChange(next);
      }}
    >
      <AlertDialogContent
        onEscapeKeyDown={(e) => {
          if (busy) e.preventDefault();
        }}
      >
        <AlertDialogHeader>
          <AlertDialogTitle>{display.title}</AlertDialogTitle>
          <AlertDialogDescription>{display.description}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={busy}>{display.cancelLabel}</AlertDialogCancel>
          <Button
            type="button"
            size="sm"
            variant={display.variant}
            disabled={busy}
            onClick={async () => {
              await onConfirm();
            }}
          >
            {busy ? "处理中…" : display.confirmLabel}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
