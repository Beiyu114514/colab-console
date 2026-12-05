"use client";

import * as React from "react";
import { Toaster as SonnerToaster, type ToasterProps } from "sonner";

export function Toaster({ style, toastOptions, ...props }: ToasterProps) {
  return (
    <SonnerToaster
      theme="dark"
      position="bottom-right"
      closeButton
      richColors
      className="toaster group"
      style={
        {
          "--normal-bg": "hsl(var(--card))",
          "--normal-bg-hover": "hsl(var(--accent))",
          "--normal-border": "hsl(var(--border))",
          "--normal-border-hover": "hsl(var(--border))",
          "--normal-text": "hsl(var(--foreground))",
          "--success-bg": "hsl(var(--card))",
          "--success-border": "rgb(16 185 129 / 0.4)",
          "--success-text": "rgb(110 231 183)",
          "--error-bg": "hsl(var(--card))",
          "--error-border": "hsl(var(--destructive) / 0.5)",
          "--error-text": "rgb(252 165 165)",
          "--border-radius": "var(--radius)",
          ...style,
        } as React.CSSProperties
      }
      toastOptions={{
        ...toastOptions,
        classNames: {
          toast:
            "group toast group-[.toaster]:!rounded-lg group-[.toaster]:!shadow-md group-[.toaster]:!text-xs",
          description: "group-[.toast]:!text-muted-foreground group-[.toast]:!text-xs",
          actionButton:
            "group-[.toast]:!bg-primary group-[.toast]:!text-primary-foreground group-[.toast]:!text-xs",
          cancelButton:
            "group-[.toast]:!bg-muted group-[.toast]:!text-muted-foreground group-[.toast]:!text-xs",
          ...toastOptions?.classNames,
        },
      }}
      {...props}
    />
  );
}
