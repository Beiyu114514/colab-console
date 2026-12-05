import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import shutil
from typing import Any, Optional
import uuid

from app.core.config import get_settings
from app.providers.base import ColabAPIError, ColabControlProvider

_SAFE_RUNTIME_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$")


SPEC_CATALOG: list[dict[str, Any]] = [
    {
        "key": {"variant": "VARIANT_CPU", "accelerator": "", "shape": "SHAPE_STANDARD"},
        "eligible": True,
        "vram_gb": 0,
        "ram_gb": 13,
        "label": "CPU Standard (2 vCPU / 13GB RAM)",
    },
    {
        "key": {"variant": "VARIANT_CPU", "accelerator": "", "shape": "SHAPE_HIGHMEM"},
        "eligible": True,
        "vram_gb": 0,
        "ram_gb": 51,
        "label": "CPU High-RAM (8 vCPU / 51GB RAM)",
    },
    {
        "key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"},
        "eligible": True,
        "vram_gb": 16,
        "ram_gb": 13,
        "label": "NVIDIA T4 GPU (16GB VRAM / Standard)",
    },
    {
        "key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_HIGHMEM"},
        "eligible": True,
        "vram_gb": 16,
        "ram_gb": 51,
        "label": "NVIDIA T4 GPU (16GB VRAM / High-RAM)",
    },
    {
        "key": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"},
        "eligible": True,
        "vram_gb": 24,
        "ram_gb": 53,
        "label": "NVIDIA L4 GPU (24GB VRAM / Pro)",
    },
    {
        "key": {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_HIGHMEM"},
        "eligible": True,
        "vram_gb": 40,
        "ram_gb": 83,
        "label": "NVIDIA A100 GPU (40GB VRAM / Pro+)",
    },
    {
        "key": {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_HIGHMEM"},
        "eligible": True,
        "vram_gb": 80,
        "ram_gb": 167,
        "label": "NVIDIA H100 GPU (80GB VRAM / Pro+)",
    },
    {
        "key": {"variant": "VARIANT_TPU", "accelerator": "V2_8", "shape": "SHAPE_STANDARD"},
        "eligible": True,
        "vram_gb": 64,
        "ram_gb": 334,
        "label": "TPU v2-8 (64GB HBM)",
    },
    {
        "key": {"variant": "VARIANT_TPU", "accelerator": "V6E_1", "shape": "SHAPE_HIGHMEM"},
        "eligible": True,
        "vram_gb": 32,
        "ram_gb": 170,
        "label": "TPU v6e-1 (32GB HBM / Pro+)",
    },
]


def lookup_spec_meta(variant: str, accelerator: str, shape: str) -> dict[str, Any]:
    for item in SPEC_CATALOG:
        k = item["key"]
        if k["variant"] == variant and k["accelerator"] == (accelerator or "") and k["shape"] == shape:
            return item
    return {
        "vram_gb": 16 if variant == "VARIANT_GPU" else 0,
        "ram_gb": 51 if shape == "SHAPE_HIGHMEM" else 13,
        "label": f"{variant.replace('VARIANT_', '')} {accelerator} ({shape.replace('SHAPE_', '')})".strip(),
    }


class MockColabControlProvider(ColabControlProvider):
    """
    In-memory + local sandbox simulation of Google Colab API (colaboratory.googleapis.com).
    Enables full end-to-end UX, deployment, file sync, metrics, and terminal debugging without GCP credentials.
    """

    def __init__(self) -> None:
        self._runtimes: dict[str, dict[str, Any]] = {}
        self._operations: dict[str, dict[str, Any]] = {}
        self._subscription_tier = "SUBSCRIPTION_TIER_PRO_PLUS"

    @property
    def root_dir(self) -> Path:
        root = Path(get_settings().mock_root_dir)
        root.mkdir(parents=True, exist_ok=True)
        return root

    def runtime_fs_root(self, resource_name: str) -> Path:
        rid = resource_name.split("/")[-1]
        if not rid or ".." in rid or not _SAFE_RUNTIME_ID_RE.match(rid):
            raise ColabAPIError("Invalid mock runtime identifier.", status_code=400, reason="INVALID_RUNTIME_ID")
        base = self.root_dir.resolve()
        p = (base / rid).resolve()
        if base not in p.parents:
            raise ColabAPIError("Mock runtime path escapes root.", status_code=400, reason="INVALID_RUNTIME_ID")
        (p / "content").mkdir(parents=True, exist_ok=True)
        (p / "tmp" / "colab_console").mkdir(parents=True, exist_ok=True)
        return p

    def _issue_connection_info(self, rid: str) -> dict[str, Any]:
        expire_at = datetime.now(timezone.utc) + timedelta(hours=1)
        return {
            "url": f"mock://colab-runtime/{rid}",
            "token": f"mock-proxy-token-{uuid.uuid4().hex}",
            "expireTime": expire_at.isoformat(),
        }

    def register_existing_runtime(
        self,
        resource_name: str,
        variant: str,
        accelerator: str,
        shape: str,
    ) -> dict[str, Any]:
        """Re-hydrate in-memory mock state from DB on backend restart."""
        if resource_name not in self._runtimes:
            rid = resource_name.split("/")[-1]
            self.runtime_fs_root(resource_name)
            self._runtimes[resource_name] = {
                "name": resource_name,
                "runtimeSpec": {
                    "variant": variant,
                    "accelerator": accelerator,
                    "shape": shape,
                },
                "version": "colab-2026.12-py312",
                "connectionInfo": self._issue_connection_info(rid),
            }
        return self._runtimes[resource_name]

    async def get_subscription(self, access_token: str) -> dict[str, Any]:
        return {
            "name": "subscription",
            "tier": self._subscription_tier,
        }

    async def list_runtime_specs(self, access_token: str) -> list[dict[str, Any]]:
        return [
            {"key": dict(item["key"]), "eligible": item["eligible"]}
            for item in SPEC_CATALOG
        ]

    async def list_runtimes(self, access_token: str) -> list[dict[str, Any]]:
        return list(self._runtimes.values())

    async def get_runtime(self, access_token: str, resource_name: str) -> dict[str, Any]:
        name = resource_name if resource_name.startswith("runtimes/") else f"runtimes/{resource_name}"
        rt = self._runtimes.get(name)
        if not rt:
            raise ColabAPIError(f"Runtime {name} not found", status_code=404, reason="NOT_FOUND")
        rid = name.split("/")[-1]
        rt["connectionInfo"] = self._issue_connection_info(rid)
        return dict(rt)

    async def create_runtime(
        self,
        access_token: str,
        variant: str,
        accelerator: str,
        shape: str,
        runtime_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if runtime_id is not None:
            clean_rid = runtime_id.strip()
            if not clean_rid or ".." in clean_rid or not _SAFE_RUNTIME_ID_RE.match(clean_rid):
                raise ColabAPIError(
                    "Invalid runtime_id.",
                    status_code=400,
                    reason="INVALID_RUNTIME_ID",
                )
            rid = clean_rid
        else:
            rid = f"m-{uuid.uuid4().hex[:10]}"
        resource_name = f"runtimes/{rid}"
        if resource_name in self._runtimes:
            raise ColabAPIError(
                f"Runtime {resource_name} already exists.",
                status_code=409,
                reason="ALREADY_EXISTS",
            )
        op_name = f"operations/op-{uuid.uuid4().hex[:12]}"

        self.runtime_fs_root(resource_name)
        readme = self.runtime_fs_root(resource_name) / "content" / "README_COLAB.txt"
        if not readme.exists():
            readme.write_text(
                f"Colab Console Sandbox Runtime ({resource_name})\n"
                f"Spec: {variant} / {accelerator or 'CPU'} / {shape}\n",
                encoding="utf-8",
            )

        runtime_obj = {
            "name": resource_name,
            "runtimeSpec": {
                "variant": variant,
                "accelerator": accelerator if variant != "VARIANT_CPU" else "",
                "shape": shape,
            },
            "version": "colab-2026.12-py312",
            "connectionInfo": self._issue_connection_info(rid),
        }
        self._runtimes[resource_name] = runtime_obj

        op_obj = {
            "name": op_name,
            "done": False,
            "metadata": {"runtime": resource_name, "requestId": request_id or ""},
            "response": runtime_obj,
        }
        self._operations[op_name] = op_obj
        return dict(op_obj)

    async def delete_runtime(
        self,
        access_token: str,
        resource_name: str,
        allow_missing: bool = True,
    ) -> None:
        name = resource_name if resource_name.startswith("runtimes/") else f"runtimes/{resource_name}"
        if name not in self._runtimes:
            if allow_missing:
                return
            raise ColabAPIError(f"Runtime {name} not found", status_code=404, reason="NOT_FOUND")
        self._runtimes.pop(name, None)
        fs_dir = self.root_dir / name.split("/")[-1]
        if fs_dir.exists():
            shutil.rmtree(fs_dir, ignore_errors=True)

    async def get_operation(self, access_token: str, operation_name: str) -> dict[str, Any]:
        op = self._operations.get(operation_name)
        if not op:
            raise ColabAPIError(f"Operation {operation_name} not found", status_code=404, reason="NOT_FOUND")
        op["done"] = True
        return dict(op)

    async def wait_operation(
        self,
        access_token: str,
        operation_name: str,
        timeout: str = "60s",
    ) -> dict[str, Any]:
        op = self._operations.get(operation_name)
        if not op:
            raise ColabAPIError(f"Operation {operation_name} not found", status_code=404, reason="NOT_FOUND")
        await asyncio.sleep(0.15)
        op["done"] = True
        return dict(op)
