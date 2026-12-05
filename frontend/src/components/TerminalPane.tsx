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
  const onStateChangeRef = useRef(onStateChange);
  const [nonce, setNonce] = useState(0);

  useEffect(() => {
    onStateChangeRef.current = onStateChange;
  }, [onStateChange]);

  useImperativeHandle(ref, () => ({
    sendCommand: (cmd: string) => {
      if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
        wsRef.current.send(JSON.stringify({ type: "input", data: cmd + "\n" }));
      }
    },
    reconnect: () => setNonce((n) => n + 1),
  }));

  useEffect(() => {
    const el = containerRef.current;
    if (!el || !runtimeId) return;

    const term = new Terminal({
      cursorBlink: true,
      fontSize: 13,
      lineHeight: 1.35,
      fontFamily: "JetBrains Mono, ui-monospace, SFMono-Regular, Menlo, monospace",
      theme: {
        background: "#09090b",
        foreground: "#fafafa",
        cursor: "#fafafa",
        selectionBackground: "#27272a",
      },
    });
    const fitAddon = new FitAddon();
    term.loadAddon(fitAddon);
    term.open(el);
    try {
      fitAddon.fit();
    } catch {
      // Container may not be laid out yet; ResizeObserver will fit once sized
    }
    termRef.current = term;

    let disposed = false;
    onStateChangeRef.current?.("connecting");
    const ws = new WebSocket(wsAuthUrl(`/api/v1/runtimes/${runtimeId}/terminal`));
    wsRef.current = ws;

    const sendResize = () => {
      if (disposed) return;
      try {
        fitAddon.fit();
      } catch {
        return;
      }
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
      }
    };

    ws.onopen = () => {
      if (disposed) return;
      onStateChangeRef.current?.("open");
      sendResize();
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

    ws.onclose = (ev) => {
      if (disposed) return;
      onStateChangeRef.current?.("closed");
      const reason = ev.reason ? `（${ev.reason}）` : "";
      term.write(`\r\n\x1b[33m[连接已断开${reason}，点击右上角「重连」恢复终端]\x1b[0m\r\n`);
    };

    const dataDisposable = term.onData((data) => {
      if (!disposed && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "input", data }));
      }
    });

    const ro = new ResizeObserver(() => sendResize());
    ro.observe(el);

    return () => {
      disposed = true;
      ro.disconnect();
      dataDisposable.dispose();
      ws.onopen = null;
      ws.onmessage = null;
      ws.onclose = null;
      ws.close();
      term.dispose();
    };
  }, [runtimeId, nonce]);

  return (
    <div
      ref={containerRef}
      className="h-[520px] w-full overflow-hidden rounded-b-lg bg-background p-2.5"
    />
  );
});
