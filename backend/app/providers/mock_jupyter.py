import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
import mimetypes
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Optional
import uuid

from app.core.config import get_settings
from app.providers.base import ColabAPIError, ExecResult, JupyterProxyProvider, RuntimeConnection

_SAFE_PASSTHROUGH_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "PYTHONUNBUFFERED",
)


def build_mock_subprocess_env(
    root: Path,
    cwd: Path,
    extra: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """Constructs a minimal sanitized env for mock subprocesses so host secrets never leak."""
    env: dict[str, str] = {}
    for key in _SAFE_PASSTHROUGH_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    tmp_dir = root / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(cwd)
    env["PWD"] = str(cwd)
    env["TMPDIR"] = str(tmp_dir)
    if extra:
        env.update(extra)
    return env


class MockJupyterProxyProvider(JupyterProxyProvider):
    """
    Local sandbox implementation of JupyterProxyProvider.
    Actually executes Python/shell workloads and stores files under /tmp/colab-console-mock/{rid}/.
    """

    def __init__(self) -> None:
        self._kernels: dict[str, dict[str, dict[str, Any]]] = {}
        self._sessions: dict[str, dict[str, dict[str, Any]]] = {}

    def _fs_root(self, conn: RuntimeConnection) -> Path:
        rid = conn.resource_name.split("/")[-1]
        root = Path(get_settings().mock_root_dir) / rid
        (root / "content").mkdir(parents=True, exist_ok=True)
        (root / "tmp" / "colab_console").mkdir(parents=True, exist_ok=True)
        return root

    def _resolve_safe_path(self, conn: RuntimeConnection, rel_path: str) -> Path:
        root = self._fs_root(conn).resolve()
        raw = (rel_path or "").strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
            raise ColabAPIError("Invalid file path", status_code=400, reason="INVALID_PATH")
        clean = raw.lstrip("/")
        if any(seg == ".." for seg in clean.split("/")):
            raise ColabAPIError("Path traversal outside runtime root is forbidden", status_code=400)
        target = (root / clean).resolve() if clean else root
        if target != root and root not in target.parents:
            raise ColabAPIError("Path traversal outside runtime root is forbidden", status_code=400)
        return target

    def _ensure_default_kernel(self, conn: RuntimeConnection) -> dict[str, Any]:
        km = self._kernels.setdefault(conn.resource_name, {})
        if not km:
            kid = uuid.uuid4().hex
            km[kid] = {
                "id": kid,
                "name": "python3",
                "execution_state": "idle",
                "last_activity": datetime.now(timezone.utc).isoformat(),
                "connections": 1,
            }
        return next(iter(km.values()))

    async def list_kernels(self, conn: RuntimeConnection) -> list[dict[str, Any]]:
        self._ensure_default_kernel(conn)
        return list(self._kernels[conn.resource_name].values())

    async def create_kernel(self, conn: RuntimeConnection, name: str = "python3") -> dict[str, Any]:
        km = self._kernels.setdefault(conn.resource_name, {})
        kid = uuid.uuid4().hex
        k = {
            "id": kid,
            "name": name,
            "execution_state": "idle",
            "last_activity": datetime.now(timezone.utc).isoformat(),
            "connections": 1,
        }
        km[kid] = k
        return k

    async def delete_kernel(self, conn: RuntimeConnection, kernel_id: str) -> None:
        self._kernels.get(conn.resource_name, {}).pop(kernel_id, None)

    async def list_sessions(self, conn: RuntimeConnection) -> list[dict[str, Any]]:
        return list(self._sessions.get(conn.resource_name, {}).values())

    async def create_session(
        self,
        conn: RuntimeConnection,
        path: str,
        name: str,
        kernel_name: str = "python3",
    ) -> dict[str, Any]:
        kernel = await self.create_kernel(conn, kernel_name)
        sid = uuid.uuid4().hex
        sess = {
            "id": sid,
            "path": path,
            "name": name,
            "type": "notebook",
            "kernel": kernel,
        }
        self._sessions.setdefault(conn.resource_name, {})[sid] = sess
        return sess

    async def delete_session(self, conn: RuntimeConnection, session_id: str) -> None:
        sess = self._sessions.get(conn.resource_name, {}).pop(session_id, None)
        if sess and sess.get("kernel", {}).get("id"):
            await self.delete_kernel(conn, sess["kernel"]["id"])

    async def execute_python(
        self,
        conn: RuntimeConnection,
        code: str,
        kernel_id: Optional[str] = None,
        timeout_seconds: float = 60.0,
    ) -> ExecResult:
        if not get_settings().allow_mock_local_exec:
            raise ColabAPIError(
                "Local code execution in mock mode is disabled. "
                "Set ALLOW_MOCK_LOCAL_EXEC=true only in trusted local development environments.",
                status_code=403,
                reason="MOCK_LOCAL_EXEC_DISABLED",
            )
        root = self._fs_root(conn)
        cwd = root / "content"
        env = build_mock_subprocess_env(
            root,
            cwd,
            {
                "COLAB_MOCK_ROOT": str(root),
                "COLAB_RUNTIME_ID": conn.runtime_id,
                "COLAB_ACCELERATOR": conn.accelerator or "CPU",
                "COLAB_VARIANT": conn.variant,
                "COLAB_SHAPE": conn.shape,
            },
        )

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            code,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except TimeoutError:
            proc.kill()
            await proc.communicate()
            return ExecResult(
                stderr="Execution timed out",
                error_name="TimeoutError",
                error_value=f"Exceeded {timeout_seconds}s",
                exit_code=124,
            )

        # Touch kernel activity
        k = self._ensure_default_kernel(conn)
        k["last_activity"] = datetime.now(timezone.utc).isoformat()

        rc = proc.returncode or 0
        return ExecResult(
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            exit_code=rc,
            error_name="RuntimeError" if rc != 0 else "",
            error_value=f"Exit code {rc}" if rc != 0 else "",
        )

    async def list_files(self, conn: RuntimeConnection, path: str = "content") -> list[dict[str, Any]]:
        target = self._resolve_safe_path(conn, path or "content")
        if not target.exists():
            raise ColabAPIError(f"Path not found: {path}", status_code=404)
        if not target.is_dir():
            raise ColabAPIError(f"Path is not a directory: {path}", status_code=400)

        root = self._fs_root(conn).resolve()
        entries: list[dict[str, Any]] = []
        for child in target.iterdir():
            st = child.stat()
            rel = child.resolve().relative_to(root).as_posix()
            is_dir = child.is_dir()
            mtype, _ = mimetypes.guess_type(child.name)
            entries.append(
                {
                    "name": child.name,
                    "path": rel,
                    "type": "directory" if is_dir else "file",
                    "size": None if is_dir else st.st_size,
                    "last_modified": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    "mimetype": None if is_dir else (mtype or "application/octet-stream"),
                }
            )
        entries.sort(key=lambda x: (0 if x["type"] == "directory" else 1, x["name"].lower()))
        return entries

    async def ensure_directory(self, conn: RuntimeConnection, path: str) -> None:
        target = self._resolve_safe_path(conn, path)
        target.mkdir(parents=True, exist_ok=True)

    async def upload_file(
        self,
        conn: RuntimeConnection,
        path: str,
        data: bytes,
        chunk_size: int = 32 * 1024 * 1024,
    ) -> None:
        target = self._resolve_safe_path(conn, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Simulate chunked write to exercise the same boundary semantics
        with target.open("wb") as fp:
            for i in range(0, len(data), chunk_size):
                fp.write(data[i : i + chunk_size])

    async def delete_file(self, conn: RuntimeConnection, path: str) -> None:
        root = self._fs_root(conn).resolve()
        target = self._resolve_safe_path(conn, path)
        protected = {root, (root / "content").resolve(), (root / "tmp").resolve()}
        if target in protected:
            raise ColabAPIError(
                "Deleting runtime root or protected system directory is forbidden",
                status_code=400,
                reason="FORBIDDEN_DELETE_ROOT",
            )
        if not target.exists():
            raise ColabAPIError(f"File not found: {path}", status_code=404)
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()

    async def download_file_stream(
        self,
        conn: RuntimeConnection,
        path: str,
        range_header: Optional[str] = None,
    ) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
        target = self._resolve_safe_path(conn, path)
        if not target.exists() or not target.is_file():
            raise ColabAPIError(f"File not found: {path}", status_code=404)

        file_size = target.stat().st_size
        start = 0
        end = file_size - 1
        status = 200
        mtype, _ = mimetypes.guess_type(target.name)
        headers: dict[str, str] = {
            "content-type": mtype or "application/octet-stream",
            "accept-ranges": "bytes",
        }

        if range_header and range_header.strip().lower().startswith("bytes="):
            spec = range_header.strip()[6:].split(",")[0].strip()
            if "-" in spec:
                s_part, _, e_part = spec.partition("-")
                s_part = s_part.strip()
                e_part = e_part.strip()
                parsed_ok = False
                if not s_part and e_part:
                    # Suffix range: bytes=-N (last N bytes)
                    try:
                        suffix_len = int(e_part)
                        if suffix_len > 0:
                            if file_size == 0:
                                start, end = 0, -1
                            else:
                                start = max(0, file_size - suffix_len)
                                end = file_size - 1
                                status = 206
                                headers["content-range"] = f"bytes {start}-{end}/{file_size}"
                            parsed_ok = True
                    except ValueError:
                        parsed_ok = False
                elif s_part:
                    try:
                        req_start = int(s_part)
                        req_end = int(e_part) if e_part else file_size - 1
                        if req_start >= 0 and (not e_part or req_end >= req_start):
                            if file_size == 0 or req_start >= file_size:
                                raise ColabAPIError(
                                    "Requested range not satisfiable",
                                    status_code=416,
                                    reason="RANGE_NOT_SATISFIABLE",
                                )
                            start = req_start
                            end = min(file_size - 1, req_end)
                            status = 206
                            headers["content-range"] = f"bytes {start}-{end}/{file_size}"
                            parsed_ok = True
                    except ValueError:
                        parsed_ok = False
                if not parsed_ok and status != 206:
                    # Per RFC 9110, ignore syntactically invalid Range headers and serve full 200
                    start = 0
                    end = file_size - 1

        length = max(0, end - start + 1) if file_size > 0 else 0
        headers["content-length"] = str(length)

        async def _iter() -> AsyncIterator[bytes]:
            with target.open("rb") as fp:
                fp.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fp.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return status, headers, _iter()
