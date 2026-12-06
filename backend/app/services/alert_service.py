import asyncio
from datetime import datetime, timedelta
import ipaddress
import logging
import socket
from typing import Optional, Sequence
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import not_
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.events import event_bus
from app.models.entities import AlertEvent, AlertRule, utcnow
from app.providers.base import ColabAPIError

logger = logging.getLogger(__name__)

_SANDBOX_TITLE_PREFIX = "[Sandbox] "
_MOCK_RULE_LAST_TRIGGERED: dict[str, datetime] = {}

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain")
_BLOCKED_HOSTNAMES = {"localhost", "metadata.google.internal", "metadata"}


def _is_public_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return False
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _is_obfuscated_numeric_host(hostname: str) -> bool:
    """Rejects integer/hex/octal IPv4 encodings like 2130706433, 0x7f000001, 0177.0.0.1."""
    host = hostname.strip().rstrip(".")
    if not host:
        return True
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    labels = host.split(".")
    if all(
        lbl and (lbl.isdigit() or lbl.lower().startswith("0x"))
        for lbl in labels
    ):
        return True
    return False


def validate_webhook_url(webhook_url: Optional[str]) -> str:
    clean = (webhook_url or "").strip()
    if not clean:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in clean):
        raise ColabAPIError(
            "Invalid webhook URL: must not contain whitespace or control characters.",
            status_code=400,
            reason="INVALID_WEBHOOK_URL",
        )
    parsed = urlsplit(clean)
    if parsed.scheme.lower() not in ("https", "http"):
        raise ColabAPIError(
            "Invalid webhook URL: only https:// and http:// schemes are allowed.",
            status_code=400,
            reason="INVALID_WEBHOOK_URL",
        )
    if parsed.username is not None or parsed.password is not None:
        raise ColabAPIError(
            "Invalid webhook URL: embedded credentials are not allowed.",
            status_code=400,
            reason="INVALID_WEBHOOK_URL",
        )
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ColabAPIError(
            "Invalid webhook URL: missing hostname.",
            status_code=400,
            reason="INVALID_WEBHOOK_URL",
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ColabAPIError(
            f"Invalid webhook URL port: {exc}",
            status_code=400,
            reason="INVALID_WEBHOOK_URL",
        ) from exc
    if port is not None and not (1 <= port <= 65535):
        raise ColabAPIError(
            "Invalid webhook URL port: must be between 1 and 65535.",
            status_code=400,
            reason="INVALID_WEBHOOK_URL",
        )

    if get_settings().allow_private_webhooks:
        return clean

    if _is_obfuscated_numeric_host(hostname):
        raise ColabAPIError(
            "Invalid webhook URL: obfuscated numeric IP hostnames are not allowed.",
            status_code=400,
            reason="INVALID_WEBHOOK_URL",
        )
    if hostname in _BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        raise ColabAPIError(
            "Webhook URL targets a forbidden local or internal hostname.",
            status_code=400,
            reason="WEBHOOK_SSRF_BLOCKED",
        )
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not _is_public_ip(hostname):
            raise ColabAPIError(
                "Webhook URL targets a private, loopback, or reserved IP address.",
                status_code=400,
                reason="WEBHOOK_SSRF_BLOCKED",
            )
    return clean


def _resolve_webhook_ips(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        if ip_str not in ips:
            ips.append(ip_str)
    return ips


async def trigger_alert(
    session: Session,
    rule_type: str,
    title: str,
    detail: str,
    severity: str = "warn",
    runtime_id: Optional[str] = None,
    deployment_id: Optional[str] = None,
    cooldown_seconds: int = 120,
    matched_rules: Optional[Sequence[AlertRule]] = None,
    deliver_webhook: bool = True,
    cooldown_scope: Optional[str] = None,
) -> Optional[AlertEvent]:
    if matched_rules is not None:
        rules = [r for r in matched_rules if r.enabled]
    else:
        rules = list(
            session.exec(
                select(AlertRule).where(AlertRule.rule_type == rule_type, AlertRule.enabled == True)  # noqa: E712
            ).all()
        )
    if not rules:
        return None

    now = utcnow()
    cutoff = now - timedelta(seconds=cooldown_seconds)

    # Check cooldown per matched rule so a lower-threshold rule firing does not suppress
    # a higher-threshold rule breaching within the same cooldown window.
    recent_stmt = select(AlertEvent).where(
        AlertEvent.rule_type == rule_type,
        AlertEvent.runtime_id == runtime_id,
        AlertEvent.deployment_id == deployment_id,
        AlertEvent.created_at >= cutoff,
    )
    if cooldown_scope == "mock":
        recent_stmt = recent_stmt.where(AlertEvent.title.startswith(_SANDBOX_TITLE_PREFIX))  # type: ignore[attr-defined]
    elif cooldown_scope == "live":
        recent_stmt = recent_stmt.where(not_(AlertEvent.title.startswith(_SANDBOX_TITLE_PREFIX)))  # type: ignore[attr-defined]
    recent_events = session.exec(recent_stmt).all()
    recent_rule_ids = {ev.rule_id for ev in recent_events if ev.rule_id}
    has_recent_for_target = bool(recent_events)

    eligible_rules: list[AlertRule] = []
    for r in rules:
        if r.id in recent_rule_ids:
            continue
        if cooldown_scope == "mock":
            mock_last = _MOCK_RULE_LAST_TRIGGERED.get(r.id)
            if has_recent_for_target and mock_last is not None and mock_last >= cutoff:
                continue
        else:
            if has_recent_for_target and r.last_triggered_at is not None and r.last_triggered_at >= cutoff:
                continue
        eligible_rules.append(r)

    if not eligible_rules:
        return None

    matching_rule = eligible_rules[0]
    delivered = False
    for r in eligible_rules:
        if deliver_webhook and r.webhook_url:
            ok = await _deliver_webhook(r.webhook_url, severity, rule_type, title, detail)
            if ok:
                delivered = True
        if cooldown_scope == "mock":
            _MOCK_RULE_LAST_TRIGGERED[r.id] = now
        else:
            r.last_triggered_at = now
            session.add(r)

    ev = AlertEvent(
        rule_id=matching_rule.id,
        severity=severity,
        rule_type=rule_type,
        title=title,
        detail=detail,
        runtime_id=runtime_id,
        deployment_id=deployment_id,
        delivered=delivered,
    )
    session.add(ev)
    session.commit()
    session.refresh(ev)

    await event_bus.publish_global(
        "alert_triggered",
        {
            "id": ev.id,
            "severity": ev.severity,
            "rule_type": ev.rule_type,
            "title": ev.title,
            "detail": ev.detail,
            "runtime_id": runtime_id,
            "deployment_id": deployment_id,
        },
    )
    return ev


async def _deliver_webhook(
    webhook_url: str,
    severity: str,
    rule_type: str,
    title: str,
    detail: str,
) -> bool:
    """Supports generic JSON webhooks as well as Feishu/DingTalk/Slack text payloads with SSRF pinning."""
    try:
        safe_url = validate_webhook_url(webhook_url)
    except ColabAPIError as exc:
        logger.warning("Blocked unsafe alert webhook URL: %s", exc.message)
        return False
    if not safe_url:
        return False

    parsed = urlsplit(safe_url)
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)

    try:
        resolved_ips = await asyncio.to_thread(_resolve_webhook_ips, hostname, port)
    except OSError as exc:
        logger.warning("Failed to resolve webhook hostname %s: %s", hostname, exc)
        return False
    if not resolved_ips:
        return False

    if not get_settings().allow_private_webhooks:
        if any(not _is_public_ip(ip_str) for ip_str in resolved_ips):
            logger.warning("Blocked webhook delivery to non-public resolved IP(s) for host %s", hostname)
            return False

    default_port = 443 if scheme == "https" else 80
    host_for_header = f"[{hostname}]" if ":" in hostname else hostname
    host_header = host_for_header if port == default_port else f"{host_for_header}:{port}"
    headers = {"Host": host_header}
    extensions = {"sni_hostname": hostname} if scheme == "https" else None

    payload = {
        "msg_type": "text",
        "severity": severity,
        "rule_type": rule_type,
        "title": title,
        "detail": detail,
        "text": f"[Colab Console | {severity.upper()}] {title}\n{detail}",
        "content": {"text": f"[Colab Console | {severity.upper()}] {title}\n{detail}"},
    }
    last_exc: Optional[Exception] = None
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False, trust_env=False) as client:
            for pinned_ip in resolved_ips:
                pinned_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
                pinned_netloc = pinned_host if port == default_port else f"{pinned_host}:{port}"
                pinned_url = urlunsplit((scheme, pinned_netloc, parsed.path or "/", parsed.query, ""))
                req = client.build_request(
                    "POST",
                    pinned_url,
                    json=payload,
                    headers=headers,
                    extensions=extensions,
                )
                try:
                    resp = await client.send(req)
                    return resp.status_code < 400
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.NetworkError) as exc:
                    last_exc = exc
                    continue
    except Exception as exc:
        last_exc = exc
    if last_exc is not None:
        logger.warning("Alert webhook delivery failed for %s: %s", hostname, last_exc)
    return False
