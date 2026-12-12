import asyncio
from pathlib import PurePosixPath
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlmodel import Session

from app.core.config import get_settings
from app.core.db import get_engine, get_session
from app.core.security import (
    authenticate_websocket_user,
    is_allowed_websocket_origin,
    require_operator,
    require_stream_viewer,
    require_viewer,
)
from app.models.entities import RuntimeRecord, User
from app.models.schemas import FileEntryOut
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.monitor import run_with_runtime_proxy_retry
from app.services.terminal_bridge import bridge_terminal_websocket

router = APIRouter(prefix="/api/v1", tags=["files-terminal"])

_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB incremental read buffer


def _sanitize_filename(raw_name: Optional[str], fallback: str = "download.bin") -> str:
    cleaned = (raw_name or "").replace("\\", "/")
    cleaned = "".join(ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127)
    name = PurePosixPath(cleaned).name
    if not name or name in (".", ".."):
        return fallback
    return name


def build_content_disposition(path: str) -> str:
    """Builds an RFC 5987 ASCII-safe Content-Disposition header supporting UTF-8 filenames."""
    name = _sanitize_filename(path, fallback="download.bin")
    ascii_chars = []
    for ch in name:
        code = ord(ch)
        if 32 <= code <= 126 and ch not in ('"', "\\", ";"):
            ascii_chars.append(ch)
        else:
            ascii_chars.append("_")
    ascii_name = "".join(ascii_chars).strip(" .")
    if not ascii_name or set(ascii_name) <= {"_", "."}:
        suffix = PurePosixPath(name).suffix
        safe_suffix = "".join(ch for ch in suffix if 33 <= ord(ch) <= 126 and ch not in ('"', "\\", ";"))
        ascii_name = f"download{safe_suffix or '.bin'}"
    utf8_encoded = quote(name, safe="")
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_encoded}'


async def _read_upload_bounded(file: UploadFile, max_bytes: int) -> bytes:
    buf = bytearray()
    try:
        while True:
            chunk = await file.read(_UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            if len(buf) + len(chunk) > max_bytes:
                raise ColabAPIError(
                    f"Uploaded file exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB).",
                    status_code=413,
                    reason="FILE_TOO_LARGE",
                )
            buf.extend(chunk)
    finally:
        await file.close()
    return bytes(buf)


class MkdirIn(BaseModel):
    path: str


def _get_ready_runtime(session: Session, runtime_id: str) -> RuntimeRecord:
    rt = session.get(RuntimeRecord, runtime_id)
    if not rt or rt.status != "READY":
        raise ColabAPIError("Runtime not found or not READY", status_code=400)
    return rt


@router.get("/runtimes/{runtime_id}/files", response_model=list[FileEntryOut])
async def list_runtime_files(
    runtime_id: str,
    path: str = Query(default="content"),
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> list[FileEntryOut]:
    rt = _get_ready_runtime(session, runtime_id)
    jupyter = registry.get_jupyter(rt.provider_mode)
    items = await run_with_runtime_proxy_retry(session, rt, lambda c: jupyter.list_files(c, path=path))
    return [FileEntryOut(**i) for i in items]


@router.post("/runtimes/{runtime_id}/files/mkdir")
async def mkdir_runtime_file(
    runtime_id: str,
    body: MkdirIn,
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    rt = _get_ready_runtime(session, runtime_id)
    jupyter = registry.get_jupyter(rt.provider_mode)
    await run_with_runtime_proxy_retry(session, rt, lambda c: jupyter.ensure_directory(c, body.path))
    return {"status": "created", "path": body.path}


@router.post("/runtimes/{runtime_id}/files/upload")
async def upload_runtime_file(
    runtime_id: str,
    directory: str = Form(default="content"),
    file: UploadFile = File(...),
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    rt = _get_ready_runtime(session, runtime_id)
    jupyter = registry.get_jupyter(rt.provider_mode)
    filename = _sanitize_filename(file.filename, fallback="upload.bin")
    clean_dir = directory.strip().strip("/") or "content"
    if "\\" in clean_dir or any(seg == ".." for seg in clean_dir.split("/")):
        raise ColabAPIError("Invalid upload directory path.", status_code=400, reason="INVALID_PATH")
    target_path = f"{clean_dir}/{filename}"
    max_bytes = max(1, get_settings().max_upload_size_mb) * 1024 * 1024
    data = await _read_upload_bounded(file, max_bytes)
    await run_with_runtime_proxy_retry(session, rt, lambda c: jupyter.upload_file(c, target_path, data))
    return {"status": "uploaded", "path": target_path, "size": len(data)}


@router.delete("/runtimes/{runtime_id}/files")
async def delete_runtime_file(
    runtime_id: str,
    path: str = Query(...),
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    rt = _get_ready_runtime(session, runtime_id)
    jupyter = registry.get_jupyter(rt.provider_mode)
    await run_with_runtime_proxy_retry(session, rt, lambda c: jupyter.delete_file(c, path))
    return {"status": "deleted", "path": path}


@router.get("/runtimes/{runtime_id}/files/download")
async def download_runtime_file(
    runtime_id: str,
    path: str = Query(...),
    range_header: Optional[str] = Header(default=None, alias="Range"),
    _user: User = Depends(require_stream_viewer),
):
    with Session(get_engine()) as session:
        rt = _get_ready_runtime(session, runtime_id)
        jupyter = registry.get_jupyter(rt.provider_mode)
        status_code, headers, stream = await run_with_runtime_proxy_retry(
            session,
            rt,
            lambda c: jupyter.download_file_stream(c, path, range_header=range_header),
        )
    headers["Content-Disposition"] = build_content_disposition(path)
    return StreamingResponse(stream, status_code=status_code, headers=headers)


def _auth_ws_and_load_runtime(websocket: WebSocket, runtime_id: str) -> tuple[Optional[User], Optional[RuntimeRecord]]:
    with Session(get_engine()) as session:
        user = authenticate_websocket_user(websocket, session, min_role="operator")
        if not user:
            return None, None
        rt = session.get(RuntimeRecord, runtime_id)
        if rt is not None:
            session.expunge(rt)
        return user, rt


@router.websocket("/runtimes/{runtime_id}/terminal")
async def runtime_terminal_ws(websocket: WebSocket, runtime_id: str):
    if not is_allowed_websocket_origin(websocket):
        await websocket.close(code=4403, reason="Forbidden WebSocket origin")
        return
    user, rt = await asyncio.to_thread(_auth_ws_and_load_runtime, websocket, runtime_id)
    if not user:
        await websocket.close(code=4403, reason="Unauthorized or insufficient role (operator required)")
        return
    if not rt or rt.status != "READY":
        await websocket.close(code=4404, reason="Runtime not ready")
        return
    if rt.provider_mode == "mock" and not get_settings().allow_mock_local_exec:
        await websocket.close(
            code=4403,
            reason="Mock local terminal is disabled (ALLOW_MOCK_LOCAL_EXEC=false)",
        )
        return
    await bridge_terminal_websocket(websocket, rt)
