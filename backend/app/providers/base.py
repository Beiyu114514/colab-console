from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Optional


class ColabAPIError(Exception):
    def __init__(
        self,
        message: str,
        status_code: int = 500,
        reason: str = "",
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.reason = reason
        self.details = details


@dataclass
class RuntimeConnection:
    runtime_id: str
    resource_name: str
    proxy_url: str
    proxy_token: str
    variant: str = "VARIANT_GPU"
    accelerator: str = "T4"
    shape: str = "SHAPE_STANDARD"


@dataclass
class ExecResult:
    stdout: str = ""
    stderr: str = ""
    result: str = ""
    error_name: str = ""
    error_value: str = ""
    exit_code: int = 0


class ColabControlProvider(ABC):
    """Interface matching Google Colab API (colaboratory.googleapis.com v1beta + v1)."""

    @abstractmethod
    async def get_subscription(self, access_token: str) -> dict[str, Any]:
        ...

    async def get_ccu_info(self, access_token: str) -> dict[str, Any]:
        """Optional Colab Compute Units (CCU) balance and burn-rate query."""
        raise ColabAPIError(
            "Compute units endpoint is not supported by this provider.",
            status_code=501,
            reason="CCU_INFO_UNSUPPORTED",
        )

    @abstractmethod
    async def list_runtime_specs(self, access_token: str) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def list_runtimes(self, access_token: str) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def get_runtime(self, access_token: str, resource_name: str) -> dict[str, Any]:
        ...

    @abstractmethod
    async def create_runtime(
        self,
        access_token: str,
        variant: str,
        accelerator: str,
        shape: str,
        runtime_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    async def delete_runtime(
        self,
        access_token: str,
        resource_name: str,
        allow_missing: bool = True,
    ) -> None:
        ...

    @abstractmethod
    async def get_operation(self, access_token: str, operation_name: str) -> dict[str, Any]:
        ...

    @abstractmethod
    async def wait_operation(
        self,
        access_token: str,
        operation_name: str,
        timeout: str = "60s",
    ) -> dict[str, Any]:
        ...


class JupyterProxyProvider(ABC):
    """Data-plane interface speaking Jupyter Server REST/WS API over Colab runtime proxy."""

    @abstractmethod
    async def list_kernels(self, conn: RuntimeConnection) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def create_kernel(self, conn: RuntimeConnection, name: str = "python3") -> dict[str, Any]:
        ...

    @abstractmethod
    async def delete_kernel(self, conn: RuntimeConnection, kernel_id: str) -> None:
        ...

    @abstractmethod
    async def list_sessions(self, conn: RuntimeConnection) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def create_session(
        self,
        conn: RuntimeConnection,
        path: str,
        name: str,
        kernel_name: str = "python3",
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    async def delete_session(self, conn: RuntimeConnection, session_id: str) -> None:
        ...

    @abstractmethod
    async def execute_python(
        self,
        conn: RuntimeConnection,
        code: str,
        kernel_id: Optional[str] = None,
        timeout_seconds: float = 60.0,
    ) -> ExecResult:
        ...

    @abstractmethod
    async def list_files(self, conn: RuntimeConnection, path: str = "content") -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def ensure_directory(self, conn: RuntimeConnection, path: str) -> None:
        ...

    @abstractmethod
    async def upload_file(
        self,
        conn: RuntimeConnection,
        path: str,
        data: bytes,
        chunk_size: int = 32 * 1024 * 1024,
    ) -> None:
        ...

    @abstractmethod
    async def delete_file(self, conn: RuntimeConnection, path: str) -> None:
        ...

    @abstractmethod
    async def download_file_stream(
        self,
        conn: RuntimeConnection,
        path: str,
        range_header: Optional[str] = None,
    ) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
        ...
