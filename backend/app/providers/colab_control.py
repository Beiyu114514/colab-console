import asyncio
import json
from typing import Any, Optional
from urllib.parse import urlencode
import uuid

import httpx

from app.core.config import get_settings
from app.providers.base import ColabAPIError, ColabControlProvider


def build_google_authorize_url(state: str) -> str:
    settings = get_settings()
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": settings.colab_oauth_scopes,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{settings.google_oauth_authorize_url}?{urlencode(params)}"


async def exchange_code_for_tokens(code: str) -> dict[str, Any]:
    settings = get_settings()
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            settings.google_oauth_token_url,
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": settings.google_redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    if resp.status_code >= 400:
        raise ColabAPIError(
            f"OAuth code exchange failed: {resp.text}",
            status_code=resp.status_code,
            reason="OAUTH_EXCHANGE_FAILED",
        )
    return resp.json()


async def refresh_oauth_access_token(refresh_token: str) -> dict[str, Any]:
    settings = get_settings()
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            settings.google_oauth_token_url,
            data={
                "refresh_token": refresh_token,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "grant_type": "refresh_token",
            },
        )
    if resp.status_code >= 400:
        raise ColabAPIError(
            f"OAuth token refresh failed: {resp.text}",
            status_code=resp.status_code,
            reason="OAUTH_REFRESH_FAILED",
        )
    return resp.json()


async def fetch_google_userinfo(access_token: str) -> dict[str, Any]:
    settings = get_settings()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            settings.google_oauth_userinfo_url,
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if resp.status_code >= 400:
        raise ColabAPIError(
            f"Failed to fetch Google userinfo: {resp.text}",
            status_code=resp.status_code,
        )
    return resp.json()


class LiveColabControlProvider(ColabControlProvider):
    """Official Google Colab API client (https://colaboratory.googleapis.com)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        ccu_info_url: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.colab_api_base_url).rstrip("/")
        self._ccu_info_url = ccu_info_url
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                limits=httpx.Limits(max_connections=40, max_keepalive_connections=15),
            )
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None
        self._client_loop = None

    async def _request(
        self,
        method: str,
        path: str,
        access_token: str,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        timeout: float = 45.0,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        last_exc: Optional[Exception] = None
        client = self._get_client()
        for attempt in range(max_retries):
            try:
                resp = await client.request(
                    method=method,
                    url=url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=timeout,
                )
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < max_retries - 1:
                    await asyncio.sleep(0.6 * (2**attempt))
                    continue
                raise ColabAPIError(f"Network error calling Colab API: {exc}", status_code=502) from exc

            if resp.status_code in (429, 503) and attempt < max_retries - 1:
                await asyncio.sleep(1.0 * (2**attempt))
                continue

            if resp.status_code >= 400:
                reason = ""
                msg = resp.text
                details = None
                try:
                    err_obj = resp.json().get("error", {})
                    msg = err_obj.get("message", msg)
                    reason = err_obj.get("status", "")
                    details = err_obj.get("details")
                    if isinstance(details, list):
                        for d in details:
                            if isinstance(d, dict) and d.get("reason"):
                                reason = d["reason"]
                                break
                except Exception:
                    pass
                raise ColabAPIError(msg, status_code=resp.status_code, reason=reason, details=details)

            if not resp.content:
                return {}
            return resp.json()

        raise ColabAPIError(f"Colab API request failed after retries: {last_exc}", status_code=503)

    async def get_subscription(self, access_token: str) -> dict[str, Any]:
        return await self._request("GET", "/v1beta/subscription", access_token)

    async def get_ccu_info(self, access_token: str) -> dict[str, Any]:
        """Queries Colab's CCU endpoint (default https://colab.research.google.com/tun/m/ccu-info)."""
        url = (
            self._ccu_info_url
            if self._ccu_info_url is not None
            else get_settings().colab_ccu_info_url
        ).strip()
        if not url:
            raise ColabAPIError(
                "Colab CCU info endpoint is disabled (COLAB_CCU_INFO_URL is empty).",
                status_code=501,
                reason="CCU_INFO_DISABLED",
            )

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        client = self._get_client()
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                resp = await client.get(
                    url,
                    headers=headers,
                    timeout=15.0,
                    follow_redirects=False,
                )
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                raise ColabAPIError(
                    f"Network error calling Colab CCU endpoint: {exc}",
                    status_code=502,
                    reason="CCU_NETWORK_ERROR",
                ) from exc

            if resp.status_code in (429, 503) and attempt == 0:
                await asyncio.sleep(0.8)
                continue

            if resp.status_code >= 300:
                snippet = (resp.text or "").strip().replace("\n", " ")[:200]
                raise ColabAPIError(
                    f"Colab CCU endpoint returned HTTP {resp.status_code}: {snippet or resp.reason_phrase}",
                    status_code=resp.status_code,
                    reason="CCU_INFO_UNAVAILABLE",
                )

            raw = (resp.text or "").lstrip()
            if raw.startswith(")]}'"):
                nl = raw.find("\n")
                raw = raw[nl + 1 :] if nl != -1 else raw[4:]
                raw = raw.lstrip()
            if not raw:
                return {}
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise ColabAPIError(
                    "Colab CCU endpoint returned non-JSON response.",
                    status_code=502,
                    reason="CCU_INVALID_RESPONSE",
                ) from exc
            if not isinstance(parsed, dict):
                raise ColabAPIError(
                    "Colab CCU endpoint returned unexpected payload type.",
                    status_code=502,
                    reason="CCU_INVALID_RESPONSE",
                )
            return parsed

        raise ColabAPIError(
            f"Colab CCU endpoint failed: {last_exc}",
            status_code=503,
            reason="CCU_INFO_UNAVAILABLE",
        )

    async def list_runtime_specs(self, access_token: str) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1beta/runtimespecs", access_token)
        return data.get("runtimeSpecs", [])

    async def list_runtimes(self, access_token: str) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1beta/runtimes", access_token)
        return data.get("runtimes", [])

    async def get_runtime(self, access_token: str, resource_name: str) -> dict[str, Any]:
        name = resource_name.lstrip("/")
        if not name.startswith("runtimes/"):
            name = f"runtimes/{name}"
        return await self._request("GET", f"/v1beta/{name}", access_token)

    async def create_runtime(
        self,
        access_token: str,
        variant: str,
        accelerator: str,
        shape: str,
        runtime_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"requestId": request_id or str(uuid.uuid4())}
        if runtime_id:
            params["runtimeId"] = runtime_id
        runtime_spec: dict[str, Any] = {
            "variant": variant,
            "shape": shape,
        }
        if accelerator and variant != "VARIANT_CPU":
            runtime_spec["accelerator"] = accelerator
        body = {"runtimeSpec": runtime_spec}
        return await self._request("POST", "/v1beta/runtimes", access_token, params=params, json_body=body)

    async def delete_runtime(
        self,
        access_token: str,
        resource_name: str,
        allow_missing: bool = True,
    ) -> None:
        name = resource_name.lstrip("/")
        if not name.startswith("runtimes/"):
            name = f"runtimes/{name}"
        await self._request(
            "DELETE",
            f"/v1beta/{name}",
            access_token,
            params={"allowMissing": str(allow_missing).lower()},
        )

    async def get_operation(self, access_token: str, operation_name: str) -> dict[str, Any]:
        name = operation_name.lstrip("/")
        return await self._request("GET", f"/v1/{name}", access_token)

    async def wait_operation(
        self,
        access_token: str,
        operation_name: str,
        timeout: str = "60s",
    ) -> dict[str, Any]:
        name = operation_name.lstrip("/")
        return await self._request(
            "GET",
            f"/v1/{name}:wait",
            access_token,
            params={"timeout": timeout},
            timeout=75.0,
        )
