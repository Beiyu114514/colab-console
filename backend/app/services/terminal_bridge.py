import asyncio
import fcntl
import json
import os
from pathlib import Path
import pty
import signal
import struct
import termios

from fastapi import WebSocket, WebSocketDisconnect
from sqlmodel import Session
import websockets

from app.core.config import get_settings
from app.core.db import get_engine
from app.models.entities import RuntimeRecord
from app.providers.base import ColabAPIError, RuntimeConnection
from app.providers.mock_jupyter import build_mock_subprocess_env
from app.providers.registry import registry
from app.services.monitor import build_runtime_connection
from app.services.token_refresher import refresh_single_runtime_token


def _ws_exc_status_code(exc: Exception) -> int | None:
    resp = getattr(exc, "response", None)
    if resp is not None:
        code = getattr(resp, "status_code", None)
        if isinstance(code, int):
            return code
    code = getattr(exc, "status_code", None)
    return code if isinstance(code, int) else None


def _load_latest_conn(runtime_id: str, fallback: RuntimeConnection) -> RuntimeConnection:
    with Session(get_engine()) as session:
        rt = session.get(RuntimeRecord, runtime_id)
        if rt is not None and rt.status == "READY":
            return build_runtime_connection(rt)
    return fallback


async def _refresh_live_conn(runtime_id: str, failed_token: str) -> RuntimeConnection | None:
    with Session(get_engine()) as session:
        rt = session.get(RuntimeRecord, runtime_id)
        if rt is None or rt.status != "READY":
            return None
        control = registry.get_control(rt.provider_mode)
        refreshed = await refresh_single_runtime_token(
            session,
            rt,
            control,
            rt.provider_mode,
            failed_proxy_token=failed_token,
        )
        if refreshed.status != "READY":
            return None
        return build_runtime_connection(refreshed)


def _to_ws_url(http_url: str) -> str:
    url = http_url.rstrip("/")
    if url.startswith("https://"):
        return "wss://" + url[len("https://") :]
    if url.startswith("http://"):
        return "ws://" + url[len("http://") :]
    return url


async def bridge_terminal_websocket(websocket: WebSocket, runtime: RuntimeRecord) -> None:
    """
    Dual-mode interactive terminal bridge:
    - Mock mode: real local PTY (/bin/bash) rooted at the sandbox runtime's /content directory.
    - Live mode: attempts native Colab /colab/tty WebSocket first; falls back to Jupyter Kernel interactive shell.
    """
    await websocket.accept()
    conn = build_runtime_connection(runtime)

    if runtime.provider_mode == "mock":
        await _bridge_mock_pty(websocket, runtime, conn)
        return

    # Live mode: try native /colab/tty first (mirrors googlecolab/colab-vscode protocol)
    try:
        await _bridge_live_colab_tty(websocket, conn)
        return
    except Exception as exc:
        if _ws_exc_status_code(exc) in (401, 403, 404):
            try:
                refreshed_conn = await _refresh_live_conn(runtime.id, conn.proxy_token)
                if refreshed_conn is not None and refreshed_conn.proxy_token != conn.proxy_token:
                    conn = refreshed_conn
                    await _bridge_live_colab_tty(websocket, conn)
                    return
            except Exception as retry_exc:
                exc = retry_exc
        await websocket.send_json(
            {
                "type": "output",
                "data": (
                    f"\r\n\x1b[33m[Colab Console] Native /colab/tty unavailable ({exc}); "
                    f"falling back to Jupyter Kernel shell mode.\x1b[0m\r\n"
                ),
            }
        )
        await _bridge_jupyter_kernel_shell(websocket, runtime.id, conn)


async def _bridge_mock_pty(
    websocket: WebSocket,
    runtime: RuntimeRecord,
    conn: RuntimeConnection,
) -> None:
    if not get_settings().allow_mock_local_exec:
        await websocket.send_json(
            {
                "type": "output",
                "data": (
                    "\x1b[31m[Colab Console] Local PTY execution in mock mode is disabled "
                    "(ALLOW_MOCK_LOCAL_EXEC=false).\x1b[0m\r\n"
                ),
            }
        )
        await websocket.close(code=4403, reason="Mock local terminal disabled")
        return

    rid = runtime.resource_name.split("/")[-1]
    root = Path(get_settings().mock_root_dir) / rid
    cwd = root / "content"
    cwd.mkdir(parents=True, exist_ok=True)

    master_fd, slave_fd = pty.openpty()
    env = build_mock_subprocess_env(
        root,
        cwd,
        {
            "TERM": "xterm-256color",
            "COLAB_MOCK_ROOT": str(root),
            "COLAB_RUNTIME_ID": runtime.id,
            "COLAB_ACCELERATOR": runtime.accelerator or "CPU",
            "PS1": f"\\[\x1b[36m\\]colab@{runtime.display_name or rid}\\[\x1b[0m\\]:\\[\x1b[34m\\]\\w\\[\x1b[0m\\]$ ",
        },
    )

    if os.path.exists("/bin/bash"):
        shell_cmd = ["/bin/bash", "--norc", "--noprofile"]
    else:
        shell_cmd = ["/bin/sh"]
    proc = await asyncio.create_subprocess_exec(
        *shell_cmd,
        cwd=str(cwd),
        env=env,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        start_new_session=True,
    )
    os.close(slave_fd)

    banner = (
        f"\x1b[36mConnected to Colab Sandbox PTY\x1b[0m "
        f"({runtime.display_name} · {runtime.accelerator or 'CPU'} · {runtime.resource_name})\r\n"
    )
    await websocket.send_json({"type": "output", "data": banner})

    loop = asyncio.get_running_loop()
    read_queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    def _on_readable() -> None:
        try:
            chunk = os.read(master_fd, 4096)
            if chunk:
                read_queue.put_nowait(chunk)
            else:
                read_queue.put_nowait(None)
        except OSError:
            read_queue.put_nowait(None)

    loop.add_reader(master_fd, _on_readable)

    async def _pump_pty_to_ws() -> None:
        while True:
            chunk = await read_queue.get()
            if chunk is None:
                break
            await websocket.send_json({"type": "output", "data": chunk.decode("utf-8", errors="replace")})

    pump_task = asyncio.create_task(_pump_pty_to_ws())
    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            mtype = msg.get("type")
            if mtype == "input":
                data = str(msg.get("data", ""))
                os.write(master_fd, data.encode("utf-8"))
            elif mtype == "resize":
                cols = max(20, int(msg.get("cols", 80)))
                rows = max(5, int(msg.get("rows", 24)))
                winsize = struct.pack("HHHH", rows, cols, 0, 0)
                try:
                    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
                except OSError:
                    pass
    except WebSocketDisconnect:
        pass
    finally:
        loop.remove_reader(master_fd)
        pump_task.cancel()
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()


async def _bridge_live_colab_tty(websocket: WebSocket, conn: RuntimeConnection) -> None:
    tty_url = f"{_to_ws_url(conn.proxy_url)}/colab/tty"
    async with websockets.connect(
        tty_url,
        additional_headers={"X-Colab-Runtime-Proxy-Token": conn.proxy_token},
        open_timeout=10,
    ) as upstream:
        await websocket.send_json(
            {"type": "output", "data": "\x1b[32mConnected to Colab Native TTY (/colab/tty)\x1b[0m\r\n"}
        )

        async def _upstream_to_client() -> None:
            async for raw in upstream:
                if isinstance(raw, bytes):
                    await websocket.send_json({"type": "output", "data": raw.decode("utf-8", errors="replace")})
                else:
                    try:
                        parsed = json.loads(raw)
                        if "data" in parsed:
                            await websocket.send_json({"type": "output", "data": parsed["data"]})
                            continue
                    except Exception:
                        pass
                    await websocket.send_json({"type": "output", "data": raw})

        task = asyncio.create_task(_upstream_to_client())
        try:
            while True:
                raw = await websocket.receive_text()
                msg = json.loads(raw)
                if msg.get("type") == "input":
                    await upstream.send(json.dumps({"data": str(msg.get("data", ""))}))
                elif msg.get("type") == "resize":
                    await upstream.send(
                        json.dumps({"cols": int(msg.get("cols", 80)), "rows": int(msg.get("rows", 24))})
                    )
        except WebSocketDisconnect:
            pass
        finally:
            task.cancel()


async def _bridge_jupyter_kernel_shell(
    websocket: WebSocket,
    runtime_id: str,
    conn: RuntimeConnection,
) -> None:
    """Line-buffered shell fallback executing commands via standard Jupyter Kernel execute_python."""
    jupyter = registry.get_jupyter("live")
    conn = _load_latest_conn(runtime_id, conn)
    try:
        kernel = await jupyter.create_kernel(conn)
    except ColabAPIError as exc:
        if exc.status_code in (401, 403, 404):
            refreshed = await _refresh_live_conn(runtime_id, conn.proxy_token)
            if refreshed is None:
                raise
            conn = refreshed
            kernel = await jupyter.create_kernel(conn)
        else:
            raise
    kernel_id = kernel["id"]
    buf = ""
    await websocket.send_json({"type": "output", "data": "colab-kernel$ "})
    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            if msg.get("type") != "input":
                continue
            data = str(msg.get("data", ""))
            for ch in data:
                if ch in ("\r", "\n"):
                    cmd = buf.strip()
                    buf = ""
                    await websocket.send_json({"type": "output", "data": "\r\n"})
                    if cmd:
                        # Reload the latest rotated proxy token from DB before running each command
                        conn = _load_latest_conn(runtime_id, conn)
                        py_code = (
                            "import subprocess, sys\n"
                            f"r = subprocess.run({cmd!r}, shell=True, cwd='/content', capture_output=True, text=True)\n"
                            "sys.stdout.write(r.stdout)\n"
                            "sys.stderr.write(r.stderr)\n"
                        )
                        try:
                            res = await jupyter.execute_python(
                                conn, py_code, kernel_id=kernel_id, timeout_seconds=120.0
                            )
                        except ColabAPIError as exc:
                            if exc.status_code in (401, 403, 404):
                                refreshed = await _refresh_live_conn(runtime_id, conn.proxy_token)
                                if refreshed is not None:
                                    conn = refreshed
                                # Recreate shell kernel if the previous one died/was cleared
                                try:
                                    res = await jupyter.execute_python(
                                        conn, py_code, kernel_id=kernel_id, timeout_seconds=120.0
                                    )
                                except ColabAPIError:
                                    new_k = await jupyter.create_kernel(conn)
                                    kernel_id = new_k["id"]
                                    res = await jupyter.execute_python(
                                        conn, py_code, kernel_id=kernel_id, timeout_seconds=120.0
                                    )
                            else:
                                raise
                        out = (res.stdout + res.stderr).replace("\n", "\r\n")
                        if out:
                            await websocket.send_json({"type": "output", "data": out})
                    await websocket.send_json({"type": "output", "data": "colab-kernel$ "})
                elif ch == "\x7f":
                    if buf:
                        buf = buf[:-1]
                        await websocket.send_json({"type": "output", "data": "\b \b"})
                else:
                    buf += ch
                    await websocket.send_json({"type": "output", "data": ch})
    except WebSocketDisconnect:
        pass
    finally:
        try:
            latest_conn = _load_latest_conn(runtime_id, conn)
            await jupyter.delete_kernel(latest_conn, kernel_id)
        except Exception:
            pass
