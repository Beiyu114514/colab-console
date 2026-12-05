from datetime import timedelta
from typing import Optional

import httpx
from sqlmodel import Session, select

from app.core.events import event_bus
from app.models.entities import AlertEvent, AlertRule, utcnow


async def trigger_alert(
    session: Session,
    rule_type: str,
    title: str,
    detail: str,
    severity: str = "warn",
    runtime_id: Optional[str] = None,
    deployment_id: Optional[str] = None,
    cooldown_seconds: int = 120,
) -> Optional[AlertEvent]:
    rules = session.exec(
        select(AlertRule).where(AlertRule.rule_type == rule_type, AlertRule.enabled == True)  # noqa: E712
    ).all()

    now = utcnow()
    matching_rule = rules[0] if rules else None

    # Deduplicate noisy alerts within cooldown window
    recent = session.exec(
        select(AlertEvent)
        .where(
            AlertEvent.rule_type == rule_type,
            AlertEvent.runtime_id == runtime_id,
            AlertEvent.deployment_id == deployment_id,
            AlertEvent.created_at >= now - timedelta(seconds=cooldown_seconds),
        )
        .order_by(AlertEvent.created_at.desc())
    ).first()
    if recent:
        return None

    delivered = False
    for r in rules:
        if r.webhook_url:
            delivered = await _deliver_webhook(r.webhook_url, severity, rule_type, title, detail)
        r.last_triggered_at = now
        session.add(r)

    ev = AlertEvent(
        rule_id=matching_rule.id if matching_rule else None,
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
    """Supports generic JSON webhooks as well as Feishu/DingTalk/Slack text payloads."""
    payload = {
        "msg_type": "text",
        "severity": severity,
        "rule_type": rule_type,
        "title": title,
        "detail": detail,
        "text": f"[Colab Console | {severity.upper()}] {title}\n{detail}",
        "content": {"text": f"[Colab Console | {severity.upper()}] {title}\n{detail}"},
    }
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(webhook_url, json=payload)
            return resp.status_code < 400
    except Exception:
        return False
