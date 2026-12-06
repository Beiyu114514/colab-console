from datetime import timedelta
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlmodel import Session, delete, select

from app.core.config import get_settings
from app.core.crypto import get_vault, reset_vault
from app.core.db import get_engine, reset_engine
from app.core.security import login_rate_limiter
from app.models.entities import (
    AlertEvent,
    ComputeUnitConfig,
    ComputeUnitSample,
    OAuthAccount,
    RuntimeComputeUsage,
    RuntimeRecord,
    utcnow,
)
from app.providers.base import ColabAPIError
from app.providers.colab_control import LiveColabControlProvider, sanitize_upstream_error_text
from app.providers.registry import registry
from app.services.compute_units import (
    ensure_runtime_usage_ledger,
    get_or_create_compute_unit_config,
    parse_ccu_payload,
    sample_compute_units,
    sanitize_ccu_api_error,
    seed_mock_compute_units_if_empty,
    settle_runtime_usage,
)


@pytest.fixture()
def app_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    mock_root = tmp_path / "mock_fs"
    db_file = data_dir / "test.db"

    monkeypatch.setenv("COLAB_CONSOLE_MODE", "mock")
    monkeypatch.setenv("ALLOW_MOCK_LOCAL_EXEC", "false")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MOCK_ROOT_DIR", str(mock_root))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-csecret")
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "")
    monkeypatch.setenv("MONITOR_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("COMPUTE_UNIT_POLL_INTERVAL_SECONDS", "60")

    get_settings.cache_clear()
    reset_vault()
    reset_engine()
    login_rate_limiter.clear_all()
    registry._mode = "mock"
    registry.mock_control._runtimes.clear()
    registry.mock_control._operations.clear()
    registry.mock_control.reset_ccu_state(500.0)

    from app.main import create_app

    app = create_app()
    yield app

    registry._mode = "mock"
    reset_engine()
    reset_vault()
    login_rate_limiter.clear_all()
    get_settings.cache_clear()


@pytest.fixture()
def client(app_factory):
    with TestClient(app_factory) as tc:
        res = tc.post(
            "/api/v1/users/auth/setup",
            json={
                "username": "ccuadmin",
                "display_name": "CCU Admin",
                "password": "AdminPassword123!",
            },
        )
        assert res.status_code == 200
        yield tc


def test_compute_units_mock_seeded_overview_history_and_dashboard_summary(client: TestClient):
    ov_res = client.get("/api/v1/compute-units/overview")
    assert ov_res.status_code == 200
    ov = ov_res.json()

    assert ov["mode"] == "mock"
    assert ov["source"] == "mock"
    assert ov["balance"] is not None
    assert 480.0 <= ov["balance"] <= 500.0
    assert ov["consumption_rate_hourly"] == pytest.approx(1.76, rel=0.05)
    assert ov["active_assignments"] == 1
    assert ov["consumed_24h"] > 0
    assert ov["estimated_remaining_hours"] is not None and ov["estimated_remaining_hours"] > 200
    assert ov["daily_budget_cu"] == 50.0
    assert ov["monthly_budget_cu"] == 500.0
    assert ov["daily_budget_used_pct"] is not None and ov["daily_budget_used_pct"] > 0
    assert len(ov["runtime_breakdown"]) == 1
    assert ov["runtime_breakdown"][0]["accelerator"] == "T4"
    assert ov["runtime_breakdown"][0]["status"] == "READY"
    assert ov["runtime_breakdown"][0]["total_consumed_cu"] > 0
    assert len(ov["rate_catalog"]) >= 8
    t4_rate = next(
        r for r in ov["rate_catalog"] if r["accelerator"] == "T4" and r["shape"] == "SHAPE_STANDARD"
    )
    assert t4_rate["default_cu_per_hour"] == pytest.approx(1.76)
    assert t4_rate["eligible"] is True

    # Default low-balance alert rule should be seeded and not yet triggered
    rules = client.get("/api/v1/alerts/rules").json()
    assert any(r["rule_type"] == "CCU_BALANCE_LOW" for r in rules)
    events = client.get("/api/v1/alerts/events").json()
    assert not any(e["rule_type"].startswith("CCU_") for e in events)

    # History (24h -> hourly buckets, 168h -> daily buckets)
    h24 = client.get("/api/v1/compute-units/history?hours=24").json()
    assert h24["hours"] == 24
    assert len(h24["samples"]) >= 12
    assert len(h24["buckets"]) >= 1
    assert all(":" in b["label"] for b in h24["buckets"])

    h7d = client.get("/api/v1/compute-units/history?hours=168").json()
    assert h7d["hours"] == 168
    assert len(h7d["buckets"]) >= 1
    assert all("-" in b["label"] for b in h7d["buckets"])

    # Enriched dashboard summary, specs, and runtimes
    summary = client.get("/api/v1/dashboard/summary").json()
    assert summary["compute_units_balance"] is not None
    assert summary["compute_units_rate_hourly"] == pytest.approx(1.76, rel=0.05)
    assert summary["compute_units_consumed_24h"] > 0
    assert summary["compute_units_source"] == "mock"

    specs = client.get("/api/v1/specs").json()
    a100_spec = next(s for s in specs if s["accelerator"] == "A100")
    assert a100_spec["estimated_cu_per_hour"] == pytest.approx(11.77)

    rts = client.get("/api/v1/runtimes").json()
    assert rts[0]["estimated_cu_per_hour"] == pytest.approx(1.76)
    assert rts[0]["consumed_cu"] > 0


def test_compute_units_runtime_lifecycle_burn_rate_and_settlement(client: TestClient):
    before = client.get("/api/v1/compute-units/overview").json()
    base_rate = before["consumption_rate_hourly"]

    # Provision an A100 runtime -> burn rate jumps immediately by ~11.77 CU/h
    created = client.post(
        "/api/v1/runtimes?wait=true",
        json={
            "display_name": "a100-training-node",
            "variant": "VARIANT_GPU",
            "accelerator": "A100",
            "shape": "SHAPE_HIGHMEM",
        },
    )
    assert created.status_code == 200
    a100_id = created.json()["id"]

    mid = client.get("/api/v1/compute-units/overview").json()
    assert mid["consumption_rate_hourly"] == pytest.approx(base_rate + 11.77, rel=0.05)
    assert mid["active_assignments"] == 2
    a100_row = next(r for r in mid["runtime_breakdown"] if r["runtime_id"] == a100_id)
    assert a100_row["status"] == "READY"
    assert a100_row["estimated_rate_hourly"] == pytest.approx(11.77)

    # Delete A100 runtime -> burn rate returns to base_rate and historical ledger is preserved
    assert client.delete(f"/api/v1/runtimes/{a100_id}").status_code == 200

    after = client.get("/api/v1/compute-units/overview").json()
    assert after["consumption_rate_hourly"] == pytest.approx(base_rate, rel=0.05)
    assert after["active_assignments"] == 1
    a100_after = next(r for r in after["runtime_breakdown"] if r["runtime_id"] == a100_id)
    assert a100_after["status"] == "DELETED"
    assert a100_after["estimated_rate_hourly"] == 0.0
    assert a100_after["ended_at"] is not None


def test_compute_units_rbac_enforcement(client: TestClient, app_factory):
    # Unauthenticated blocked
    with TestClient(app_factory) as anon:
        assert anon.get("/api/v1/compute-units/overview").status_code == 401
        assert anon.get("/api/v1/compute-units/history").status_code == 401
        assert anon.get("/api/v1/compute-units/config").status_code == 401
        assert anon.post("/api/v1/compute-units/sample").status_code == 401
        assert anon.patch("/api/v1/compute-units/config", json={"poll_interval_seconds": 30}).status_code == 401

    # Create viewer and operator
    assert (
        client.post(
            "/api/v1/users",
            json={
                "username": "ccu_viewer",
                "display_name": "Viewer",
                "password": "ViewerPassword123!",
                "role": "viewer",
                "is_active": True,
            },
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/users",
            json={
                "username": "ccu_operator",
                "display_name": "Operator",
                "password": "OperatorPassword123!",
                "role": "operator",
                "is_active": True,
            },
        ).status_code
        == 200
    )

    with TestClient(app_factory) as viewer_tc:
        assert (
            viewer_tc.post(
                "/api/v1/users/auth/login",
                json={"username": "ccu_viewer", "password": "ViewerPassword123!"},
            ).status_code
            == 200
        )
        assert viewer_tc.get("/api/v1/compute-units/overview").status_code == 200
        assert viewer_tc.get("/api/v1/compute-units/history").status_code == 200
        assert viewer_tc.get("/api/v1/compute-units/config").status_code == 200
        assert viewer_tc.post("/api/v1/compute-units/sample").status_code == 403
        assert (
            viewer_tc.patch("/api/v1/compute-units/config", json={"poll_interval_seconds": 30}).status_code
            == 403
        )

    with TestClient(app_factory) as op_tc:
        assert (
            op_tc.post(
                "/api/v1/users/auth/login",
                json={"username": "ccu_operator", "password": "OperatorPassword123!"},
            ).status_code
            == 200
        )
        assert op_tc.post("/api/v1/compute-units/sample").status_code == 200
        assert (
            op_tc.patch("/api/v1/compute-units/config", json={"poll_interval_seconds": 30}).status_code
            == 403
        )


def test_compute_units_config_budgets_calibration_and_validation(client: TestClient):
    # Validation rejections
    assert client.patch("/api/v1/compute-units/config", json={"poll_interval_seconds": 5}).status_code == 422
    assert client.patch("/api/v1/compute-units/config", json={"daily_budget_cu": -1}).status_code == 422
    assert client.patch("/api/v1/compute-units/config", json={"daily_budget_cu": 0}).status_code == 422
    assert client.patch("/api/v1/compute-units/config", json={"monthly_budget_cu": 0}).status_code == 422
    assert client.patch("/api/v1/compute-units/config", json={"unit_price_usd": 0}).status_code == 422
    assert (
        client.patch(
            "/api/v1/compute-units/config",
            json={"custom_rates": {"VARIANT_GPU:T4:SHAPE_STANDARD": -2.0}},
        ).status_code
        == 422
    )

    # Valid update with custom hardware rate & budgets
    res = client.patch(
        "/api/v1/compute-units/config",
        json={
            "poll_interval_seconds": 30,
            "daily_budget_cu": 25.0,
            "monthly_budget_cu": 250.0,
            "unit_price_usd": 0.12,
            "manual_balance_cu": 120.0,
            "custom_rates": {"VARIANT_GPU:T4:SHAPE_STANDARD": 2.5},
        },
    )
    assert res.status_code == 200
    cfg = res.json()
    assert cfg["poll_interval_seconds"] == 30
    assert cfg["daily_budget_cu"] == 25.0
    assert cfg["monthly_budget_cu"] == 250.0
    assert cfg["unit_price_usd"] == pytest.approx(0.12)
    assert cfg["custom_rates"]["VARIANT_GPU:T4:SHAPE_STANDARD"] == pytest.approx(2.5)

    ov = client.get("/api/v1/compute-units/overview").json()
    assert ov["balance"] == pytest.approx(120.0, abs=0.05)
    assert ov["consumption_rate_hourly"] == pytest.approx(2.5, rel=0.05)
    t4_rate = next(
        r for r in ov["rate_catalog"] if r["rate_key"] == "VARIANT_GPU:T4:SHAPE_STANDARD"
    )
    assert t4_rate["effective_cu_per_hour"] == pytest.approx(2.5)
    assert t4_rate["is_overridden"] is True

    # Clearing budgets via explicit null
    cleared = client.patch(
        "/api/v1/compute-units/config",
        json={"daily_budget_cu": None, "monthly_budget_cu": None},
    )
    assert cleared.status_code == 200
    assert cleared.json()["daily_budget_cu"] is None
    assert cleared.json()["monthly_budget_cu"] is None


def test_compute_units_alert_rules_trigger_and_cooldown(client: TestClient):
    # 1) Create burn-rate and daily-usage alert rules
    r_rate = client.post(
        "/api/v1/alerts/rules",
        json={
            "name": "高消耗速率告警",
            "rule_type": "CCU_BURN_RATE_HIGH",
            "threshold": 10.0,
            "webhook_url": "",
            "enabled": True,
        },
    )
    assert r_rate.status_code == 200

    r_daily = client.post(
        "/api/v1/alerts/rules",
        json={
            "name": "24h 累计用量告警",
            "rule_type": "CCU_DAILY_USAGE_HIGH",
            "threshold": 5.0,
            "webhook_url": "",
            "enabled": True,
        },
    )
    assert r_daily.status_code == 200

    # 2) Calibrate balance down to 12.0 CU -> triggers seeded CCU_BALANCE_LOW (<= 20)
    #    AND must NOT record a fake 477 CU consumption spike!
    ov_before = client.get("/api/v1/compute-units/overview").json()
    consumed_before = ov_before["consumed_24h"]

    cal = client.patch("/api/v1/compute-units/config", json={"manual_balance_cu": 12.0})
    assert cal.status_code == 200

    ov_after = client.get("/api/v1/compute-units/overview").json()
    assert ov_after["balance"] == pytest.approx(12.0, abs=0.05)
    assert ov_after["consumed_24h"] - consumed_before < 0.5

    events = client.get("/api/v1/alerts/events?limit=50").json()
    rule_types = [e["rule_type"] for e in events]
    assert "CCU_BALANCE_LOW" in rule_types
    assert "CCU_DAILY_USAGE_HIGH" in rule_types

    # 3) Spin up an A100 runtime -> burn rate > 10 CU/h triggers CCU_BURN_RATE_HIGH
    created = client.post(
        "/api/v1/runtimes?wait=true",
        json={
            "display_name": "a100-alert-test",
            "variant": "VARIANT_GPU",
            "accelerator": "A100",
            "shape": "SHAPE_HIGHMEM",
        },
    )
    assert created.status_code == 200

    events_after_a100 = client.get("/api/v1/alerts/events?limit=50").json()
    assert any(e["rule_type"] == "CCU_BURN_RATE_HIGH" for e in events_after_a100)
    count_before_resample = len(events_after_a100)

    # 4) Immediate re-sample must respect 15-minute cooldown and NOT duplicate events
    assert client.post("/api/v1/compute-units/sample").status_code == 200
    events_after_resample = client.get("/api/v1/alerts/events?limit=50").json()
    assert len(events_after_resample) == count_before_resample


@pytest.mark.asyncio
async def test_live_colab_provider_get_ccu_info_xssi_and_variants():
    calls = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert request.headers.get("authorization") == "Bearer live-tok"
        assert request.headers.get("x-colab-tunnel") is None
        if request.url.path == "/tun/m/ccu-info":
            assert request.url.params.get("authuser") == "0"
            # Google XSSI prefix + real-world schema with string remainingTokens
            body = (
                ")]}'\n"
                '{"currentBalance": 87.5, "consumptionRateHourly": 4.82, "assignmentsCount": 1, '
                '"eligibleGpus": ["T4", "L4"], "ineligibleGpus": ["H100"], '
                '"eligibleTpus": ["V2_8"], '
                '"freeCcuQuotaInfo": {"remainingTokens": "100", "nextRefillTimestampSec": 1800000000}}'
            )
            return httpx.Response(200, text=body)
        if request.url.path == "/alt-user-info":
            return httpx.Response(200, json={"paidComputeUnitsBalance": 42.25})
        if request.url.path == "/forbidden":
            return httpx.Response(403, text="Forbidden")
        if request.url.path == "/html-login":
            return httpx.Response(200, text="<html>Sign in</html>")
        return httpx.Response(404, text="Not Found")

    provider = LiveColabControlProvider(
        base_url="https://colab.mock.test",
        ccu_info_url="https://colab.mock.test/tun/m/ccu-info",
        transport=httpx.MockTransport(_handler),
    )
    try:
        raw = await provider.get_ccu_info("live-tok")
        parsed = parse_ccu_payload(raw)
        assert parsed["balance"] == pytest.approx(87.5)
        assert parsed["consumption_rate_hourly"] == pytest.approx(4.82)
        assert parsed["assignments_count"] == 1
        assert parsed["eligible_gpus"] == ["T4", "L4"]
        assert parsed["ineligible_gpus"] == ["H100"]
        assert parsed["free_quota_remaining"] == pytest.approx(100.0)
        assert parsed["free_quota_next_refill_at"] is not None

        provider._ccu_info_url = "https://colab.mock.test/alt-user-info"
        alt_parsed = parse_ccu_payload(await provider.get_ccu_info("live-tok"))
        assert alt_parsed["balance"] == pytest.approx(42.25)

        provider._ccu_info_url = "https://colab.mock.test/forbidden"
        with pytest.raises(ColabAPIError) as exc_403:
            await provider.get_ccu_info("live-tok")
        assert exc_403.value.status_code == 403
        assert exc_403.value.reason == "CCU_INFO_UNAVAILABLE"

        provider._ccu_info_url = "https://colab.mock.test/html-login"
        with pytest.raises(ColabAPIError) as exc_html:
            await provider.get_ccu_info("live-tok")
        assert exc_html.value.reason == "CCU_INVALID_RESPONSE"
    finally:
        await provider.aclose()


@pytest.mark.asyncio
async def test_live_mode_ccu_fallback_topup_and_mode_isolation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    # Switch to live mode and insert a live OAuth account + live L4 runtime
    assert client.post("/api/v1/auth/mode", json={"mode": "live"}).status_code == 200

    with Session(get_engine()) as session:
        vault = get_vault()
        session.add(
            OAuthAccount(
                email="live-user@example.com",
                display_name="Live User",
                subscription_tier="SUBSCRIPTION_TIER_PRO",
                mode="live",
                enc_access_token=vault.encrypt_str("live-access-tok"),
                enc_refresh_token=vault.encrypt_str("live-refresh-tok"),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        session.add(
            RuntimeRecord(
                resource_name="runtimes/live-l4-1",
                display_name="live-l4",
                provider_mode="live",
                variant="VARIANT_GPU",
                accelerator="L4",
                shape="SHAPE_STANDARD",
                status="READY",
            )
        )
        session.commit()

    # Mode isolation: mock samples must NOT appear in live overview/history
    ov_empty = client.get("/api/v1/compute-units/overview").json()
    assert ov_empty["mode"] == "live"
    assert ov_empty["consumed_24h"] == 0.0
    assert ov_empty["consumption_rate_hourly"] == pytest.approx(4.82)

    # 1) Live API succeeds -> source == "live_api"
    live_state = {"balance": 50.0, "fail": False}

    async def _fake_live_ccu(_access_token: str):
        if live_state["fail"]:
            raise ColabAPIError("HTTP 403 Forbidden", status_code=403, reason="CCU_INFO_UNAVAILABLE")
        return {
            "currentBalance": live_state["balance"],
            "consumptionRateHourly": 4.82,
            "assignmentsCount": 1,
            "eligibleGpus": ["T4", "L4"],
        }

    monkeypatch.setattr(registry.live_control, "get_ccu_info", _fake_live_ccu)

    first = client.post("/api/v1/compute-units/sample").json()
    assert first["source"] == "live_api"
    assert first["balance"] == pytest.approx(50.0)
    assert first["consumption_rate_hourly"] == pytest.approx(4.82)
    assert first["api_error"] == ""

    # 2) Top-up detected (balance increases 50 -> 150) -> consumed_cu must be >= 0 (never negative)
    live_state["balance"] = 150.0
    second = client.post("/api/v1/compute-units/sample").json()
    assert second["balance"] == pytest.approx(150.0)
    with Session(get_engine()) as session:
        samples = session.exec(
            select(ComputeUnitSample)
            .where(ComputeUnitSample.provider_mode == "live")
            .order_by(ComputeUnitSample.id.asc())
        ).all()
        assert len(samples) == 2
        assert samples[-1].consumed_cu >= 0.0

    # 3) Upstream CCU endpoint fails -> graceful fallback to "estimated" + manual calibration
    live_state["fail"] = True
    fallback = client.post("/api/v1/compute-units/sample").json()
    assert fallback["source"] == "estimated"
    assert "403" in fallback["api_error"]
    assert fallback["consumption_rate_hourly"] == pytest.approx(4.82)

    # Calibrating manual balance in fallback mode provides estimated balance & runway
    assert client.patch("/api/v1/compute-units/config", json={"manual_balance_cu": 80.0}).status_code == 200
    calibrated = client.get("/api/v1/compute-units/overview").json()
    assert calibrated["source"] == "estimated"
    assert calibrated["balance"] == pytest.approx(80.0, abs=0.05)
    assert calibrated["estimated_remaining_hours"] is not None
    assert calibrated["estimated_remaining_hours"] == pytest.approx(80.0 / 4.82, rel=0.05)

    # Verify sample_compute_units directly with session cleans up without error
    with Session(get_engine()) as session:
        s = await sample_compute_units(session, mode="live", publish_event=False)
        assert s.provider_mode == "live"
        assert s.source == "estimated"


def test_compute_units_history_full_aggregation_downsampling_and_tz(client: TestClient):
    from datetime import datetime, timezone

    # Insert 240 hourly samples spanning 10 days in live mode (completely isolated from mock seed)
    assert client.post("/api/v1/auth/mode", json={"mode": "live"}).status_code == 200
    now = utcnow()
    base_ts = now - timedelta(hours=239)
    with Session(get_engine()) as session:
        for i in range(240):
            session.add(
                ComputeUnitSample(
                    ts=base_ts + timedelta(hours=i),
                    provider_mode="live",
                    source="live_api",
                    balance=round(500.0 - i * 0.5, 4),
                    consumption_rate_hourly=0.5,
                    estimated_rate_hourly=0.5,
                    active_assignments=1,
                    consumed_cu=0.5,
                )
            )
        session.commit()

    # Request 10-day history with a tight limit=30: buckets must still aggregate ALL 240 samples (= 120.0 CU)
    res = client.get("/api/v1/compute-units/history?hours=240&limit=30")
    assert res.status_code == 200
    data = res.json()
    assert len(data["samples"]) == 30
    total_bucket_cu = sum(b["consumed_cu"] for b in data["buckets"])
    assert total_bucket_cu == pytest.approx(120.0, abs=0.01)
    assert sum(b["sample_count"] for b in data["buckets"]) == 240
    # Downsampled samples must span the full ~10-day range (first sample near base_ts, last near now)
    first_ts = datetime.fromisoformat(data["samples"][0]["ts"].replace("Z", "+00:00"))
    last_ts = datetime.fromisoformat(data["samples"][-1]["ts"].replace("Z", "+00:00"))
    assert (last_ts - first_ts).total_seconds() >= 230 * 3600

    # Timezone offset bucketing: a sample at 23:30 UTC falls on next day in UTC+8 (+480) vs same day in UTC-5 (-300)
    with Session(get_engine()) as session:
        session.exec(delete(ComputeUnitSample).where(ComputeUnitSample.provider_mode == "live"))
        boundary_utc = now.replace(hour=23, minute=30, second=0, microsecond=0) - timedelta(days=1)
        session.add(
            ComputeUnitSample(
                ts=boundary_utc,
                provider_mode="live",
                source="live_api",
                balance=100.0,
                consumption_rate_hourly=1.0,
                estimated_rate_hourly=1.0,
                active_assignments=1,
                consumed_cu=1.25,
            )
        )
        session.commit()

    h_plus8 = client.get("/api/v1/compute-units/history?hours=168&tz_offset_minutes=480").json()
    h_minus5 = client.get("/api/v1/compute-units/history?hours=168&tz_offset_minutes=-300").json()
    expected_plus8 = (boundary_utc + timedelta(hours=8)).strftime("%m-%d")
    expected_minus5 = (boundary_utc - timedelta(hours=5)).strftime("%m-%d")
    assert expected_plus8 != expected_minus5
    assert h_plus8["buckets"][0]["label"] == expected_plus8
    assert h_minus5["buckets"][0]["label"] == expected_minus5


def test_compute_units_attribution_no_double_count_and_no_retroactive_steal(client: TestClient):
    # Initial mock state has 1 T4 runtime (1.76 CU/h)
    ov0 = client.get("/api/v1/compute-units/overview").json()
    t4_id = ov0["runtime_breakdown"][0]["runtime_id"]
    t4_before_create = ov0["runtime_breakdown"][0]["total_consumed_cu"]

    # Backdate latest sample, T4 ledger, and mock provider tick by 10 minutes (600s -> T4 burns 1.76/6 = 0.2933 CU)
    ten_min_ago = utcnow() - timedelta(minutes=10)
    with Session(get_engine()) as session:
        for row in session.exec(
            select(ComputeUnitSample).where(ComputeUnitSample.provider_mode == "mock")
        ).all():
            row.ts = row.ts - timedelta(minutes=10)
            session.add(row)
        t4_usage = session.get(RuntimeComputeUsage, t4_id)
        assert t4_usage is not None
        t4_usage.last_accounted_at = ten_min_ago
        session.add(t4_usage)
        session.commit()
    registry.mock_control._ccu_last_tick_at = ten_min_ago

    # Provision an H100 (18.05 CU/h): H100 must NOT retroactively steal T4's 10-minute consumption!
    created = client.post(
        "/api/v1/runtimes?wait=true",
        json={
            "display_name": "h100-attribution-test",
            "variant": "VARIANT_GPU",
            "accelerator": "H100",
            "shape": "SHAPE_HIGHMEM",
        },
    )
    assert created.status_code == 200
    h100_id = created.json()["id"]

    ov1 = client.get("/api/v1/compute-units/overview").json()
    t4_after_create = next(r for r in ov1["runtime_breakdown"] if r["runtime_id"] == t4_id)
    h100_after_create = next(r for r in ov1["runtime_breakdown"] if r["runtime_id"] == h100_id)
    assert t4_after_create["total_consumed_cu"] - t4_before_create == pytest.approx(1.76 / 6.0, abs=0.05)
    assert h100_after_create["total_consumed_cu"] < 0.05

    # Now backdate both T4 & H100 by 10 minutes -> T4 burns ~0.293 CU, H100 burns ~3.008 CU
    t4_before_delete = t4_after_create["total_consumed_cu"]
    h100_before_delete = h100_after_create["total_consumed_cu"]
    ten_min_ago_2 = utcnow() - timedelta(minutes=10)
    with Session(get_engine()) as session:
        for row in session.exec(
            select(ComputeUnitSample).where(ComputeUnitSample.provider_mode == "mock")
        ).all():
            row.ts = row.ts - timedelta(minutes=10)
            session.add(row)
        for rid in (t4_id, h100_id):
            u = session.get(RuntimeComputeUsage, rid)
            assert u is not None
            u.last_accounted_at = ten_min_ago_2
            session.add(u)
        session.commit()
    registry.mock_control._ccu_last_tick_at = ten_min_ago_2

    # Delete H100: H100's ~3.008 CU must be charged to H100 and NEVER double-counted onto surviving T4!
    assert client.delete(f"/api/v1/runtimes/{h100_id}").status_code == 200
    ov2 = client.get("/api/v1/compute-units/overview").json()
    t4_after_delete = next(r for r in ov2["runtime_breakdown"] if r["runtime_id"] == t4_id)
    h100_after_delete = next(r for r in ov2["runtime_breakdown"] if r["runtime_id"] == h100_id)

    assert h100_after_delete["total_consumed_cu"] - h100_before_delete == pytest.approx(18.05 / 6.0, abs=0.1)
    assert t4_after_delete["total_consumed_cu"] - t4_before_delete == pytest.approx(1.76 / 6.0, abs=0.05)


def test_compute_units_unreachable_settlement_accrues_final_interval(client: TestClient):
    ov0 = client.get("/api/v1/compute-units/overview").json()
    t4_id = ov0["runtime_breakdown"][0]["runtime_id"]
    before_cu = ov0["runtime_breakdown"][0]["total_consumed_cu"]
    before_sec = ov0["runtime_breakdown"][0]["active_seconds"]

    ten_min_ago = utcnow() - timedelta(minutes=10)
    with Session(get_engine()) as session:
        rt = session.get(RuntimeRecord, t4_id)
        usage = session.get(RuntimeComputeUsage, t4_id)
        assert rt is not None and usage is not None
        usage.last_accounted_at = ten_min_ago
        session.add(usage)
        # Replicate token_refresher / sync_runtimes_from_provider mutating rt.status BEFORE settling
        rt.status = "UNREACHABLE"
        session.add(rt)
        session.commit()

        settled = settle_runtime_usage(session, rt, final_status="UNREACHABLE")
        assert settled is not None
        assert settled.status == "UNREACHABLE"
        assert settled.ended_at is not None
        assert settled.active_seconds - before_sec == pytest.approx(600.0, abs=5.0)
        assert settled.total_consumed_cu - before_cu == pytest.approx(1.76 / 6.0, abs=0.02)

    ov1 = client.get("/api/v1/compute-units/overview").json()
    assert ov1["active_assignments"] == 0
    assert ov1["consumption_rate_hourly"] == 0.0


@pytest.mark.asyncio
async def test_compute_units_live_calibration_and_unrelated_patch_safety(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    assert client.post("/api/v1/auth/mode", json={"mode": "live"}).status_code == 200
    with Session(get_engine()) as session:
        vault = get_vault()
        session.add(
            OAuthAccount(
                email="cal-test@example.com",
                display_name="Cal Test",
                subscription_tier="SUBSCRIPTION_TIER_PRO",
                mode="live",
                enc_access_token=vault.encrypt_str("tok"),
                enc_refresh_token=vault.encrypt_str("ref"),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        session.add(
            RuntimeRecord(
                resource_name="runtimes/live-h100-cal",
                display_name="live-h100",
                provider_mode="live",
                variant="VARIANT_GPU",
                accelerator="H100",
                shape="SHAPE_HIGHMEM",
                status="READY",
            )
        )
        # Previous sample was 10 minutes ago (would be ~3.01 CU of pre-calibration usage!)
        session.add(
            ComputeUnitSample(
                ts=utcnow() - timedelta(minutes=10),
                provider_mode="live",
                source="estimated",
                balance=None,
                consumption_rate_hourly=18.05,
                estimated_rate_hourly=18.05,
                active_assignments=1,
                consumed_cu=0.0,
            )
        )
        session.commit()

    async def _fail_ccu(_access_token: str):
        raise ColabAPIError("HTTP 403 Forbidden", status_code=403, reason="CCU_INFO_UNAVAILABLE")

    monkeypatch.setattr(registry.live_control, "get_ccu_info", _fail_ccu)

    # Calibrate to 80.0 CU -> must NOT subtract the 3.01 CU accrued BEFORE calibration!
    assert client.patch("/api/v1/compute-units/config", json={"manual_balance_cu": 80.0}).status_code == 200
    ov = client.get("/api/v1/compute-units/overview").json()
    assert ov["balance"] == pytest.approx(80.0, abs=0.02)

    # Simulate balance dropping to 65.0 over time, then updating daily_budget_cu WITHOUT manual_balance_cu
    with Session(get_engine()) as session:
        latest = session.exec(
            select(ComputeUnitSample)
            .where(ComputeUnitSample.provider_mode == "live")
            .order_by(ComputeUnitSample.ts.desc(), ComputeUnitSample.id.desc())
        ).first()
        assert latest is not None
        latest.balance = 65.0
        session.add(latest)
        session.commit()

    assert client.patch("/api/v1/compute-units/config", json={"daily_budget_cu": 100.0}).status_code == 200
    ov_after_budget = client.get("/api/v1/compute-units/overview").json()
    assert ov_after_budget["balance"] == pytest.approx(65.0, abs=0.02)


def test_compute_units_mock_restart_and_custom_rate_balance_sync(client: TestClient):
    # 1) Custom rate in mock mode must deduct balance at the custom rate (10.0 CU/h), not default 1.76 CU/h
    assert (
        client.patch(
            "/api/v1/compute-units/config",
            json={"custom_rates": {"VARIANT_GPU:T4:SHAPE_STANDARD": 10.0}},
        ).status_code
        == 200
    )
    ov_before = client.get("/api/v1/compute-units/overview").json()
    bal_before = ov_before["balance"]
    assert bal_before is not None

    six_min_ago = utcnow() - timedelta(minutes=6)
    with Session(get_engine()) as session:
        mock_samples = session.exec(
            select(ComputeUnitSample).where(ComputeUnitSample.provider_mode == "mock")
        ).all()
        assert mock_samples
        for row in mock_samples:
            row.ts = row.ts - timedelta(minutes=6)
            session.add(row)
        session.commit()
    registry.mock_control._ccu_last_tick_at = six_min_ago

    ov_after = client.post("/api/v1/compute-units/sample").json()
    # 6 minutes at 10.0 CU/h == 1.0 CU drop (vs 0.176 CU at default T4 rate)
    assert bal_before - ov_after["balance"] == pytest.approx(1.0, abs=0.05)
    assert registry.mock_control._ccu_balance == pytest.approx(ov_after["balance"], abs=0.01)

    # 2) Simulate backend restart resetting in-memory mock balance to 500.0 -> seed_mock_compute_units_if_empty restores DB balance
    expected_bal = ov_after["balance"]
    registry.mock_control.reset_ccu_state(500.0)
    with Session(get_engine()) as session:
        seed_mock_compute_units_if_empty(session)
    assert registry.mock_control._ccu_balance == pytest.approx(expected_bal, abs=0.01)


@pytest.mark.asyncio
async def test_compute_units_mock_alerts_skip_webhook_and_isolate_live_cooldown(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    from app.services import alert_service

    webhook_calls: list[tuple[str, str]] = []

    async def _fake_deliver(url: str, severity: str, rule_type: str, title: str, detail: str) -> bool:
        webhook_calls.append((rule_type, title))
        return True

    monkeypatch.setattr(alert_service, "_deliver_webhook", _fake_deliver)

    # Attach webhook URL to the seeded CCU_BALANCE_LOW rule
    rules = client.get("/api/v1/alerts/rules").json()
    low_rule = next(r for r in rules if r["rule_type"] == "CCU_BALANCE_LOW")
    assert (
        client.patch(
            f"/api/v1/alerts/rules/{low_rule['id']}",
            json={"enabled": True, "webhook_url": "https://example.com/hook"},
        ).status_code
        == 200
    )

    # Trigger low balance in mock mode -> creates [Sandbox] event, MUST NOT call external webhook
    assert client.patch("/api/v1/compute-units/config", json={"manual_balance_cu": 10.0}).status_code == 200
    events_mock = client.get("/api/v1/alerts/events?limit=20").json()
    mock_low_events = [e for e in events_mock if e["rule_type"] == "CCU_BALANCE_LOW"]
    assert len(mock_low_events) == 1
    assert mock_low_events[0]["title"].startswith("[Sandbox] ")
    assert len(webhook_calls) == 0

    # Switch to live mode immediately (within 15-min cooldown window)
    assert client.post("/api/v1/auth/mode", json={"mode": "live"}).status_code == 200
    # Live dashboard must NOT count [Sandbox] CCU alerts
    assert client.get("/api/v1/dashboard/summary").json()["active_alerts_24h"] == 0

    with Session(get_engine()) as session:
        vault = get_vault()
        session.add(
            OAuthAccount(
                email="alert-live@example.com",
                display_name="Alert Live",
                subscription_tier="SUBSCRIPTION_TIER_PRO",
                mode="live",
                enc_access_token=vault.encrypt_str("tok"),
                enc_refresh_token=vault.encrypt_str("ref"),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        session.commit()

    async def _live_low(_access_token: str):
        return {"currentBalance": 9.0, "consumptionRateHourly": 2.0, "assignmentsCount": 1}

    monkeypatch.setattr(registry.live_control, "get_ccu_info", _live_low)

    # Live low-balance alert must fire immediately (not suppressed by mock cooldown) AND deliver webhook
    assert client.post("/api/v1/compute-units/sample").status_code == 200
    assert len(webhook_calls) == 1
    assert webhook_calls[0][0] == "CCU_BALANCE_LOW"
    assert not webhook_calls[0][1].startswith("[Sandbox] ")
    assert client.get("/api/v1/dashboard/summary").json()["active_alerts_24h"] == 1


def test_compute_units_post_config_sample_failure_and_integrity_error_recovery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    from sqlalchemy.exc import IntegrityError
    from app.api.v1 import compute_units as ccu_api

    # 1) Failing post-config sample must not poison PATCH response session
    async def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated sample crash")

    monkeypatch.setattr(ccu_api, "sample_compute_units", _boom)
    res = client.patch("/api/v1/compute-units/config", json={"manual_balance_cu": 77.0})
    assert res.status_code == 200
    assert res.json()["manual_balance_cu"] == pytest.approx(77.0)

    # 2) Simulated IntegrityError race in get_or_create_compute_unit_config & ensure_runtime_usage_ledger
    with Session(get_engine()) as session:
        # Ensure live config row does not exist yet
        assert session.get(ComputeUnitConfig, "live") is None
        orig_commit = session.commit
        fired = {"cfg": False, "usage": False}

        def _racy_commit_cfg():
            if not fired["cfg"]:
                fired["cfg"] = True
                # Concurrent transaction inserts the same row first
                with Session(get_engine()) as other:
                    other.add(ComputeUnitConfig(mode="live"))
                    other.commit()
                raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
            return orig_commit()

        monkeypatch.setattr(session, "commit", _racy_commit_cfg)
        cfg = get_or_create_compute_unit_config(session, mode="live")
        assert cfg.mode == "live"

        # Now test ensure_runtime_usage_ledger race
        rt = RuntimeRecord(
            resource_name="runtimes/race-rt-1",
            display_name="race-rt",
            provider_mode="live",
            variant="VARIANT_GPU",
            accelerator="T4",
            shape="SHAPE_STANDARD",
            status="READY",
        )
        session.add(rt)
        orig_commit()
        session.refresh(rt)

        def _racy_commit_usage():
            if not fired["usage"]:
                fired["usage"] = True
                with Session(get_engine()) as other:
                    other.add(
                        RuntimeComputeUsage(
                            runtime_id=rt.id,
                            resource_name=rt.resource_name,
                            runtime_display_name=rt.display_name,
                            provider_mode="live",
                            variant=rt.variant,
                            accelerator=rt.accelerator,
                            shape=rt.shape,
                            status="READY",
                            estimated_rate_hourly=1.76,
                        )
                    )
                    other.commit()
                raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
            return orig_commit()

        monkeypatch.setattr(session, "commit", _racy_commit_usage)
        usage = ensure_runtime_usage_ledger(session, rt)
        assert usage.runtime_id == rt.id


@pytest.mark.asyncio
async def test_live_ccu_authuser_query_fallback_user_info_and_private_api_suppression():
    google_400_html = (
        "<!DOCTYPE html>\n<html lang=en>\n<meta charset=utf-8>\n"
        "<meta name=viewport content=\"initial-scale=1, minimum-scale=1, width=device-width\">\n"
        "<title>Error 400 (Bad Request)!!1</title>\n"
        "<style>*{margin:0;padding:0}</style>\n"
        "<p><b>400.</b> <ins>That's an error.</ins>"
    )
    seen_requests: list[tuple[str, dict[str, str], str | None]] = []
    mode = {"tun_ok": False, "user_info_mode": "ok"}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (
                request.url.path,
                dict(request.url.params),
                request.headers.get("x-colab-tunnel"),
            )
        )
        assert request.headers.get("authorization") == "Bearer live-tok"
        if request.url.path == "/tun/m/ccu-info":
            if mode["tun_ok"]:
                return httpx.Response(
                    200,
                    text=")]}'\n"
                    + json.dumps(
                        {
                            "currentBalance": 120.5,
                            "consumptionRateHourly": 1.25,
                            "assignmentsCount": 1,
                        }
                    ),
                )
            return httpx.Response(
                400,
                text=google_400_html,
                headers={"content-type": "text/html; charset=utf-8"},
            )
        if request.url.path == "/v1/user-info":
            if mode["user_info_mode"] == "ok":
                return httpx.Response(
                    200,
                    json={
                        "subscriptionTier": "SUBSCRIPTION_TIER_PRO",
                        "paidComputeUnitsBalance": 95.5,
                        "consumptionRateHourly": 2.4,
                        "assignmentsCount": 1,
                        "eligibleAccelerators": [
                            {"variant": "VARIANT_GPU", "models": ["T4", "L4", "A100"]},
                            {"variant": "VARIANT_TPU", "models": ["V5E1"]},
                        ],
                        "ineligibleAccelerators": [
                            {"variant": "VARIANT_GPU", "models": ["H100"]},
                            {"variant": "VARIANT_TPU", "models": None},
                        ],
                    },
                )
            if mode["user_info_mode"] == "service_disabled":
                return httpx.Response(
                    403,
                    json={
                        "error": {
                            "code": 403,
                            "message": (
                                "Colab Private API has not been used in project 338104998614 "
                                "before or it is disabled. Enable it by visiting "
                                "https://console.developers.google.com/apis/api/colab.pa.googleapis.com/overview?project=338104998614 "
                                "then retry."
                            ),
                            "status": "PERMISSION_DENIED",
                            "details": [
                                {
                                    "reason": "SERVICE_DISABLED",
                                    "metadata": {"service": "colab.pa.googleapis.com"},
                                }
                            ],
                        }
                    },
                )
            return httpx.Response(
                403,
                json={
                    "error": {
                        "code": 403,
                        "message": "Caller project is not allowed",
                        "status": "PERMISSION_DENIED",
                        "details": [{"reason": "USER_PROJECT_DENIED"}],
                    }
                },
            )
        return httpx.Response(404, text="Not Found")

    # Verify default config uses /tun/m/ccu-info?authuser=0 and disables private v1/user-info by default
    from app.core.config import Settings

    default_settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert default_settings.colab_ccu_info_url == "https://colab.research.google.com/tun/m/ccu-info?authuser=0"
    assert default_settings.colab_user_info_url == ""

    provider = LiveColabControlProvider(
        base_url="https://colab.mock.test",
        ccu_info_url="https://colab.mock.test/tun/m/ccu-info",
        user_info_url="https://colab.mock.test/v1/user-info",
        transport=httpx.MockTransport(_handler),
    )
    try:
        # 1) Primary /tun/m/ccu-info auto-appends authuser=0 without X-Colab-Tunnel;
        #    on failure, fallback /v1/user-info auto-appends get_ccu_consumption_info=true
        raw = await provider.get_ccu_info("live-tok")
        assert seen_requests == [
            ("/tun/m/ccu-info", {"authuser": "0"}, None),
            ("/v1/user-info", {"get_ccu_consumption_info": "true"}, None),
        ]
        parsed = parse_ccu_payload(raw)
        assert parsed["balance"] == pytest.approx(95.5)
        assert parsed["consumption_rate_hourly"] == pytest.approx(2.4)
        assert parsed["assignments_count"] == 1
        assert parsed["eligible_gpus"] == ["T4", "L4", "A100"]
        assert parsed["ineligible_gpus"] == ["H100"]
        assert parsed["eligible_tpus"] == ["V5E1"]
        assert parsed["ineligible_tpus"] == []

        # 2) Subsequent call promotes last-working /v1/user-info directly
        seen_requests.clear()
        await provider.get_ccu_info("live-tok")
        assert seen_requests == [
            ("/v1/user-info", {"get_ccu_consumption_info": "true"}, None),
        ]

        # 3) If both endpoints fail with generic 403, error is concise with zero raw HTML
        seen_requests.clear()
        mode["user_info_mode"] = "denied"
        with pytest.raises(ColabAPIError) as exc_both:
            await provider.get_ccu_info("live-tok")
        msg = exc_both.value.message
        assert "400" in msg
        assert "Bad Request" in msg
        assert "403" in msg
        assert "USER_PROJECT_DENIED" in msg
        assert "<html" not in msg.lower()
        assert "<!doctype" not in msg.lower()
        assert "<style" not in msg.lower()

        # 4) Colab Private API 403 SERVICE_DISABLED is sanitized cleanly (no truncated URL)
        #    and suppressed on subsequent fallback polls so we stop hammering unreachable Private API
        seen_requests.clear()
        mode["user_info_mode"] = "service_disabled"
        with pytest.raises(ColabAPIError) as exc_disabled:
            await provider.get_ccu_info("live-tok")
        disabled_msg = exc_disabled.value.message
        assert "SERVICE_DISABLED" in disabled_msg
        assert "Colab Private API" in disabled_msg
        assert "console.developers.google" not in disabled_msg
        assert len(seen_requests) == 2

        seen_requests.clear()
        with pytest.raises(ColabAPIError):
            await provider.get_ccu_info("live-tok")
        # Private API fallback was permanently suppressed; only /tun/m/ccu-info is probed now
        assert seen_requests == [
            ("/tun/m/ccu-info", {"authuser": "0"}, None),
        ]

        # 5) Explicit authuser query param in URL is preserved (not overwritten with 0)
        seen_requests.clear()
        mode["tun_ok"] = True
        provider._ccu_info_url = "https://colab.mock.test/tun/m/ccu-info?authuser=2"
        ok_raw = await provider.get_ccu_info("live-tok")
        assert seen_requests == [
            ("/tun/m/ccu-info", {"authuser": "2"}, None),
        ]
        assert parse_ccu_payload(ok_raw)["balance"] == pytest.approx(120.5)
    finally:
        await provider.aclose()


def test_legacy_persisted_html_api_error_sanitized_on_read(client: TestClient):
    legacy_html_err = (
        "Colab CCU endpoint returned HTTP 400: <!DOCTYPE html> <html lang=en> "
        "<meta charset=utf-8> <title>Error 400 (Bad Request)!!1</title> <style> *{"
    )
    cleaned = sanitize_ccu_api_error(legacy_html_err)
    assert cleaned == "Colab CCU 端点返回 HTTP 400 (Bad Request)"
    assert "<" not in cleaned
    assert sanitize_upstream_error_text(
        "<!DOCTYPE html><html><title>Error 401 (Unauthorized)!!1</title></html>",
        status_code=401,
        content_type="text/html",
    ) == "Unauthorized"

    assert client.post("/api/v1/auth/mode", json={"mode": "live"}).status_code == 200
    with Session(get_engine()) as session:
        session.add(
            ComputeUnitSample(
                provider_mode="live",
                source="estimated",
                balance=None,
                consumption_rate_hourly=0.0,
                estimated_rate_hourly=0.0,
                active_assignments=0,
                consumed_cu=0.0,
                api_error=legacy_html_err,
            )
        )
        session.commit()

    ov = client.get("/api/v1/compute-units/overview").json()
    assert ov["api_error"] == "Colab CCU 端点返回 HTTP 400 (Bad Request)"
    assert "<!DOCTYPE" not in ov["api_error"]

    hist = client.get("/api/v1/compute-units/history?hours=24").json()
    assert len(hist["samples"]) >= 1
    assert hist["samples"][-1]["api_error"] == "Colab CCU 端点返回 HTTP 400 (Bad Request)"
