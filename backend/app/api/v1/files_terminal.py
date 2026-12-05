from pathlib import PurePosixPath
from typing import Optional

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
    require_viewer,
)
from app.models.entities import RuntimeRecord, User
from app.models.schemas import FileEntryOut
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.monitor import build_runtime_connection
from app.services.terminal_bridge import bridge_terminal_websocket

router = APIRouter(prefix="/api/v1", tags=["files-terminal"])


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
    conn = build_runtime_connection(rt)
    items = await jupyter.list_files(conn, path=path)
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
    conn = build_runtime_connection(rt)
    await jupyter.ensure_directory(conn, body.path)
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
    conn = build_runtime_connection(rt)
    filename = PurePosixPath(file.filename or "upload.bin").name
    clean_dir = directory.strip().strip("/") or "content"
    target_path = f"{clean_dir}/{filename}"
    data = await file.read()
    await jupyter.upload_file(conn, target_path, data)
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
    conn = build_runtime_connection(rt)
    await jupyter.delete_file(conn, path)
    return {"status": "deleted", "path": path}


@router.get("/runtimes/{runtime_id}/files/download")
async def download_runtime_file(
    runtime_id: str,
    path: str = Query(...),
    range_header: Optional[str] = Header(default=None, alias="Range"),
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
):
    rt = _get_ready_runtime(session, runtime_id)
    jupyter = registry.get_jupyter(rt.provider_mode)
    conn = build_runtime_connection(rt)
    status_code, headers, stream = await jupyter.download_file_stream(conn, path, range_header=range_header)
    filename = PurePosixPath(path).name
    headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return StreamingResponse(stream, status_code=status_code, headers=headers)


@router.websocket("/runtimes/{runtime_id}/terminal")
async def runtime_terminal_ws(websocket: WebSocket, runtime_id: str):
    if not is_allowed_websocket_origin(websocket):
        await websocket.close(code=4403, reason="Forbidden WebSocket origin")
        return
    with Session(get_engine()) as session:
        user = authenticate_websocket_user(websocket, session, min_role="operator")
        if not user:
            await websocket.close(code=4403, reason="Unauthorized or insufficient role (operator required)")
            return
        rt = session.get(RuntimeRecord, runtime_id)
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
