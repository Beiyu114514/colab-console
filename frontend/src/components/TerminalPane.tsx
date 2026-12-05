"use client";

import React, { useEffect, useImperativeHandle, useRef, useState } from "react";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { wsAuthUrl } from "@/lib/api";

export interface TerminalHandle {
  sendCommand: (cmd: string) => void;
  reconnect: () => void;
}

export const TerminalPane = React.forwardRef<
  TerminalHandle,
  { runtimeId: string; onStateChange?: (state: "connecting" | "open" | "closed") => void }
>(function TerminalPane({ runtimeId, onStateChange }, ref) {
  const containerRef = useRef<HTMLDivElement>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const termRef = useRef<Terminal | null>(null);
  const [nonce, setNonce] = useState(0);

  useImperativeHandle(ref, () => ({
    sendCommand: (cmd: string) => {
      if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
        wsRef.current.send(JSON.stringify({ type: "input", data: cmd + "\n" }));
      }
    },
    reconnect: () => setNonce((n) => n + 1),
  }));

  useEffect(() => {
    if (!containerRef.current || !runtimeId) return;

    const term = new Terminal({
      cursorBlink: true,
      fontSize: 13,
      fontFamily: "JetBrains Mono, ui-monospace, SFMono-Regular, monospace",
      theme: {
        background: "#090d16",
        foreground: "#e2e8f0",
        cursor: "#38bdf8",
        selectionBackground: "#1e3a5f",
      },
    });
    const fitAddon = new FitAddon();
    term.loadAddon(fitAddon);
    term.open(containerRef.current);
    fitAddon.fit();
    termRef.current = term;

    let disposed = false;
    onStateChange?.("connecting");
    const ws = new WebSocket(wsAuthUrl(`/api/v1/runtimes/${runtimeId}/terminal`));
    wsRef.current = ws;

    ws.onopen = () => {
      if (disposed) return;
      onStateChange?.("open");
      fitAddon.fit();
      ws.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
    };

    ws.onmessage = (ev) => {
      if (disposed) return;
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "output" && typeof msg.data === "string") {
          term.write(msg.data);
        }
      } catch {
        term.write(String(ev.data));
      }
    };

    ws.onclose = () => {
      if (disposed) return;
      onStateChange?.("closed");
      term.write("\r\n\x1b[33m[连接已断开，点击「重连」恢复终端]\x1b[0m\r\n");
    };

    const dataDisposable = term.onData((data) => {
      if (!disposed && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "input", data }));
      }
    });

    const handleResize = () => {
      if (disposed) return;
      fitAddon.fit();
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
      }
    };
    window.addEventListener("resize", handleResize);

    return () => {
      disposed = true;
      window.removeEventListener("resize", handleResize);
      dataDisposable.dispose();
      ws.onopen = null;
      ws.onmessage = null;
      ws.onclose = null;
      ws.close();
      term.dispose();
    };
  }, [runtimeId, nonce, onStateChange]);

  return (
    <div
      ref={containerRef}
      className="h-[520px] w-full overflow-hidden rounded-b-xl bg-[#090d16] p-2"
    />
  );
});
