import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import re
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, delete, select

from app.core.config import get_settings
from app.core.db import get_engine
from app.core.events import event_bus
from app.models.entities import (
    AlertRule,
    ComputeUnitConfig,
    ComputeUnitSample,
    RuntimeComputeUsage,
    RuntimeRecord,
    utcnow,
)
from app.models.schemas import (
    ComputeUnitBucketOut,
    ComputeUnitConfigOut,
    ComputeUnitConfigUpdateIn,
    ComputeUnitSampleOut,
    ComputeUnitsHistoryOut,
    ComputeUnitsOverviewOut,
    HardwareRateOut,
    RuntimeComputeUsageOut,
)
from app.providers.base import ColabAPIError
from app.providers.colab_control import sanitize_upstream_error_text
from app.providers.mock_colab import SPEC_CATALOG, lookup_spec_cu_rate, spec_rate_key
from app.providers.registry import registry
from app.services.alert_service import trigger_alert
from app.services.auth_service import get_active_account, get_valid_access_token

logger = logging.getLogger(__name__)

_MODE_LOCKS: dict[str, asyncio.Lock] = {}
_LOCK_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _get_mode_lock(mode: str) -> asyncio.Lock:
    global _LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _LOCK_LOOP is not loop:
        _MODE_LOCKS.clear()
        _LOCK_LOOP = loop
    lock = _MODE_LOCKS.get(mode)
    if lock is None:
        lock = asyncio.Lock()
        _MODE_LOCKS[mode] = lock
    return lock


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _safe_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _safe_str_list(val: Any) -> list[str]:
    if not isinstance(val, list):
        return []
    out: list[str] = []
    for item in val:
        s = str(item).strip()
        if s and s not in out:
            out.append(s)
    return out


def _load_json_list(raw: str) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return _safe_str_list(data)
    except Exception:
        return []


def parse_custom_rates(raw_json: str) -> dict[str, float]:
    if not raw_json:
        return {}
    try:
        data = json.loads(raw_json)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in data.items():
        num = _safe_float(v)
        if num is not None and 0.0 <= num <= 1000.0:
            key = str(k).strip().upper()
            if key:
                out[key] = round(num, 4)
    return out


_RAW_HTML_ERROR_RE = re.compile(
    r"<!doctype\s+html|<html\b|<head\b|<body\b|<style\b|<meta\b|<title\b", re.IGNORECASE
)
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b", re.IGNORECASE)


def sanitize_ccu_api_error(raw: str) -> str:
    """Normalizes both live and legacy persisted CCU error strings, stripping any raw HTML."""
    text = (raw or "").strip()
    if not text:
        return ""
    if _RAW_HTML_ERROR_RE.search(text):
        status_match = _HTTP_STATUS_RE.search(text)
        code = int(status_match.group(1)) if status_match else None
        summary = sanitize_upstream_error_text(text, status_code=code)
        if code is not None:
            if summary and summary != f"HTTP {code}":
                return f"Colab CCU 端点返回 HTTP {code} ({summary})"
            return f"Colab CCU 端点返回 HTTP {code}"
        return f"Colab CCU 端点返回异常页面（{summary}）" if summary else "Colab CCU 端点返回异常 HTML 页面"
    return text[:300]


def _extract_accelerators_by_variant(raw_items: Any, variant_token: str) -> list[str]:
    if not isinstance(raw_items, list):
        return []
    out: list[str] = []
    token = variant_token.upper()
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        variant = str(entry.get("variant") or "").upper()
        if token not in variant:
            continue
        for model in _safe_str_list(entry.get("models")):
            if model not in out:
                out.append(model)
    return out


def _merge_unique(primary: list[str], extra: list[str]) -> list[str]:
    out = list(primary)
    for item in extra:
        if item not in out:
            out.append(item)
    return out


def parse_ccu_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalizes Colab /tun/m/ccu-info or /v1/user-info response fields."""
    balance = _safe_float(raw.get("currentBalance"))
    if balance is None:
        balance = _safe_float(raw.get("paidComputeUnitsBalance"))
    if balance is None:
        balance = _safe_float(raw.get("paid_compute_units_balance"))
    if balance is None:
        balance = _safe_float(raw.get("current_balance"))
    if balance is not None:
        balance = max(0.0, balance)

    rate = _safe_float(raw.get("consumptionRateHourly"))
    if rate is None:
        rate = _safe_float(raw.get("consumption_rate_hourly"))
    rate = max(0.0, rate or 0.0)

    assignments = _safe_int(raw.get("assignmentsCount"))
    if assignments is None:
        assignments = _safe_int(raw.get("assignments_count"))

    eligible_acc = raw.get("eligibleAccelerators") or raw.get("eligible_accelerators")
    ineligible_acc = raw.get("ineligibleAccelerators") or raw.get("ineligible_accelerators")

    eligible_gpus = _merge_unique(
        _safe_str_list(raw.get("eligibleGpus") or raw.get("eligible_gpus")),
        _extract_accelerators_by_variant(eligible_acc, "GPU"),
    )
    ineligible_gpus = _merge_unique(
        _safe_str_list(raw.get("ineligibleGpus") or raw.get("ineligible_gpus")),
        _extract_accelerators_by_variant(ineligible_acc, "GPU"),
    )
    eligible_tpus = _merge_unique(
        _safe_str_list(raw.get("eligibleTpus") or raw.get("eligible_tpus")),
        _extract_accelerators_by_variant(eligible_acc, "TPU"),
    )
    ineligible_tpus = _merge_unique(
        _safe_str_list(raw.get("ineligibleTpus") or raw.get("ineligible_tpus")),
        _extract_accelerators_by_variant(ineligible_acc, "TPU"),
    )

    free_info = raw.get("freeCcuQuotaInfo") or raw.get("free_ccu_quota_info") or {}
    free_remaining: Optional[float] = None
    free_refill_at: Optional[datetime] = None
    if isinstance(free_info, dict):
        free_remaining = _safe_float(
            free_info.get("remainingTokens")
            if "remainingTokens" in free_info
            else free_info.get("remaining_tokens")
        )
        if free_remaining is not None:
            free_remaining = max(0.0, free_remaining)
        refill_sec = _safe_float(
            free_info.get("nextRefillTimestampSec")
            if "nextRefillTimestampSec" in free_info
            else free_info.get("next_refill_timestamp_sec")
        )
        if refill_sec is not None and refill_sec > 0:
            try:
                free_refill_at = datetime.fromtimestamp(refill_sec, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                free_refill_at = None

    return {
        "balance": round(balance, 4) if balance is not None else None,
        "consumption_rate_hourly": round(rate, 4),
        "assignments_count": assignments,
        "eligible_gpus": eligible_gpus,
        "ineligible_gpus": ineligible_gpus,
        "eligible_tpus": eligible_tpus,
        "ineligible_tpus": ineligible_tpus,
        "free_quota_remaining": round(free_remaining, 2) if free_remaining is not None else None,
        "free_quota_next_refill_at": free_refill_at,
    }


def get_or_create_compute_unit_config(session: Session, mode: Optional[str] = None) -> ComputeUnitConfig:
    target_mode = mode or registry.mode
    cfg = session.get(ComputeUnitConfig, target_mode)
    if cfg is not None:
        return cfg
    settings = get_settings()
    cfg = ComputeUnitConfig(
        mode=target_mode,
        poll_interval_seconds=max(15, min(3600, settings.compute_unit_poll_interval_seconds)),
        daily_budget_cu=50.0 if target_mode == "mock" else None,
        monthly_budget_cu=500.0 if target_mode == "mock" else None,
        manual_balance_cu=None,
        unit_price_usd=settings.compute_unit_price_usd if settings.compute_unit_price_usd > 0 else 0.10,
        custom_rates_json="{}",
        updated_at=utcnow(),
    )
    session.add(cfg)
    try:
        session.commit()
        session.refresh(cfg)
        return cfg
    except IntegrityError:
        session.rollback()
        existing = session.get(ComputeUnitConfig, target_mode)
        if existing is not None:
            return existing
        raise


def config_to_out(cfg: ComputeUnitConfig) -> ComputeUnitConfigOut:
    return ComputeUnitConfigOut(
        mode="live" if cfg.mode == "live" else "mock",
        poll_interval_seconds=cfg.poll_interval_seconds,
        daily_budget_cu=cfg.daily_budget_cu,
        monthly_budget_cu=cfg.monthly_budget_cu,
        manual_balance_cu=cfg.manual_balance_cu,
        manual_balance_updated_at=cfg.manual_balance_updated_at,
        unit_price_usd=cfg.unit_price_usd,
        custom_rates=parse_custom_rates(cfg.custom_rates_json),
        updated_at=cfg.updated_at,
    )


def update_compute_unit_config(
    session: Session,
    body: ComputeUnitConfigUpdateIn,
    mode: Optional[str] = None,
) -> ComputeUnitConfig:
    target_mode = mode or registry.mode
    cfg = get_or_create_compute_unit_config(session, target_mode)
    fields_set = body.model_fields_set
    now = utcnow()

    if "poll_interval_seconds" in fields_set and body.poll_interval_seconds is not None:
        cfg.poll_interval_seconds = body.poll_interval_seconds
    if "daily_budget_cu" in fields_set:
        cfg.daily_budget_cu = body.daily_budget_cu
    if "monthly_budget_cu" in fields_set:
        cfg.monthly_budget_cu = body.monthly_budget_cu
    if "unit_price_usd" in fields_set and body.unit_price_usd is not None:
        cfg.unit_price_usd = body.unit_price_usd
    if "custom_rates" in fields_set:
        cfg.custom_rates_json = json.dumps(body.custom_rates or {}, sort_keys=True)
    if "manual_balance_cu" in fields_set:
        cfg.manual_balance_cu = body.manual_balance_cu
        cfg.manual_balance_updated_at = now if body.manual_balance_cu is not None else None
        if target_mode == "mock" and body.manual_balance_cu is not None:
            registry.mock_control.set_ccu_balance(body.manual_balance_cu)

    cfg.updated_at = now
    session.add(cfg)
    session.commit()
    session.refresh(cfg)

    # Recompute effective estimated rates on active runtime ledgers if custom rates changed
    if "custom_rates" in fields_set:
        custom_rates = parse_custom_rates(cfg.custom_rates_json)
        usages = session.exec(
            select(RuntimeComputeUsage).where(
                RuntimeComputeUsage.provider_mode == target_mode,
                RuntimeComputeUsage.status == "READY",
            )
        ).all()
        for u in usages:
            u.estimated_rate_hourly = lookup_spec_cu_rate(
                u.variant, u.accelerator, u.shape, custom_rates
            )
            u.updated_at = now
            session.add(u)
        if usages:
            session.commit()

    return cfg


def ensure_runtime_usage_ledger(
    session: Session,
    rt: RuntimeRecord,
    custom_rates: Optional[dict[str, float]] = None,
    now: Optional[datetime] = None,
    start_from_now: bool = False,
) -> RuntimeComputeUsage:
    ts = now or utcnow()
    if custom_rates is None:
        cfg = get_or_create_compute_unit_config(session, rt.provider_mode)
        custom_rates = parse_custom_rates(cfg.custom_rates_json)

    rate = lookup_spec_cu_rate(rt.variant, rt.accelerator, rt.shape, custom_rates)
    usage = session.get(RuntimeComputeUsage, rt.id)
    if usage is None:
        started = ts if start_from_now else (_as_utc(rt.created_at) or ts)
        # Avoid claiming huge backlog for a runtime newly discovered long after creation
        last_acc = ts if (start_from_now or (ts - started).total_seconds() > 300) else started
        usage = RuntimeComputeUsage(
            runtime_id=rt.id,
            resource_name=rt.resource_name,
            runtime_display_name=rt.display_name or rt.resource_name,
            provider_mode=rt.provider_mode,
            variant=rt.variant,
            accelerator=rt.accelerator,
            shape=rt.shape,
            status=rt.status,
            estimated_rate_hourly=rate,
            total_consumed_cu=0.0,
            active_seconds=0.0,
            started_at=started,
            last_accounted_at=last_acc,
            ended_at=None if rt.status == "READY" else ts,
            updated_at=ts,
        )
        session.add(usage)
        try:
            session.commit()
            session.refresh(usage)
            return usage
        except IntegrityError:
            session.rollback()
            usage = session.get(RuntimeComputeUsage, rt.id)
            if usage is None:
                raise

    changed = False
    label = rt.display_name or rt.resource_name
    if usage.runtime_display_name != label:
        usage.runtime_display_name = label
        changed = True
    if usage.resource_name != rt.resource_name:
        usage.resource_name = rt.resource_name
        changed = True
    if usage.estimated_rate_hourly != rate:
        usage.estimated_rate_hourly = rate
        changed = True
    if usage.status != rt.status:
        usage.status = rt.status
        if rt.status == "READY":
            usage.ended_at = None
            usage.last_accounted_at = ts
        elif usage.ended_at is None:
            usage.ended_at = ts
        changed = True
    if changed:
        usage.updated_at = ts
        session.add(usage)
        session.commit()
        session.refresh(usage)
    return usage


def settle_runtime_usage_with_delta(
    session: Session,
    rt: RuntimeRecord,
    final_status: Optional[str] = None,
) -> tuple[Optional[RuntimeComputeUsage], float]:
    """Accrues elapsed usage when a runtime is deleted or marked UNREACHABLE and returns (usage, settled_cu)."""
    now = utcnow()
    cfg = get_or_create_compute_unit_config(session, rt.provider_mode)
    custom_rates = parse_custom_rates(cfg.custom_rates_json)
    rate = lookup_spec_cu_rate(rt.variant, rt.accelerator, rt.shape, custom_rates)

    # Check prior ledger status BEFORE syncing rt.status (callers may have already mutated rt.status to UNREACHABLE)
    existing = session.get(RuntimeComputeUsage, rt.id)
    if existing is None:
        was_ready = rt.status == "READY"
        usage = ensure_runtime_usage_ledger(session, rt, custom_rates=custom_rates, now=now)
    else:
        usage = existing
        was_ready = usage.status == "READY"
        label = rt.display_name or rt.resource_name
        if usage.runtime_display_name != label:
            usage.runtime_display_name = label
        if usage.resource_name != rt.resource_name:
            usage.resource_name = rt.resource_name
        usage.estimated_rate_hourly = rate

    max_gap_sec = max(cfg.poll_interval_seconds * 3, 600)
    settled_cu = 0.0

    if was_ready:
        last_acc = _as_utc(usage.last_accounted_at) or now
        dt_sec = max(0.0, min((now - last_acc).total_seconds(), float(max_gap_sec)))
        if dt_sec > 0:
            consumed = usage.estimated_rate_hourly * (dt_sec / 3600.0)
            settled_cu = round(max(0.0, consumed), 6)
            usage.active_seconds = round(usage.active_seconds + dt_sec, 2)
            usage.total_consumed_cu = round(usage.total_consumed_cu + settled_cu, 6)
        usage.last_accounted_at = now

    effective_status = final_status or rt.status
    if effective_status:
        usage.status = effective_status
        if effective_status != "READY":
            usage.ended_at = usage.ended_at or now
    usage.updated_at = now
    session.add(usage)
    session.commit()
    session.refresh(usage)
    return usage, settled_cu


def settle_runtime_usage(
    session: Session,
    rt: RuntimeRecord,
    final_status: Optional[str] = None,
) -> Optional[RuntimeComputeUsage]:
    """Accrues elapsed usage right before/after a runtime is deleted or marked UNREACHABLE."""
    usage, _ = settle_runtime_usage_with_delta(session, rt, final_status=final_status)
    return usage


def _sum_consumed_since(session: Session, mode: str, since: datetime) -> float:
    total = session.exec(
        select(func.coalesce(func.sum(ComputeUnitSample.consumed_cu), 0.0)).where(
            ComputeUnitSample.provider_mode == mode,
            ComputeUnitSample.ts >= since,
        )
    ).one()
    return round(float(total or 0.0), 4)


async def _evaluate_compute_unit_alerts(
    session: Session,
    sample: ComputeUnitSample,
    consumed_24h: float,
) -> None:
    is_mock = sample.provider_mode == "mock"
    title_prefix = "[Sandbox] " if is_mock else ""
    deliver_webhook = not is_mock
    cooldown_scope = sample.provider_mode

    # 1. Low balance alert (balance <= threshold)
    if sample.balance is not None:
        low_rules = list(
            session.exec(
                select(AlertRule).where(
                    AlertRule.rule_type == "CCU_BALANCE_LOW",
                    AlertRule.enabled == True,  # noqa: E712
                )
            ).all()
        )
        breached_low = [r for r in low_rules if sample.balance <= r.threshold]
        if breached_low:
            threshold = max(r.threshold for r in breached_low)
            severity = "critical" if sample.balance <= min(5.0, threshold * 0.25) else "warn"
            rem_text = ""
            if sample.consumption_rate_hourly > 0:
                rem_h = sample.balance / sample.consumption_rate_hourly
                rem_text = f"，按当前速率 {sample.consumption_rate_hourly:.2f} CU/h 预计仅剩 {rem_h:.1f} 小时"
            await trigger_alert(
                session,
                rule_type="CCU_BALANCE_LOW",
                severity=severity,
                title=f"{title_prefix}计算点数余额低于预警阈值 (≤ {threshold:.1f} CU)",
                detail=f"当前剩余 {sample.balance:.2f} CU（来源：{sample.source}）{rem_text}",
                cooldown_seconds=900,
                matched_rules=breached_low,
                deliver_webhook=deliver_webhook,
                cooldown_scope=cooldown_scope,
            )

    # 2. High hourly burn rate alert (consumption_rate_hourly >= threshold)
    if sample.consumption_rate_hourly > 0:
        rate_rules = list(
            session.exec(
                select(AlertRule).where(
                    AlertRule.rule_type == "CCU_BURN_RATE_HIGH",
                    AlertRule.enabled == True,  # noqa: E712
                )
            ).all()
        )
        breached_rate = [r for r in rate_rules if sample.consumption_rate_hourly >= r.threshold]
        if breached_rate:
            threshold = min(r.threshold for r in breached_rate)
            await trigger_alert(
                session,
                rule_type="CCU_BURN_RATE_HIGH",
                severity="warn",
                title=f"{title_prefix}计算点数消耗速率超过 {threshold:.1f} CU/h",
                detail=(
                    f"当前总消耗速率 {sample.consumption_rate_hourly:.2f} CU/h，"
                    f"活跃算力实例 {sample.active_assignments} 个"
                ),
                cooldown_seconds=900,
                matched_rules=breached_rate,
                deliver_webhook=deliver_webhook,
                cooldown_scope=cooldown_scope,
            )

    # 3. 24h cumulative usage alert (consumed_24h >= threshold)
    if consumed_24h > 0:
        daily_rules = list(
            session.exec(
                select(AlertRule).where(
                    AlertRule.rule_type == "CCU_DAILY_USAGE_HIGH",
                    AlertRule.enabled == True,  # noqa: E712
                )
            ).all()
        )
        breached_daily = [r for r in daily_rules if consumed_24h >= r.threshold]
        if breached_daily:
            threshold = min(r.threshold for r in breached_daily)
            await trigger_alert(
                session,
                rule_type="CCU_DAILY_USAGE_HIGH",
                severity="warn",
                title=f"{title_prefix}近 24 小时计算点数用量超过 {threshold:.1f} CU",
                detail=(
                    f"近 24 小时累计消耗 {consumed_24h:.2f} CU，"
                    f"当前速率 {sample.consumption_rate_hourly:.2f} CU/h"
                ),
                cooldown_seconds=900,
                matched_rules=breached_daily,
                deliver_webhook=deliver_webhook,
                cooldown_scope=cooldown_scope,
            )


async def sample_compute_units(
    session: Session,
    mode: Optional[str] = None,
    publish_event: bool = True,
    already_settled_cu: float = 0.0,
) -> ComputeUnitSample:
    """
    Collects one compute unit telemetry point for the active mode, updates per-runtime
    consumption ledgers, evaluates compute unit alert rules, and emits an SSE event.
    """
    target_mode = mode or registry.mode
    lock = _get_mode_lock(target_mode)
    async with lock:
        return await _sample_compute_units_locked(
            session,
            target_mode,
            publish_event=publish_event,
            already_settled_cu=max(0.0, float(already_settled_cu or 0.0)),
        )


async def _sample_compute_units_locked(
    session: Session,
    target_mode: str,
    publish_event: bool = True,
    already_settled_cu: float = 0.0,
) -> ComputeUnitSample:
    now = utcnow()
    cfg = get_or_create_compute_unit_config(session, target_mode)
    custom_rates = parse_custom_rates(cfg.custom_rates_json)
    acc = get_active_account(session, target_mode)

    # Load all READY runtimes in this mode and compute local estimated burn rate
    ready_runtimes = list(
        session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.provider_mode == target_mode,
                RuntimeRecord.status == "READY",
            )
        ).all()
    )
    usages: list[RuntimeComputeUsage] = [
        ensure_runtime_usage_ledger(session, rt, custom_rates=custom_rates, now=now)
        for rt in ready_runtimes
    ]
    # Close any stale READY usage records whose RuntimeRecord is no longer READY
    ready_ids = {rt.id for rt in ready_runtimes}
    stale_usages = list(
        session.exec(
            select(RuntimeComputeUsage).where(
                RuntimeComputeUsage.provider_mode == target_mode,
                RuntimeComputeUsage.status == "READY",
            )
        ).all()
    )
    for su in stale_usages:
        if su.runtime_id not in ready_ids:
            rt_row = session.get(RuntimeRecord, su.runtime_id)
            su.status = rt_row.status if rt_row else "DELETED"
            su.ended_at = su.ended_at or now
            su.updated_at = now
            session.add(su)

    estimated_rate = round(sum(u.estimated_rate_hourly for u in usages), 4)

    prev_sample = session.exec(
        select(ComputeUnitSample)
        .where(ComputeUnitSample.provider_mode == target_mode)
        .order_by(ComputeUnitSample.ts.desc(), ComputeUnitSample.id.desc())
    ).first()

    # Query upstream provider (Mock or Live Google Colab CCU endpoint)
    source = "mock" if target_mode == "mock" else "estimated"
    balance: Optional[float] = None
    consumption_rate_hourly = estimated_rate
    active_assignments = len(ready_runtimes)
    free_quota_remaining: Optional[float] = None
    free_quota_next_refill_at: Optional[datetime] = None
    eligible_gpus: list[str] = []
    ineligible_gpus: list[str] = []
    eligible_tpus: list[str] = []
    ineligible_tpus: list[str] = []
    api_error = ""

    control = registry.get_control(target_mode)
    if acc is not None:
        try:
            access_token = await get_valid_access_token(session, target_mode)
            raw_ccu = await control.get_ccu_info(access_token)
            parsed = parse_ccu_payload(raw_ccu)
            if target_mode == "mock":
                source = "mock"
                balance = parsed["balance"]
                # Use configured custom rates if present, otherwise provider rate
                consumption_rate_hourly = (
                    estimated_rate if custom_rates else parsed["consumption_rate_hourly"]
                )
            else:
                has_live_signal = (
                    parsed["balance"] is not None
                    or parsed["free_quota_remaining"] is not None
                    or parsed["assignments_count"] is not None
                    or bool(parsed["eligible_gpus"])
                    or bool(parsed["eligible_tpus"])
                )
                if has_live_signal:
                    source = "live_api"
                    balance = parsed["balance"]
                    if parsed["consumption_rate_hourly"] > 0 or active_assignments == 0:
                        consumption_rate_hourly = parsed["consumption_rate_hourly"]
                    else:
                        consumption_rate_hourly = estimated_rate
                else:
                    source = "estimated"
                    api_error = "Colab CCU 端点返回空负载，已自动切换为本地规格速率估算。"

            if parsed["assignments_count"] is not None:
                active_assignments = max(parsed["assignments_count"], len(ready_runtimes))
            free_quota_remaining = parsed["free_quota_remaining"]
            free_quota_next_refill_at = parsed["free_quota_next_refill_at"]
            eligible_gpus = parsed["eligible_gpus"]
            ineligible_gpus = parsed["ineligible_gpus"]
            eligible_tpus = parsed["eligible_tpus"]
            ineligible_tpus = parsed["ineligible_tpus"]
        except ColabAPIError as exc:
            source = "estimated"
            api_error = sanitize_ccu_api_error(exc.message)
        except Exception as exc:
            source = "estimated"
            api_error = sanitize_ccu_api_error(f"CCU 采集异常，已降级为本地估算: {str(exc)[:240]}")
    elif target_mode == "live":
        api_error = "尚未绑定 Google Colab OAuth 账号，当前仅统计本地已知实例估算值。"

    # Determine interval consumption (consumed_cu) since previous sample
    max_gap_sec = max(cfg.poll_interval_seconds * 3, 600)
    dt_sec = 0.0
    if prev_sample is not None:
        prev_ts = _as_utc(prev_sample.ts) or now
        dt_sec = max(0.0, min((now - prev_ts).total_seconds(), float(max_gap_sec)))

    avg_rate = (
        (prev_sample.consumption_rate_hourly + consumption_rate_hourly) / 2.0
        if prev_sample is not None
        else consumption_rate_hourly
    )
    rate_based_delta = max(0.0, avg_rate * (dt_sec / 3600.0))

    if (
        source in ("live_api", "mock")
        and balance is not None
        and prev_sample is not None
        and prev_sample.balance is not None
        and prev_sample.source == source
    ):
        # Detect top-up / manual balance calibration jump (balance increased)
        manual_ts = _as_utc(cfg.manual_balance_updated_at)
        prev_ts = _as_utc(prev_sample.ts)
        calibrated_since_prev = manual_ts is not None and prev_ts is not None and manual_ts > prev_ts
        if target_mode == "mock" and custom_rates:
            delta_consumed = rate_based_delta
            if calibrated_since_prev:
                since_cal_sec = max(0.0, min((now - manual_ts).total_seconds(), float(max_gap_sec)))
                cal_deduct = max(0.0, consumption_rate_hourly * (since_cal_sec / 3600.0))
                base_bal = cfg.manual_balance_cu if cfg.manual_balance_cu is not None else balance
                balance = round(max(0.0, base_bal - cal_deduct), 4)
            else:
                balance = round(max(0.0, prev_sample.balance - delta_consumed), 4)
            registry.mock_control.set_ccu_balance(balance)
        elif calibrated_since_prev or balance > prev_sample.balance + 1e-6:
            delta_consumed = rate_based_delta
        else:
            observed_drop = max(0.0, prev_sample.balance - balance)
            delta_consumed = observed_drop
    else:
        delta_consumed = rate_based_delta

    if source == "estimated" and already_settled_cu > delta_consumed:
        delta_consumed = already_settled_cu

    delta_consumed = round(max(0.0, delta_consumed), 6)

    # Fallback manual balance deduction when live API does not provide a balance
    if balance is None and cfg.manual_balance_cu is not None:
        manual_ts = _as_utc(cfg.manual_balance_updated_at)
        prev_ts = _as_utc(prev_sample.ts) if prev_sample is not None else None
        if (
            prev_sample is not None
            and prev_sample.balance is not None
            and prev_sample.source == "estimated"
            and (manual_ts is None or (prev_ts is not None and prev_ts >= manual_ts))
        ):
            balance = round(max(0.0, prev_sample.balance - delta_consumed), 4)
        else:
            # Fresh calibration: deduct only consumption elapsed AFTER calibration, never prior interval
            if manual_ts is not None:
                since_cal_sec = max(0.0, min((now - manual_ts).total_seconds(), float(max_gap_sec)))
                cal_deduct = max(0.0, consumption_rate_hourly * (since_cal_sec / 3600.0))
            else:
                cal_deduct = 0.0
            balance = round(max(0.0, cfg.manual_balance_cu - cal_deduct), 4)

    # Apportion remaining (not-yet-settled) consumption to active READY runtimes weighted by (rate * active elapsed time)
    apportionable_cu = round(max(0.0, delta_consumed - already_settled_cu), 6)
    if usages:
        u_dts: list[float] = []
        weights: list[float] = []
        for u in usages:
            last_acc = _as_utc(u.last_accounted_at) or now
            u_dt = max(0.0, min((now - last_acc).total_seconds(), float(max_gap_sec)))
            u_dts.append(u_dt)
            weights.append(max(0.0, u.estimated_rate_hourly * (u_dt / 3600.0)))
        total_weight = sum(weights)
        for u, u_dt, w in zip(usages, u_dts, weights):
            if u_dt > 0:
                u.active_seconds = round(u.active_seconds + u_dt, 2)
            if apportionable_cu > 0 and total_weight > 0:
                share = w / total_weight
                u.total_consumed_cu = round(u.total_consumed_cu + apportionable_cu * share, 6)
            elif prev_sample is None and already_settled_cu == 0.0 and u_dt > 0:
                u.total_consumed_cu = round(
                    u.total_consumed_cu + u.estimated_rate_hourly * (u_dt / 3600.0), 6
                )
            u.last_accounted_at = now
            u.updated_at = now
            session.add(u)

    sample = ComputeUnitSample(
        ts=now,
        provider_mode=target_mode,
        account_email=acc.email if acc else "",
        subscription_tier=acc.subscription_tier if acc else "SUBSCRIPTION_TIER_FREE",
        source=source,
        balance=round(balance, 4) if balance is not None else None,
        consumption_rate_hourly=round(consumption_rate_hourly, 4),
        estimated_rate_hourly=round(estimated_rate, 4),
        active_assignments=active_assignments,
        consumed_cu=delta_consumed,
        free_quota_remaining=free_quota_remaining,
        free_quota_next_refill_at=free_quota_next_refill_at,
        eligible_gpus_json=json.dumps(eligible_gpus),
        ineligible_gpus_json=json.dumps(ineligible_gpus),
        eligible_tpus_json=json.dumps(eligible_tpus),
        ineligible_tpus_json=json.dumps(ineligible_tpus),
        api_error=api_error,
    )
    session.add(sample)
    session.commit()
    session.refresh(sample)

    # Prune old samples beyond retention window
    retention_days = max(1, get_settings().compute_unit_retention_days)
    cutoff = now - timedelta(days=retention_days)
    session.exec(delete(ComputeUnitSample).where(ComputeUnitSample.ts < cutoff))
    session.commit()

    consumed_24h = _sum_consumed_since(session, target_mode, now - timedelta(hours=24))
    await _evaluate_compute_unit_alerts(session, sample, consumed_24h)

    if publish_event:
        rem_hours = (
            round(sample.balance / sample.consumption_rate_hourly, 2)
            if sample.balance is not None and sample.consumption_rate_hourly > 0
            else None
        )
        await event_bus.publish_global(
            "compute_units_updated",
            {
                "mode": target_mode,
                "source": sample.source,
                "balance": sample.balance,
                "consumption_rate_hourly": sample.consumption_rate_hourly,
                "consumed_24h": consumed_24h,
                "estimated_remaining_hours": rem_hours,
                "active_assignments": sample.active_assignments,
            },
        )
    return sample


def seed_mock_compute_units_if_empty(session: Session) -> None:
    """Seeds a realistic 6-hour sandbox history when empty, or rehydrates mock CCU balance on restart."""
    latest_existing = session.exec(
        select(ComputeUnitSample)
        .where(ComputeUnitSample.provider_mode == "mock")
        .order_by(ComputeUnitSample.ts.desc(), ComputeUnitSample.id.desc())
    ).first()
    if latest_existing is not None:
        if latest_existing.balance is not None:
            registry.mock_control.set_ccu_balance(latest_existing.balance)
        return

    cfg = get_or_create_compute_unit_config(session, "mock")
    acc = get_active_account(session, "mock")
    ready_rts = list(
        session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.provider_mode == "mock",
                RuntimeRecord.status == "READY",
            )
        ).all()
    )
    now = utcnow()
    custom_rates = parse_custom_rates(cfg.custom_rates_json)
    base_rate = (
        round(
            sum(
                lookup_spec_cu_rate(rt.variant, rt.accelerator, rt.shape, custom_rates)
                for rt in ready_rts
            ),
            4,
        )
        if ready_rts
        else 1.76
    )

    # Seed 13 samples spanning the past 6 hours (every 30 min up to now)
    step_minutes = 30
    steps = 12
    start_balance = 500.0
    step_cu = round(base_rate * (step_minutes / 60.0), 4)
    running_balance = start_balance

    for idx in range(steps, -1, -1):
        ts = now - timedelta(minutes=idx * step_minutes)
        consumed = step_cu if idx < steps else 0.0
        running_balance = round(max(0.0, running_balance - consumed), 4)
        session.add(
            ComputeUnitSample(
                ts=ts,
                provider_mode="mock",
                account_email=acc.email if acc else "demo-pro-plus@colab.local",
                subscription_tier=acc.subscription_tier if acc else "SUBSCRIPTION_TIER_PRO_PLUS",
                source="mock",
                balance=running_balance,
                consumption_rate_hourly=base_rate,
                estimated_rate_hourly=base_rate,
                active_assignments=len(ready_rts),
                consumed_cu=consumed,
                free_quota_remaining=100.0,
                free_quota_next_refill_at=now + timedelta(hours=12),
                eligible_gpus_json=json.dumps(["T4", "L4", "A100", "H100"]),
                ineligible_gpus_json="[]",
                eligible_tpus_json=json.dumps(["V2_8", "V6E_1"]),
                ineligible_tpus_json="[]",
                api_error="",
            )
        )

    # Sync mock provider balance to exact last seeded sample and seed initial runtime ledger
    registry.mock_control.set_ccu_balance(running_balance)

    for rt in ready_rts:
        usage = session.get(RuntimeComputeUsage, rt.id)
        rate = lookup_spec_cu_rate(rt.variant, rt.accelerator, rt.shape, custom_rates)
        rt_cu = round(rate * 6.0, 4)
        if usage is None:
            session.add(
                RuntimeComputeUsage(
                    runtime_id=rt.id,
                    resource_name=rt.resource_name,
                    runtime_display_name=rt.display_name or rt.resource_name,
                    provider_mode="mock",
                    variant=rt.variant,
                    accelerator=rt.accelerator,
                    shape=rt.shape,
                    status=rt.status,
                    estimated_rate_hourly=rate,
                    total_consumed_cu=rt_cu,
                    active_seconds=6.0 * 3600.0,
                    started_at=now - timedelta(hours=6),
                    last_accounted_at=now,
                    ended_at=None,
                    updated_at=now,
                )
            )
        elif usage.total_consumed_cu == 0.0 and usage.active_seconds == 0.0:
            usage.estimated_rate_hourly = rate
            usage.total_consumed_cu = rt_cu
            usage.active_seconds = 6.0 * 3600.0
            usage.started_at = now - timedelta(hours=6)
            usage.last_accounted_at = now
            usage.updated_at = now
            session.add(usage)
    session.commit()


def build_compute_units_overview(
    session: Session,
    mode: Optional[str] = None,
) -> ComputeUnitsOverviewOut:
    target_mode = mode or registry.mode
    cfg = get_or_create_compute_unit_config(session, target_mode)
    custom_rates = parse_custom_rates(cfg.custom_rates_json)
    acc = get_active_account(session, target_mode)
    now = utcnow()

    latest = session.exec(
        select(ComputeUnitSample)
        .where(ComputeUnitSample.provider_mode == target_mode)
        .order_by(ComputeUnitSample.ts.desc(), ComputeUnitSample.id.desc())
    ).first()

    # Ensure every non-deleted READY runtime has a ledger row
    runtimes = list(
        session.exec(
            select(RuntimeRecord).where(RuntimeRecord.provider_mode == target_mode)
        ).all()
    )
    rt_by_id = {rt.id: rt for rt in runtimes}
    ready_runtimes = [rt for rt in runtimes if rt.status == "READY"]
    for rt in ready_runtimes:
        ensure_runtime_usage_ledger(session, rt, custom_rates=custom_rates, now=now)

    estimated_rate_hourly = round(
        sum(
            lookup_spec_cu_rate(rt.variant, rt.accelerator, rt.shape, custom_rates)
            for rt in ready_runtimes
        ),
        4,
    )

    if latest is not None:
        source = latest.source if latest.source in ("live_api", "estimated", "mock") else "estimated"
        balance = latest.balance
        consumption_rate_hourly = (
            latest.consumption_rate_hourly if latest.source == "live_api" else estimated_rate_hourly
        )
        if latest.source == "mock":
            consumption_rate_hourly = estimated_rate_hourly
        if latest.source == "live_api":
            active_assignments = max(latest.active_assignments, len(ready_runtimes))
        else:
            active_assignments = len(ready_runtimes)
        free_quota_remaining = latest.free_quota_remaining
        free_quota_next_refill_at = latest.free_quota_next_refill_at
        eligible_gpus = _load_json_list(latest.eligible_gpus_json)
        ineligible_gpus = _load_json_list(latest.ineligible_gpus_json)
        eligible_tpus = _load_json_list(latest.eligible_tpus_json)
        ineligible_tpus = _load_json_list(latest.ineligible_tpus_json)
        last_sampled_at = latest.ts
        api_error = sanitize_ccu_api_error(latest.api_error)
    else:
        source = "mock" if target_mode == "mock" else "estimated"
        balance = cfg.manual_balance_cu
        consumption_rate_hourly = estimated_rate_hourly
        active_assignments = len(ready_runtimes)
        free_quota_remaining = None
        free_quota_next_refill_at = None
        eligible_gpus = []
        ineligible_gpus = []
        eligible_tpus = []
        ineligible_tpus = []
        last_sampled_at = None
        api_error = ""

    consumed_1h = _sum_consumed_since(session, target_mode, now - timedelta(hours=1))
    consumed_24h = _sum_consumed_since(session, target_mode, now - timedelta(hours=24))
    consumed_7d = _sum_consumed_since(session, target_mode, now - timedelta(days=7))
    consumed_30d = _sum_consumed_since(session, target_mode, now - timedelta(days=30))

    estimated_remaining_hours: Optional[float] = None
    if balance is not None and consumption_rate_hourly > 0:
        estimated_remaining_hours = round(balance / consumption_rate_hourly, 2)

    daily_budget_used_pct: Optional[float] = None
    if cfg.daily_budget_cu is not None and cfg.daily_budget_cu > 0:
        daily_budget_used_pct = round((consumed_24h / cfg.daily_budget_cu) * 100.0, 1)

    monthly_budget_used_pct: Optional[float] = None
    if cfg.monthly_budget_cu is not None and cfg.monthly_budget_cu > 0:
        monthly_budget_used_pct = round((consumed_30d / cfg.monthly_budget_cu) * 100.0, 1)

    # Runtime breakdown
    usage_rows = list(
        session.exec(
            select(RuntimeComputeUsage)
            .where(RuntimeComputeUsage.provider_mode == target_mode)
            .order_by(RuntimeComputeUsage.total_consumed_cu.desc())
        ).all()
    )
    total_rt_cu = sum(max(0.0, u.total_consumed_cu) for u in usage_rows)
    breakdown: list[RuntimeComputeUsageOut] = []
    for u in usage_rows:
        live_rt = rt_by_id.get(u.runtime_id)
        status = live_rt.status if live_rt else u.status
        eff_rate = (
            lookup_spec_cu_rate(u.variant, u.accelerator, u.shape, custom_rates)
            if status == "READY"
            else 0.0
        )
        share_pct = round((u.total_consumed_cu / total_rt_cu) * 100.0, 1) if total_rt_cu > 0 else 0.0
        breakdown.append(
            RuntimeComputeUsageOut(
                runtime_id=u.runtime_id,
                resource_name=u.resource_name,
                display_name=(live_rt.display_name if live_rt and live_rt.display_name else u.runtime_display_name)
                or u.resource_name,
                variant=u.variant,
                accelerator=u.accelerator,
                shape=u.shape,
                status=status,
                estimated_rate_hourly=round(eff_rate, 4),
                total_consumed_cu=round(u.total_consumed_cu, 4),
                estimated_cost_usd=round(u.total_consumed_cu * cfg.unit_price_usd, 2),
                active_seconds=round(u.active_seconds, 1),
                share_pct=share_pct,
                started_at=u.started_at,
                ended_at=u.ended_at,
                last_accounted_at=u.last_accounted_at,
            )
        )
    # Sort active READY runtimes first, then by total_consumed_cu descending
    breakdown.sort(key=lambda item: (0 if item.status == "READY" else 1, -item.total_consumed_cu))

    # Build hardware reference rate catalog
    eligible_gpu_set = {g.upper() for g in eligible_gpus}
    ineligible_gpu_set = {g.upper() for g in ineligible_gpus}
    eligible_tpu_set = {t.upper() for t in eligible_tpus}
    ineligible_tpu_set = {t.upper() for t in ineligible_tpus}

    rate_catalog: list[HardwareRateOut] = []
    for item in SPEC_CATALOG:
        k = item["key"]
        variant = k["variant"]
        accel = k["accelerator"]
        shape = k["shape"]
        rkey = spec_rate_key(variant, accel, shape)
        default_rate = float(item["cu_per_hour"])
        effective_rate = lookup_spec_cu_rate(variant, accel, shape, custom_rates)
        is_overridden = rkey in custom_rates or (bool(accel) and accel.upper() in custom_rates)

        eligible: Optional[bool] = None
        if variant == "VARIANT_CPU":
            eligible = True
        elif variant == "VARIANT_GPU" and (eligible_gpu_set or ineligible_gpu_set):
            if accel.upper() in eligible_gpu_set:
                eligible = True
            elif accel.upper() in ineligible_gpu_set:
                eligible = False
        elif variant == "VARIANT_TPU" and (eligible_tpu_set or ineligible_tpu_set):
            if accel.upper() in eligible_tpu_set:
                eligible = True
            elif accel.upper() in ineligible_tpu_set:
                eligible = False

        rate_catalog.append(
            HardwareRateOut(
                rate_key=rkey,
                variant=variant,
                accelerator=accel,
                shape=shape,
                label=item["label"],
                default_cu_per_hour=default_rate,
                effective_cu_per_hour=round(effective_rate, 4),
                is_overridden=is_overridden,
                estimated_usd_per_hour=round(effective_rate * cfg.unit_price_usd, 3),
                eligible=eligible,
            )
        )

    return ComputeUnitsOverviewOut(
        mode="live" if target_mode == "live" else "mock",
        account_email=acc.email if acc else None,
        subscription_tier=acc.subscription_tier if acc else "SUBSCRIPTION_TIER_FREE",
        source=source,  # type: ignore[arg-type]
        balance=round(balance, 4) if balance is not None else None,
        consumption_rate_hourly=round(consumption_rate_hourly, 4),
        estimated_rate_hourly=round(estimated_rate_hourly, 4),
        active_assignments=active_assignments,
        estimated_remaining_hours=estimated_remaining_hours,
        consumed_1h=round(consumed_1h, 4),
        consumed_24h=round(consumed_24h, 4),
        consumed_7d=round(consumed_7d, 4),
        consumed_30d=round(consumed_30d, 4),
        estimated_cost_24h_usd=round(consumed_24h * cfg.unit_price_usd, 2),
        estimated_cost_30d_usd=round(consumed_30d * cfg.unit_price_usd, 2),
        daily_budget_cu=cfg.daily_budget_cu,
        monthly_budget_cu=cfg.monthly_budget_cu,
        daily_budget_used_pct=daily_budget_used_pct,
        monthly_budget_used_pct=monthly_budget_used_pct,
        unit_price_usd=cfg.unit_price_usd,
        free_quota_remaining=free_quota_remaining,
        free_quota_next_refill_at=free_quota_next_refill_at,
        eligible_gpus=eligible_gpus,
        ineligible_gpus=ineligible_gpus,
        eligible_tpus=eligible_tpus,
        ineligible_tpus=ineligible_tpus,
        last_sampled_at=last_sampled_at,
        api_error=api_error,
        config=config_to_out(cfg),
        runtime_breakdown=breakdown,
        rate_catalog=rate_catalog,
    )


def build_compute_units_history(
    session: Session,
    hours: int = 24,
    limit: int = 360,
    mode: Optional[str] = None,
    tz_offset_minutes: int = 0,
) -> ComputeUnitsHistoryOut:
    target_mode = mode or registry.mode
    since = utcnow() - timedelta(hours=hours)
    by_day = hours > 72
    clamped_tz = max(-840, min(840, int(tz_offset_minutes or 0)))
    bucket_tz = timezone(timedelta(minutes=clamped_tz))

    # Pass 1: stream lightweight scalar tuples across the ENTIRE [since, now] window
    # so buckets never silently drop data and trend samples downsample evenly over the whole range.
    bucket_consumed: dict[datetime, float] = defaultdict(float)
    bucket_rate_sum: dict[datetime, float] = defaultdict(float)
    bucket_count: dict[datetime, int] = defaultdict(int)
    bucket_end_balance: dict[datetime, Optional[float]] = {}
    all_ids: list[int] = []

    scalar_rows = session.exec(
        select(
            ComputeUnitSample.id,
            ComputeUnitSample.ts,
            ComputeUnitSample.consumed_cu,
            ComputeUnitSample.consumption_rate_hourly,
            ComputeUnitSample.balance,
        )
        .where(
            ComputeUnitSample.provider_mode == target_mode,
            ComputeUnitSample.ts >= since,
        )
        .order_by(ComputeUnitSample.ts.asc(), ComputeUnitSample.id.asc())
    )
    for row_id, row_ts, row_consumed, row_rate, row_bal in scalar_rows:
        if row_id is not None:
            all_ids.append(int(row_id))
        dt_utc = _as_utc(row_ts) or utcnow()
        local_dt = dt_utc.astimezone(bucket_tz)
        if by_day:
            local_bkey = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            local_bkey = local_dt.replace(minute=0, second=0, microsecond=0)
        bucket_consumed[local_bkey] += max(0.0, float(row_consumed or 0.0))
        bucket_rate_sum[local_bkey] += float(row_rate or 0.0)
        bucket_count[local_bkey] += 1
        if row_bal is not None:
            bucket_end_balance[local_bkey] = round(float(row_bal), 4)
        elif local_bkey not in bucket_end_balance:
            bucket_end_balance[local_bkey] = None

    buckets: list[ComputeUnitBucketOut] = []
    for local_bkey in sorted(bucket_count.keys()):
        cnt = bucket_count[local_bkey]
        label = local_bkey.strftime("%m-%d") if by_day else local_bkey.strftime("%H:00")
        buckets.append(
            ComputeUnitBucketOut(
                bucket_start=local_bkey.astimezone(timezone.utc),
                label=label,
                consumed_cu=round(bucket_consumed[local_bkey], 4),
                avg_rate_hourly=round(bucket_rate_sum[local_bkey] / cnt, 4) if cnt > 0 else 0.0,
                end_balance=bucket_end_balance.get(local_bkey),
                sample_count=cnt,
            )
        )

    # Pass 2: select evenly spaced sample IDs covering [since, now] (always including first & last)
    n = len(all_ids)
    if n == 0:
        selected_ids: list[int] = []
    elif n <= limit:
        selected_ids = all_ids
    elif limit <= 1:
        selected_ids = [all_ids[-1]]
    else:
        seen_idx: set[int] = set()
        selected_ids = []
        for i in range(limit):
            idx = round(i * (n - 1) / (limit - 1))
            if idx not in seen_idx:
                seen_idx.add(idx)
                selected_ids.append(all_ids[idx])

    rows: list[ComputeUnitSample] = []
    if selected_ids:
        # Chunk IN queries to stay well below SQLite's bind parameter limit
        row_by_id: dict[int, ComputeUnitSample] = {}
        chunk_size = 500
        for start in range(0, len(selected_ids), chunk_size):
            chunk = selected_ids[start : start + chunk_size]
            fetched = session.exec(
                select(ComputeUnitSample).where(ComputeUnitSample.id.in_(chunk))  # type: ignore[union-attr]
            ).all()
            for r in fetched:
                if r.id is not None:
                    row_by_id[int(r.id)] = r
        rows = [row_by_id[sid] for sid in selected_ids if sid in row_by_id]

    samples = [
        ComputeUnitSampleOut(
            ts=r.ts,
            source=r.source if r.source in ("live_api", "estimated", "mock") else "estimated",  # type: ignore[arg-type]
            balance=r.balance,
            consumption_rate_hourly=r.consumption_rate_hourly,
            estimated_rate_hourly=r.estimated_rate_hourly,
            active_assignments=r.active_assignments,
            consumed_cu=r.consumed_cu,
            free_quota_remaining=r.free_quota_remaining,
            api_error=sanitize_ccu_api_error(r.api_error),
        )
        for r in rows
    ]

    return ComputeUnitsHistoryOut(hours=hours, samples=samples, buckets=buckets)


def get_dashboard_compute_units_snapshot(session: Session, mode: str) -> dict[str, Any]:
    """Lightweight summary for GET /api/v1/dashboard/summary."""
    now = utcnow()
    cfg = get_or_create_compute_unit_config(session, mode)
    custom_rates = parse_custom_rates(cfg.custom_rates_json)
    latest = session.exec(
        select(ComputeUnitSample)
        .where(ComputeUnitSample.provider_mode == mode)
        .order_by(ComputeUnitSample.ts.desc(), ComputeUnitSample.id.desc())
    ).first()
    ready_rts = list(
        session.exec(
            select(RuntimeRecord).where(
                RuntimeRecord.provider_mode == mode,
                RuntimeRecord.status == "READY",
            )
        ).all()
    )
    est_rate = round(
        sum(
            lookup_spec_cu_rate(rt.variant, rt.accelerator, rt.shape, custom_rates)
            for rt in ready_rts
        ),
        4,
    )
    consumed_24h = _sum_consumed_since(session, mode, now - timedelta(hours=24))
    if latest is not None:
        balance = latest.balance
        rate = latest.consumption_rate_hourly if latest.source == "live_api" else est_rate
        source = latest.source
    else:
        balance = cfg.manual_balance_cu
        rate = est_rate
        source = "mock" if mode == "mock" else "estimated"

    rem_hours = round(balance / rate, 2) if balance is not None and rate > 0 else None
    return {
        "compute_units_balance": round(balance, 2) if balance is not None else None,
        "compute_units_rate_hourly": round(rate, 2),
        "compute_units_consumed_24h": round(consumed_24h, 2),
        "compute_units_estimated_remaining_hours": rem_hours,
        "compute_units_source": source,
    }


def get_runtime_usage_map(
    session: Session,
    runtimes: list[RuntimeRecord],
) -> dict[str, tuple[float, float]]:
    """Returns {runtime_id: (estimated_cu_per_hour, total_consumed_cu)} without N+1 queries."""
    if not runtimes:
        return {}
    modes = {rt.provider_mode for rt in runtimes}
    rates_by_mode: dict[str, dict[str, float]] = {}
    for m in modes:
        cfg = get_or_create_compute_unit_config(session, m)
        rates_by_mode[m] = parse_custom_rates(cfg.custom_rates_json)

    rt_ids = [rt.id for rt in runtimes]
    usage_rows = session.exec(
        select(RuntimeComputeUsage).where(RuntimeComputeUsage.runtime_id.in_(rt_ids))  # type: ignore[attr-defined]
    ).all()
    consumed_by_id = {u.runtime_id: round(u.total_consumed_cu, 4) for u in usage_rows}

    result: dict[str, tuple[float, float]] = {}
    for rt in runtimes:
        rate = (
            lookup_spec_cu_rate(
                rt.variant,
                rt.accelerator,
                rt.shape,
                rates_by_mode.get(rt.provider_mode),
            )
            if rt.status == "READY"
            else 0.0
        )
        result[rt.id] = (round(rate, 2), consumed_by_id.get(rt.id, 0.0))
    return result


async def run_compute_units_poll_pass() -> Optional[ComputeUnitSample]:
    """Background worker pass that respects per-mode poll_interval_seconds."""
    mode = registry.mode
    with Session(get_engine()) as session:
        cfg = get_or_create_compute_unit_config(session, mode)
        latest = session.exec(
            select(ComputeUnitSample)
            .where(ComputeUnitSample.provider_mode == mode)
            .order_by(ComputeUnitSample.ts.desc(), ComputeUnitSample.id.desc())
        ).first()
        if latest is not None:
            elapsed = (utcnow() - (_as_utc(latest.ts) or utcnow())).total_seconds()
            if elapsed < max(15, cfg.poll_interval_seconds):
                return None
        return await sample_compute_units(session, mode=mode, publish_event=True)
