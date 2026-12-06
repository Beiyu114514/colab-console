import asyncio
import html
import json
import re
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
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


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_MARKER_RE = re.compile(
    r"<!doctype\s+html|<html\b|<head\b|<body\b|<style\b|<meta\b", re.IGNORECASE
)
_WHITESPACE_RE = re.compile(r"\s+")


def _endpoint_label(url: str) -> str:
    parsed = urlsplit(url)
    return parsed.path or url


def _prepare_ccu_request_url(url: str) -> str:
    """Normalizes required query parameters for Colab CCU / user-info endpoints."""
    parsed = urlsplit(url)
    path = parsed.path or ""
    host = (parsed.hostname or "").lower()
    query_items = parse_qsl(parsed.query, keep_blank_values=True)
    existing_keys = {k.lower() for k, _ in query_items}
    changed = False

    # Colab's /tun/* session backend requires authuser=0; omitting it yields HTTP 400.
    if "/tun/" in path or host == "colab.research.google.com":
        if "authuser" not in existing_keys:
            query_items.append(("authuser", "0"))
            changed = True

    # Colab's v1/user-info endpoint requires get_ccu_consumption_info=true for rate/quota fields.
    if path.rstrip("/").endswith("/v1/user-info"):
        if "get_ccu_consumption_info" not in existing_keys:
            query_items.append(("get_ccu_consumption_info", "true"))
            changed = True

    if not changed:
        return url
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query_items), parsed.fragment)
    )


def _extract_google_error_meta(raw_text: str) -> tuple[str, str, str]:
    """Returns (reason_or_status, message, service_name) from a Google API JSON error body."""
    text = (raw_text or "").strip()
    if not (text.startswith("{") or text.startswith(")]}'")):
        return "", "", ""
    cleaned_json = text
    if cleaned_json.startswith(")]}'"):
        nl = cleaned_json.find("\n")
        cleaned_json = (cleaned_json[nl + 1 :] if nl != -1 else cleaned_json[4:]).lstrip()
    try:
        parsed = json.loads(cleaned_json)
    except Exception:
        return "", "", ""
    if not isinstance(parsed, dict):
        return "", "", ""
    err = parsed.get("error")
    if not isinstance(err, dict):
        return "", "", ""

    reason = ""
    service = ""
    details = err.get("details")
    if isinstance(details, list):
        for d in details:
            if not isinstance(d, dict):
                continue
            if not reason and d.get("reason"):
                reason = str(d["reason"]).strip()
            meta = d.get("metadata")
            if not service and isinstance(meta, dict) and meta.get("service"):
                service = str(meta["service"]).strip().lower()
    status_str = str(err.get("status") or "").strip()
    msg = _WHITESPACE_RE.sub(" ", str(err.get("message") or "")).strip()
    return (reason or status_str), msg, service


def _is_private_api_disabled(url: str, status_code: int, raw_text: str) -> bool:
    if status_code != 403:
        return False
    tag, msg, service = _extract_google_error_meta(raw_text)
    if tag.upper() not in ("SERVICE_DISABLED", "API_DISABLED", "USER_PROJECT_DENIED"):
        return False
    host = (urlsplit(url).hostname or "").lower()
    return (
        host == "colab.pa.googleapis.com"
        or service == "colab.pa.googleapis.com"
        or "colab private api" in msg.lower()
    )


def sanitize_upstream_error_text(
    raw_text: str,
    status_code: Optional[int] = None,
    reason_phrase: str = "",
    content_type: str = "",
) -> str:
    """Extracts a concise, plain-text summary from Google JSON/HTML/text error bodies."""
    text = (raw_text or "").strip()
    fallback = reason_phrase.strip() or (f"HTTP {status_code}" if status_code else "")

    if not text:
        return fallback

    # 1) Google API JSON error payload (e.g. colab.pa.googleapis.com / colaboratory.googleapis.com)
    tag, msg, service = _extract_google_error_meta(text)
    if tag or msg:
        if tag.upper() in ("SERVICE_DISABLED", "API_DISABLED", "USER_PROJECT_DENIED") and (
            service == "colab.pa.googleapis.com" or "colab private api" in msg.lower()
        ):
            return f"{tag}: Colab Private API 仅限 Google 官方客户端使用，自建 GCP 项目不可启用"
        # Trim verbose Google console activation boilerplate so URLs are never sliced mid-domain.
        msg = re.sub(r"\s*Enable it by visiting\s+https?://.*$", "", msg, flags=re.IGNORECASE).strip()
        if tag and msg and tag.lower() not in msg.lower():
            combined = f"{tag}: {msg}"
        else:
            combined = tag or msg
        return (combined[:159] + "…") if len(combined) > 160 else combined

    # 2) Google HTML error page (e.g. <!DOCTYPE html>...<title>Error 400 (Bad Request)!!1</title>...)
    is_html = "text/html" in (content_type or "").lower() or bool(_HTML_MARKER_RE.search(text))
    if is_html:
        title_match = _HTML_TITLE_RE.search(text)
        if title_match:
            title = html.unescape(_HTML_TAG_RE.sub(" ", title_match.group(1)))
            title = _WHITESPACE_RE.sub(" ", title).strip()
            # Strip Google's classic "!!1" suffix on error page titles
            title = re.sub(r"!+1?$", "", title).strip()
            # Avoid redundant "Error 400 (Bad Request)" when caller already prints HTTP 400
            if status_code is not None:
                m = re.match(
                    rf"^Error\s+{status_code}\s*\(([^)]+)\)$",
                    title,
                    re.IGNORECASE,
                )
                if m:
                    return m.group(1).strip()
                if title.lower() == f"error {status_code}":
                    return fallback or "HTML 错误页"
            if title:
                return title[:120]
        return fallback or "HTML 错误页"

    # 3) Plain text fallback (strip any stray tags & collapse whitespace)
    plain = html.unescape(_HTML_TAG_RE.sub(" ", text))
    plain = _WHITESPACE_RE.sub(" ", plain).strip()
    return (plain[:140] + "…") if len(plain) > 140 else (plain or fallback)


class LiveColabControlProvider(ColabControlProvider):
    """Official Google Colab API client (https://colaboratory.googleapis.com)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        ccu_info_url: Optional[str] = None,
        user_info_url: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.colab_api_base_url).rstrip("/")
        self._ccu_info_url = ccu_info_url
        self._user_info_url = user_info_url
        self._preferred_ccu_url: Optional[str] = None
        self._disabled_fallback_urls: set[str] = set()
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

    def _resolve_ccu_candidates(self) -> list[str]:
        settings = get_settings()
        primary_url = (
            self._ccu_info_url
            if self._ccu_info_url is not None
            else settings.colab_ccu_info_url
        ).strip()

        if self._user_info_url is not None:
            fallback_url = self._user_info_url.strip()
        elif self._ccu_info_url is not None:
            # Explicit single-URL override on the provider instance: do not implicitly hit external fallback.
            fallback_url = ""
        elif primary_url:
            fallback_url = settings.colab_user_info_url.strip()
        else:
            # COLAB_CCU_INFO_URL explicitly cleared in settings -> keep CCU probing disabled.
            fallback_url = ""

        candidates: list[str] = []
        for url in (primary_url, fallback_url):
            if url and url not in candidates:
                candidates.append(url)

        active = [u for u in candidates if u not in self._disabled_fallback_urls]
        if active:
            candidates = active

        if self._preferred_ccu_url and self._preferred_ccu_url in candidates:
            candidates.remove(self._preferred_ccu_url)
            candidates.insert(0, self._preferred_ccu_url)
        return candidates

    async def _fetch_ccu_endpoint(self, url: str, access_token: str) -> dict[str, Any]:
        label = _endpoint_label(url)
        request_url = _prepare_ccu_request_url(url)
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }

        client = self._get_client()
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                resp = await client.get(
                    request_url,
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
                    f"{label}: 网络异常 ({exc})",
                    status_code=502,
                    reason="CCU_NETWORK_ERROR",
                ) from exc

            if resp.status_code in (429, 503) and attempt == 0:
                await asyncio.sleep(0.8)
                continue

            if resp.status_code >= 300:
                detail = sanitize_upstream_error_text(
                    resp.text or "",
                    status_code=resp.status_code,
                    reason_phrase=resp.reason_phrase or "",
                    content_type=resp.headers.get("content-type", ""),
                )
                msg = (
                    f"{label}: HTTP {resp.status_code} ({detail})"
                    if detail and detail != f"HTTP {resp.status_code}"
                    else f"{label}: HTTP {resp.status_code}"
                )
                reason = (
                    "CCU_PRIVATE_API_DISABLED"
                    if _is_private_api_disabled(url, resp.status_code, resp.text or "")
                    else "CCU_INFO_UNAVAILABLE"
                )
                raise ColabAPIError(
                    msg,
                    status_code=resp.status_code,
                    reason=reason,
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
                    f"{label}: 返回非 JSON 响应（可能需网页登录态）",
                    status_code=502,
                    reason="CCU_INVALID_RESPONSE",
                ) from exc
            if not isinstance(parsed, dict):
                raise ColabAPIError(
                    f"{label}: 返回非对象 JSON 负载",
                    status_code=502,
                    reason="CCU_INVALID_RESPONSE",
                )
            return parsed

        raise ColabAPIError(
            f"{label}: 请求失败 ({last_exc})",
            status_code=503,
            reason="CCU_INFO_UNAVAILABLE",
        )

    async def get_ccu_info(self, access_token: str) -> dict[str, Any]:
        """Queries Colab CCU endpoint (/tun/m/ccu-info?authuser=0) and optional v1/user-info fallback."""
        candidates = self._resolve_ccu_candidates()
        if not candidates:
            raise ColabAPIError(
                "Colab CCU 端点已禁用（COLAB_CCU_INFO_URL 为空）",
                status_code=501,
                reason="CCU_INFO_DISABLED",
            )

        errors: list[ColabAPIError] = []
        empty_seen = False
        for idx, url in enumerate(candidates):
            try:
                payload = await self._fetch_ccu_endpoint(url, access_token)
                if payload:
                    self._preferred_ccu_url = url
                    return payload
                empty_seen = True
                # If empty payload returned and another fallback candidate exists, keep probing
                if idx < len(candidates) - 1:
                    continue
                return {}
            except ColabAPIError as exc:
                errors.append(exc)
                if self._preferred_ccu_url == url:
                    self._preferred_ccu_url = None
                if exc.reason == "CCU_PRIVATE_API_DISABLED" and len(candidates) > 1:
                    self._disabled_fallback_urls.add(url)

        if empty_seen:
            return {}

        if len(errors) == 1:
            raise errors[0]

        summary = "；".join(e.message for e in errors)
        last_err = errors[-1]
        raise ColabAPIError(
            f"Colab CCU 端点不可用（{summary}）",
            status_code=last_err.status_code,
            reason=last_err.reason or "CCU_INFO_UNAVAILABLE",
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
