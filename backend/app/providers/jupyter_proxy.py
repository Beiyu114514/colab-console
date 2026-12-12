import asyncio
import base64
from collections.abc import AsyncIterator
import json
from typing import Any, Optional
from urllib.parse import quote
import uuid

import httpx
import websockets
from websockets import exceptions as ws_exceptions

from app.providers.base import ColabAPIError, ExecResult, JupyterProxyProvider, RuntimeConnection


def _extract_jupyter_json_404_message(resp: httpx.Response) -> Optional[str]:
    """Detects genuine Jupyter Server JSON 404s (e.g. missing file/kernel/session) vs Colab proxy 404s."""
    ct = (resp.headers.get("content-type") or "").lower()
    if "application/json" not in ct:
        return None
    try:
        payload = resp.json()
    except Exception:
        return None
    if isinstance(payload, dict):
        msg = payload.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return None


def _ws_handshake_status(exc: Exception) -> Optional[int]:
    resp = getattr(exc, "response", None)
    if resp is not None:
        code = getattr(resp, "status_code", None)
        if isinstance(code, int):
            return code
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    return None


def _sanitize_jupyter_path(path: str, *, allow_empty: bool = False) -> str:
    raw = (path or "").strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
        raise ColabAPIError("Invalid file path.", status_code=400, reason="INVALID_PATH")
    trimmed = raw.lstrip("/")
    if not trimmed:
        if allow_empty:
            return ""
        raise ColabAPIError("Path must not be empty.", status_code=400, reason="INVALID_PATH")
    parts: list[str] = []
    for seg in trimmed.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ColabAPIError("Path traversal ('..') is forbidden.", status_code=400, reason="INVALID_PATH")
        parts.append(seg)
    if not parts and not allow_empty:
        raise ColabAPIError("Path must not be empty.", status_code=400, reason="INVALID_PATH")
    return "/".join(parts)


def _encode_jupyter_path(clean_path: str) -> str:
    if not clean_path:
        return ""
    return "/".join(quote(seg, safe="") for seg in clean_path.split("/"))


def _validate_jupyter_id(raw_id: str, label: str = "identifier") -> str:
    clean = (raw_id or "").strip()
    if (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or "\\" in clean
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean)
    ):
        raise ColabAPIError(f"Invalid Jupyter {label}.", status_code=400, reason="INVALID_IDENTIFIER")
    return clean


def _to_ws_url(http_url: str) -> str:
    url = http_url.rstrip("/")
    if url.startswith("https://"):
        return "wss://" + url[len("https://") :]
    if url.startswith("http://"):
        return "ws://" + url[len("http://") :]
    return url


class LiveJupyterProxyProvider(JupyterProxyProvider):
    """Talks directly to a Colab runtime's Jupyter Server via X-Colab-Runtime-Proxy-Token."""

    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                limits=httpx.Limits(max_connections=60, max_keepalive_connections=20),
            )
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None
        self._client_loop = None

    def _headers(self, conn: RuntimeConnection, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        h = {
            "X-Colab-Runtime-Proxy-Token": conn.proxy_token,
            "Accept": "application/json",
        }
        if extra:
            h.update(extra)
        return h

    async def _req(
        self,
        conn: RuntimeConnection,
        method: str,
        path: str,
        json_body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        timeout: float = 45.0,
    ) -> Any:
        url = f"{conn.proxy_url.rstrip('/')}/{path.lstrip('/')}"
        headers = self._headers(conn)
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        client = self._get_client()
        resp = await client.request(
            method=method,
            url=url,
            headers=headers,
            json=json_body,
            params=params,
            timeout=timeout,
        )
        if resp.status_code in (401, 403):
            raise ColabAPIError(
                f"Colab runtime proxy rejected token ({resp.status_code}): {resp.text[:300]}",
                status_code=resp.status_code,
                reason="PROXY_AUTH_EXPIRED",
            )
        if resp.status_code == 404:
            jmsg = _extract_jupyter_json_404_message(resp)
            if jmsg is not None:
                raise ColabAPIError(
                    f"Jupyter resource not found (404): {jmsg}",
                    status_code=404,
                    reason="JUPYTER_NOT_FOUND",
                )
            raise ColabAPIError(
                "Colab runtime proxy returned 404 (expired proxy token or stopped runtime).",
                status_code=404,
                reason="PROXY_NOT_FOUND",
            )
        if resp.status_code >= 400:
            raise ColabAPIError(
                f"Jupyter proxy error ({resp.status_code}): {resp.text[:400]}",
                status_code=resp.status_code,
            )
        if not resp.content:
            return None
        return resp.json()

    async def list_kernels(self, conn: RuntimeConnection) -> list[dict[str, Any]]:
        data = await self._req(conn, "GET", "/api/kernels")
        return data if isinstance(data, list) else []

    async def create_kernel(self, conn: RuntimeConnection, name: str = "python3") -> dict[str, Any]:
        return await self._req(conn, "POST", "/api/kernels", json_body={"name": name})

    async def delete_kernel(self, conn: RuntimeConnection, kernel_id: str) -> None:
        kid = _validate_jupyter_id(kernel_id, "kernel_id")
        await self._req(conn, "DELETE", f"/api/kernels/{quote(kid, safe='')}")

    async def list_sessions(self, conn: RuntimeConnection) -> list[dict[str, Any]]:
        data = await self._req(conn, "GET", "/api/sessions")
        return data if isinstance(data, list) else []

    async def create_session(
        self,
        conn: RuntimeConnection,
        path: str,
        name: str,
        kernel_name: str = "python3",
    ) -> dict[str, Any]:
        body = {
            "path": path,
            "name": name,
            "type": "notebook",
            "kernel": {"name": kernel_name},
        }
        return await self._req(conn, "POST", "/api/sessions", json_body=body)

    async def delete_session(self, conn: RuntimeConnection, session_id: str) -> None:
        sid = _validate_jupyter_id(session_id, "session_id")
        await self._req(conn, "DELETE", f"/api/sessions/{quote(sid, safe='')}")

    async def execute_python(
        self,
        conn: RuntimeConnection,
        code: str,
        kernel_id: Optional[str] = None,
        timeout_seconds: float = 60.0,
    ) -> ExecResult:
        created_ephemeral = False
        kid = kernel_id
        if not kid:
            k = await self.create_kernel(conn)
            kid = k["id"]
            created_ephemeral = True
        kid = _validate_jupyter_id(str(kid), "kernel_id")

        msg_id = uuid.uuid4().hex
        session_id = uuid.uuid4().hex
        ws_url = f"{_to_ws_url(conn.proxy_url)}/api/kernels/{quote(kid, safe='')}/channels?session_id={session_id}"
        req_msg = {
            "header": {
                "msg_id": msg_id,
                "username": "colab-console",
                "session": session_id,
                "msg_type": "execute_request",
                "version": "5.3",
            },
            "parent_header": {},
            "metadata": {},
            "content": {
                "code": code,
                "silent": False,
                "store_history": False,
                "user_expressions": {},
                "allow_stdin": False,
                "stop_on_error": True,
            },
            "buffers": [],
            "channel": "shell",
        }

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        result_text = ""
        error_name = ""
        error_value = ""

        try:
            try:
                ws_ctx = websockets.connect(
                    ws_url,
                    additional_headers={"X-Colab-Runtime-Proxy-Token": conn.proxy_token},
                    open_timeout=20,
                    max_size=16 * 1024 * 1024,
                )
                async with ws_ctx as ws:
                    await ws.send(json.dumps(req_msg))
                    deadline = asyncio.get_running_loop().time() + timeout_seconds
                    while True:
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            raise TimeoutError("Timed out waiting for Jupyter execute_request completion")
                        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                        if isinstance(raw, bytes):
                            continue
                        msg = json.loads(raw)
                        if msg.get("parent_header", {}).get("msg_id") != msg_id:
                            continue
                        mtype = msg.get("msg_type")
                        content = msg.get("content", {})
                        if mtype == "stream":
                            if content.get("name") == "stderr":
                                stderr_chunks.append(content.get("text", ""))
                            else:
                                stdout_chunks.append(content.get("text", ""))
                        elif mtype == "execute_result":
                            result_text = str(content.get("data", {}).get("text/plain", ""))
                        elif mtype == "error":
                            error_name = str(content.get("ename", "Error"))
                            error_value = str(content.get("evalue", ""))
                            tb = "\n".join(content.get("traceback", []))
                            if tb:
                                stderr_chunks.append(tb)
                        elif mtype == "status" and content.get("execution_state") == "idle":
                            break
            except ws_exceptions.WebSocketException as exc:
                status = _ws_handshake_status(exc)
                if status in (401, 403):
                    raise ColabAPIError(
                        f"Colab runtime WebSocket rejected proxy token ({status}): {exc}",
                        status_code=status,
                        reason="PROXY_AUTH_EXPIRED",
                    ) from exc
                if status == 404:
                    raise ColabAPIError(
                        f"Colab runtime WebSocket returned 404 (expired token, dead kernel, or stopped runtime): {exc}",
                        status_code=404,
                        reason="PROXY_NOT_FOUND",
                    ) from exc
                raise ColabAPIError(
                    f"Jupyter kernel WebSocket error: {exc}",
                    status_code=status or 502,
                    reason="WS_ERROR",
                ) from exc
        finally:
            if created_ephemeral and kid:
                try:
                    await self.delete_kernel(conn, kid)
                except Exception:
                    pass

        return ExecResult(
            stdout="".join(stdout_chunks),
            stderr="".join(stderr_chunks),
            result=result_text,
            error_name=error_name,
            error_value=error_value,
            exit_code=1 if error_name else 0,
        )

    async def list_files(self, conn: RuntimeConnection, path: str = "content") -> list[dict[str, Any]]:
        clean = _sanitize_jupyter_path(path, allow_empty=True)
        encoded = _encode_jupyter_path(clean)
        endpoint = f"/api/contents/{encoded}" if encoded else "/api/contents"
        data = await self._req(conn, "GET", endpoint, params={"content": "1"})
        if not isinstance(data, dict):
            return []
        entries = data.get("content") or []
        results: list[dict[str, Any]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            results.append(
                {
                    "name": item.get("name", ""),
                    "path": item.get("path", ""),
                    "type": "directory" if item.get("type") == "directory" else "file",
                    "size": item.get("size"),
                    "last_modified": item.get("last_modified"),
                    "mimetype": item.get("mimetype"),
                }
            )
        results.sort(key=lambda x: (0 if x["type"] == "directory" else 1, x["name"].lower()))
        return results

    async def ensure_directory(self, conn: RuntimeConnection, path: str) -> None:
        parts = [p for p in _sanitize_jupyter_path(path).split("/") if p]
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else part
            encoded = _encode_jupyter_path(current)
            try:
                await self._req(conn, "PUT", f"/api/contents/{encoded}", json_body={"type": "directory"})
            except ColabAPIError as exc:
                if exc.status_code not in (400, 409):
                    raise

    async def upload_file(
        self,
        conn: RuntimeConnection,
        path: str,
        data: bytes,
        chunk_size: int = 32 * 1024 * 1024,
    ) -> None:
        clean = _sanitize_jupyter_path(path)
        encoded = _encode_jupyter_path(clean)
        parent = "/".join(clean.split("/")[:-1])
        if parent:
            await self.ensure_directory(conn, parent)

        if len(data) <= chunk_size:
            payload = {
                "type": "file",
                "format": "base64",
                "content": base64.b64encode(data).decode("ascii"),
            }
            await self._req(conn, "PUT", f"/api/contents/{encoded}", json_body=payload, timeout=120.0)
            return

        # Colab docs: send pieces with chunk=1, 2, ... and chunk=-1 on the final piece (<50MB each)
        total_chunks = (len(data) + chunk_size - 1) // chunk_size
        for idx in range(total_chunks):
            start = idx * chunk_size
            piece = data[start : start + chunk_size]
            chunk_num = -1 if idx == total_chunks - 1 else idx + 1
            payload = {
                "type": "file",
                "format": "base64",
                "content": base64.b64encode(piece).decode("ascii"),
                "chunk": chunk_num,
            }
            await self._req(conn, "PUT", f"/api/contents/{encoded}", json_body=payload, timeout=120.0)

    async def delete_file(self, conn: RuntimeConnection, path: str) -> None:
        clean = _sanitize_jupyter_path(path)
        if clean in ("content", "tmp"):
            raise ColabAPIError("Deleting runtime system directory is forbidden", status_code=400)
        encoded = _encode_jupyter_path(clean)
        await self._req(conn, "DELETE", f"/api/contents/{encoded}")

    async def download_file_stream(
        self,
        conn: RuntimeConnection,
        path: str,
        range_header: Optional[str] = None,
    ) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
        clean = _sanitize_jupyter_path(path)
        encoded = _encode_jupyter_path(clean)
        url = f"{conn.proxy_url.rstrip('/')}/files/{encoded}"
        headers = {"X-Colab-Runtime-Proxy-Token": conn.proxy_token}
        if range_header:
            headers["Range"] = range_header

        client = self._get_client()
        req = client.build_request("GET", url, headers=headers, timeout=None)
        resp = await client.send(req, stream=True)
        if resp.status_code >= 400:
            body = await resp.aread()
            await resp.aclose()
            reason = (
                "PROXY_AUTH_EXPIRED"
                if resp.status_code in (401, 403)
                else ("PROXY_NOT_FOUND" if resp.status_code == 404 else "")
            )
            raise ColabAPIError(
                f"Download failed ({resp.status_code}): {body.decode('utf-8', errors='replace')[:300]}",
                status_code=resp.status_code,
                reason=reason,
            )

        out_headers: dict[str, str] = {}
        for k in ("content-type", "content-length", "content-range", "accept-ranges", "etag"):
            if k in resp.headers:
                out_headers[k] = resp.headers[k]

        async def _iter() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes(chunk_size=64 * 1024):
                    yield chunk
            finally:
                await resp.aclose()

        return resp.status_code, out_headers, _iter()
