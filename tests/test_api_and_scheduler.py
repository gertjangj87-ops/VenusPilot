"""Tests for FastAPI endpoints, EV debounce logic, /schedule widget, and Homey Local API client."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from venuspilot.api import create_app
from venuspilot.config import HomeyConfig, Settings
from venuspilot.homey import HomeyClient
from venuspilot.modbus import MarstekModbusDriver
from venuspilot.models import BatteryMode, PriceSlot
from venuspilot.scheduler import (
    VenusPilotEngine,
    compute_grid_avg_w_from_counters,
    extract_net_meter_kwh,
)
from venuspilot.storage import Storage


def _seed_engine(settings: Settings) -> VenusPilotEngine:
    storage = Storage(":memory:")
    now_utc = datetime.now(timezone.utc)
    # Recently balanced so EV/API tests run in normal non-balancing mode
    storage.set_state(
        "last_full_balance_at",
        value_text=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now_utc=now_utc,
    )
    driver = MarstekModbusDriver(settings.modbus, settings.battery)
    engine = VenusPilotEngine(settings, storage=storage, modbus=driver)
    # Seed peak-first prices so normal mode is DISCHARGE (and EV flips it to EV_PAUSE)
    now_q = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now_q = now_q.replace(minute=(now_q.minute // 15) * 15)
    engine._price_slots = [
        PriceSlot(
            start_utc=now_q + timedelta(minutes=15 * i),
            end_utc=now_q + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.35 if i < 8 else 0.05,
            buy_eur_kwh=settings.tariff.buy_price(0.35 if i < 8 else 0.05),
            sell_eur_kwh=settings.tariff.sell_price(0.35 if i < 8 else 0.05),
        )
        for i in range(16)
    ]
    engine._prices_fetched_at = datetime.now(timezone.utc)
    engine._pv_fetched_at = datetime.now(timezone.utc)
    engine._tomorrow_available = True
    return engine


@pytest.mark.asyncio
async def test_ev_debounce_blocks_immediately_and_delays_release() -> None:
    settings = Settings()
    settings.modbus.dry_run = True
    settings.planner.ev_release_debounce_s = 1  # Fast 1s debounce for unit test
    settings.planner.allow_grid_export_arbitrage = False

    engine = _seed_engine(settings)
    try:
        # Initial plan without EV -> DISCHARGE
        await engine.replan_and_apply()
        assert engine.active_mode == BatteryMode.DISCHARGE

        # charging=True -> immediate EV_PAUSE (<1s)
        res_on = await engine.handle_ev_event(charging=True, power_w=7400)
        assert res_on["ev_charging"] is True
        assert engine.active_mode == BatteryMode.EV_PAUSE

        # charging=False -> debounce pending, stays in EV_PAUSE initially
        res_off = await engine.handle_ev_event(charging=False)
        assert res_off["debounce_pending"] is True
        assert engine.ev_charging is True
        assert engine.active_mode == BatteryMode.EV_PAUSE

        # If charging=True arrives again before debounce completes, release is cancelled
        await asyncio.sleep(0.3)
        await engine.handle_ev_event(charging=True, power_w=7400)
        await asyncio.sleep(0.9)
        assert engine.ev_charging is True
        assert engine.active_mode == BatteryMode.EV_PAUSE

        # Now stop and let full debounce expire -> releases back to DISCHARGE
        await engine.handle_ev_event(charging=False)
        await asyncio.sleep(1.25)
        assert engine.ev_charging is False
        assert engine.active_mode == BatteryMode.DISCHARGE
    finally:
        await engine.stop()


def test_api_endpoints_auth_and_schedule_widget() -> None:
    settings = Settings()
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "supersecret"
    settings.planner.ev_release_debounce_s = 45

    engine = _seed_engine(settings)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    assert client.get("/health").status_code == 200
    status_body = client.get("/api/status").json()
    assert status_body["dry_run"] is True
    assert set(status_body["calibration"]["load_profile_w"].keys()) == {
        "night",
        "morning",
        "afternoon",
        "evening_peak",
        "late_evening",
    }
    assert status_body["calibration"]["base_load_w"] == status_body["calibration"]["load_profile_w"]["night"]
    assert client.get("/api/schedule").status_code == 200

    widget = client.get("/schedule")
    assert widget.status_code == 200
    assert "VenusPilot" in widget.text
    assert "/api/schedule" in widget.text

    # Mutating endpoint rejects missing/wrong secret
    assert client.post("/api/ev", json={"charging": True}).status_code == 401
    resp = client.post(
        "/api/ev",
        headers={"X-API-Key": "supersecret"},
        json={"charging": True, "power_w": 7400},
    )
    assert resp.status_code == 200
    assert resp.json()["ev_charging"] is True
    assert resp.json()["active_mode"] == "EV_PAUSE"

    engine.storage.close()


@pytest.mark.asyncio
async def test_homey_local_api_pushes_7_avd_fields_and_dedupes_alerts() -> None:
    cfg = HomeyConfig(
        base_url="http://192.168.1.10",
        api_key="homey-bearer-token",
        avd_device_id="avd-uuid-1",
        alert_webhook_event="venuspilot_alert",
        alert_cooldown_s=1800,
    )
    with respx.mock:
        put_route = respx.put(
            url__startswith="http://192.168.1.10/api/manager/devices/device/avd-uuid-1/capability/"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))
        alert_route = respx.get(
            "http://192.168.1.10/webhook",
            params__contains={"event": "venuspilot_alert"},
        ).mock(return_value=httpx.Response(200, json={"ok": True}))

        client = HomeyClient(cfg)
        ok = await client.push_avd_state(
            soc_pct=65.4,
            power_w=-420,
            mode_label="SHADOW: DISCHARGE",
            base_load_w=400.0,
            pv_factor=0.85,
            rte_pct=80.0,
            savings_today_eur=1.37,
        )
        assert ok is True
        assert put_route.call_count == 7
        assert put_route.calls[0].request.headers["Authorization"] == "Bearer homey-bearer-token"

        assert await client.send_alert("modbus_outage", "Down", now_mono=1000.0) is True
        # Second alert within cooldown is suppressed
        assert await client.send_alert("modbus_outage", "Still down", now_mono=1300.0) is False
        # Recovery bypasses cooldown
        assert await client.send_alert("modbus_outage", "Back up", bypass_cooldown=True, now_mono=1360.0) is True
        assert alert_route.call_count == 2
        # Homey Pro 2023+ /webhook sends event+tag query params without requiring Authorization header
        assert "Authorization" not in alert_route.calls[0].request.headers
        assert alert_route.calls[0].request.url.params["event"] == "venuspilot_alert"
        assert alert_route.calls[0].request.url.params["tag"] == "Down"

    # Verify AVD device_id and capability IDs with special chars are properly URL-encoded
    cfg_enc = HomeyConfig(
        base_url="http://192.168.1.10",
        api_key="tok",
        avd_device_id="avd/dev#1",
    )
    with respx.mock(assert_all_called=True) as mock_enc:
        enc_route = mock_enc.put(
            url__regex=r"http://192\.168\.1\.10/api/manager/devices/device/avd%2Fdev%231/capability/.*"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))
        enc_client = HomeyClient(cfg_enc)
        ok_enc = await enc_client.push_avd_state(
            soc_pct=50.0,
            power_w=0,
            mode_label="HOLD",
            base_load_w=400.0,
            pv_factor=0.85,
            rte_pct=80.0,
            savings_today_eur=0.0,
        )
        assert ok_enc is True
        assert enc_route.call_count == 7


@pytest.mark.asyncio
async def test_horizon_jump_logs_before_and_after_snapshot(caplog, monkeypatch) -> None:
    settings = Settings()
    settings.modbus.dry_run = True
    engine = _seed_engine(settings)

    async def _noop_refresh(*, force: bool = False) -> None:
        return None

    monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
    try:
        # 1. Initial plan before 13:05 CET (tomorrow_available=False, shorter horizon)
        engine._tomorrow_available = False
        await engine.replan_and_apply()

        # 2. Tomorrow's prices arrive -> horizon jumps and tomorrow_available flips True
        now_q = engine._price_slots[0].start_utc
        engine._price_slots = [
            PriceSlot(
                start_utc=now_q + timedelta(minutes=15 * i),
                end_utc=now_q + timedelta(minutes=15 * (i + 1)),
                spot_eur_kwh=0.10 if i < 40 else 0.35,
                buy_eur_kwh=settings.tariff.buy_price(0.10 if i < 40 else 0.35),
                sell_eur_kwh=settings.tariff.sell_price(0.10 if i < 40 else 0.35),
            )
            for i in range(112)
        ]
        engine._tomorrow_available = True

        with caplog.at_level("INFO", logger="venuspilot.scheduler"):
            await engine.replan_and_apply()

        jump_logs = [r.message for r in caplog.records if "HORIZON-JUMP SNAPSHOT" in r.message]
        assert len(jump_logs) == 1
        assert "BEFORE: horizon=16q" in jump_logs[0]
        assert "AFTER:  horizon=112q" in jump_logs[0]
        assert "v_end=" in jump_logs[0]
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_empty_epex_cache_falls_back_to_discharge_and_alerts(monkeypatch) -> None:
    """Item 4: Completely empty EPEX cache safely falls back to DISCHARGE + sends Homey alert."""
    settings = Settings()
    settings.modbus.dry_run = True
    settings.homey.base_url = "http://192.168.1.10"
    settings.homey.api_key = "token-1"
    settings.homey.alert_webhook_event = "venuspilot_alert"

    with respx.mock:
        alert_route = respx.get(
            "http://192.168.1.10/webhook"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))

        engine = _seed_engine(settings)
        engine.active_mode = BatteryMode.HOLD
        engine._price_slots = []  # Exhausted cache!

        async def _noop_refresh(*, force: bool = False) -> None:
            return None

        monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
        try:
            res = await engine.replan_and_apply()
            assert res is None
            assert engine.active_mode == BatteryMode.DISCHARGE
            assert alert_route.call_count == 1
        finally:
            await engine.stop()


@pytest.mark.asyncio
async def test_ev_pause_timeout_survives_restart_and_homey_poll_fallback(tmp_path, monkeypatch) -> None:
    """Item 6: Persistent 12h EV_PAUSE timeout survives restart; optional Homey EV poll releases stopped charger."""
    db_file = tmp_path / "ev_test.db"
    settings = Settings()
    settings.storage.db_path = str(db_file)
    settings.modbus.dry_run = True
    settings.planner.ev_max_pause_hours = 12.0
    settings.planner.ev_release_debounce_s = 0  # Immediate release for deterministic test
    settings.homey.base_url = "http://192.168.1.10"
    settings.homey.api_key = "token-1"
    settings.homey.alert_webhook_event = "venuspilot_alert"

    # Seed persistent DB with EV pause started 13 hours ago (simulating pre-restart state)
    t_now = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)
    t_old = t_now - timedelta(hours=13)
    st = Storage(db_file)
    st.set_state("ev_charging", value_num=1.0, now_utc=t_old)
    st.set_state("ev_charging_since", value_text=t_old.strftime("%Y-%m-%dT%H:%M:%SZ"), now_utc=t_old)
    st.close()

    with respx.mock:
        alert_route = respx.get(
            "http://192.168.1.10/webhook"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))

        # Construct brand-new engine from persisted DB (container restart)
        engine = VenusPilotEngine(settings)
        assert engine.ev_charging is True
        assert engine.ev_charging_since == t_old
        now_q = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        now_q = now_q.replace(minute=(now_q.minute // 15) * 15)
        engine._price_slots = [
            PriceSlot(
                start_utc=now_q + timedelta(minutes=15 * i),
                end_utc=now_q + timedelta(minutes=15 * (i + 1)),
                spot_eur_kwh=0.35,
                buy_eur_kwh=settings.tariff.buy_price(0.35),
                sell_eur_kwh=settings.tariff.sell_price(0.35),
            )
            for i in range(8)
        ]

        async def _noop_refresh(*, force: bool = False) -> None:
            return None

        monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
        try:
            released = await engine.check_ev_pause_safety(now_utc=t_now)
            assert released is True
            assert engine.ev_charging is False
            assert engine.ev_charging_since is None
            assert alert_route.call_count == 1
        finally:
            await engine.stop()

    # Part B: Optional Homey EV polling fallback detects stopped charger (< 500 W) and releases EV_PAUSE
    settings2 = Settings()
    settings2.modbus.dry_run = True
    settings2.planner.ev_release_debounce_s = 0
    settings2.homey.base_url = "http://192.168.1.10"
    settings2.homey.api_key = "token-1"
    settings2.homey.ev_device_id = "ev-charger-uuid"
    settings2.homey.ev_power_capability = "measure_power"
    settings2.homey.ev_active_threshold_w = 500.0

    with respx.mock:
        respx.get("http://192.168.1.10/api/manager/devices/device/ev-charger-uuid").mock(
            return_value=httpx.Response(200, json={"capabilitiesObj": {"measure_power": {"value": 12.0}}})
        )
        engine2 = _seed_engine(settings2)
        monkeypatch.setattr(engine2, "_refresh_external_forecasts", _noop_refresh)
        try:
            await engine2.handle_ev_event(charging=True, power_w=7400)
            assert engine2.ev_charging is True
            released2 = await engine2.check_ev_pause_safety(now_utc=datetime.now(timezone.utc))
            assert released2 is True
            assert engine2.ev_charging is False
        finally:
            await engine2.stop()


def test_dsmr_counter_delta_grid_avg_w_and_fallback() -> None:
    """Item 12: Exact grid_avg_w from DSMR kWh counter delta + fallback on missing/reset counters."""
    start_p1 = {
        "import_t1_kwh": 1000.000,
        "import_t2_kwh": 2000.000,
        "export_t1_kwh": 500.000,
        "export_t2_kwh": 500.000,
    }
    end_import = {**start_p1, "import_t1_kwh": 1000.250}  # +0.250 kWh in 15m -> +1000 W
    end_export = {**start_p1, "export_t2_kwh": 500.375}  # -0.375 kWh in 15m -> -1500 W

    s_kwh = extract_net_meter_kwh(start_p1)
    assert compute_grid_avg_w_from_counters(s_kwh, extract_net_meter_kwh(end_import), [950.0]) == 1000.0
    assert compute_grid_avg_w_from_counters(s_kwh, extract_net_meter_kwh(end_export), [-1400.0]) == -1500.0

    # Counter reset (|delta| > 10 kWh) -> falls back to 30s sample average
    reset_p1 = {"import_t1_kwh": 0.0, "import_t2_kwh": 0.0, "export_t1_kwh": 0.0, "export_t2_kwh": 0.0}
    assert compute_grid_avg_w_from_counters(s_kwh, extract_net_meter_kwh(reset_p1), [410.0, 430.0]) == 420.0
    # Missing counters -> falls back to sample average
    assert compute_grid_avg_w_from_counters(None, None, [300.0, 500.0]) == 400.0


@pytest.mark.asyncio
async def test_homey_power_invert_sign_only_inverts_pushed_value() -> None:
    """Item 17: `homey_power_invert_sign=True` flips AVD power sign without changing internal sign."""
    cfg = HomeyConfig(
        base_url="http://192.168.1.10",
        api_key="tok",
        avd_device_id="avd-1",
        homey_power_invert_sign=True,
    )
    with respx.mock:
        power_route = respx.put(
            "http://192.168.1.10/api/manager/devices/device/avd-1/capability/measure_power"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))
        respx.put(
            url__startswith="http://192.168.1.10/api/manager/devices/device/avd-1/capability/"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))

        client = HomeyClient(cfg)
        ok = await client.push_avd_state(
            soc_pct=60.0,
            power_w=-650,  # Internal: discharging 650 W
            mode_label="DISCHARGE",
            base_load_w=400.0,
            pv_factor=0.85,
            rte_pct=80.0,
            savings_today_eur=1.10,
        )
        assert ok is True
        assert power_route.call_count == 1
        assert power_route.calls[0].request.content == b'{"value":650}'


def test_dsmr_counter_delta_scales_by_actual_elapsed_seconds() -> None:
    """Audit 2.3: Partial 720s quarter uses 3_600_000 / elapsed_s (no -20% bias from *4000)."""
    # 0.200 kWh over 720 s (12 min = 0.2 h) is EXACTLY 1000 W (NOT 0.200 * 4000 = 800 W!)
    assert compute_grid_avg_w_from_counters(100.0, 100.200, [990.0], elapsed_s=720.0) == 1000.0
    # 0.250 kWh over 870 s -> 1034.5 W
    assert compute_grid_avg_w_from_counters(100.0, 100.250, [1000.0], elapsed_s=870.0) == pytest.approx(1034.5, abs=0.1)


def test_webhook_secret_fail_closed_in_live_mode_and_real_health_check() -> None:
    """Audit 5.2 & 5.4: Empty WEBHOOK_SECRET fails closed (503) in live mode; /health checks liveness."""
    settings = Settings()
    settings.modbus.dry_run = False
    settings.api.webhook_secret = ""
    engine = _seed_engine(settings)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    # Live mode with empty WEBHOOK_SECRET -> mutating endpoints MUST fail closed (503)
    assert client.post("/api/ev", json={"charging": True}).status_code == 503
    assert client.post("/api/override", json={"mode": "DISCHARGE", "duration_minutes": 30}).status_code == 503

    # Real /health: stale last_poll_at past startup grace -> HTTP 503!
    now = datetime.now(timezone.utc)
    engine._started_at = now - timedelta(minutes=10)
    engine.last_poll_at = now - timedelta(seconds=300)  # > 120s stale
    engine.last_plan_at = now - timedelta(seconds=60)
    resp_unhealthy = client.get("/health")
    assert resp_unhealthy.status_code == 503
    assert resp_unhealthy.json()["status"] == "unhealthy"

    # Fresh poll & plan -> HTTP 200!
    engine.last_poll_at = now - timedelta(seconds=10)
    resp_ok = client.get("/health")
    assert resp_ok.status_code == 200
    assert resp_ok.json()["status"] == "ok"
    engine.storage.close()


@pytest.mark.asyncio
async def test_override_warns_during_ev_and_persisted_ev_debounce_survives_restart(tmp_path, caplog, monkeypatch) -> None:
    """Audit 5.5: Override reports ev_charging_active + warns; persisted ev_release_at_utc survives restart."""
    db_file = tmp_path / "debounce.db"
    settings = Settings()
    settings.storage.db_path = str(db_file)
    settings.modbus.dry_run = True
    settings.planner.ev_release_debounce_s = 45

    engine = VenusPilotEngine(settings)
    now_q = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now_q = now_q.replace(minute=(now_q.minute // 15) * 15)
    engine._price_slots = [
        PriceSlot(
            start_utc=now_q + timedelta(minutes=15 * i),
            end_utc=now_q + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.35,
            buy_eur_kwh=settings.tariff.buy_price(0.35),
            sell_eur_kwh=settings.tariff.sell_price(0.35),
        )
        for i in range(8)
    ]

    async def _noop_refresh(*, force: bool = False) -> None:
        return None

    monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
    try:
        await engine.handle_ev_event(charging=True, power_w=7400)
        with caplog.at_level("WARNING", logger="venuspilot.scheduler"):
            ov = await engine.set_override(mode="DISCHARGE", duration_minutes=30)
        assert ov["ev_charging_active"] is True
        assert ov["active_mode"] == "DISCHARGE"
        assert any("EV_PAUSE" in r.message for r in caplog.records)

        # Stop EV -> persists ev_release_at_utc in SQLite, then simulate immediate container crash/restart
        await engine.set_override(mode="AUTO")
        await engine.handle_ev_event(charging=False)
        assert engine.ev_release_at_utc is not None
    finally:
        await engine.stop()

    # Boot fresh engine from same SQLite DB after 60s -> check_ev_pause_safety releases EV_PAUSE!
    engine2 = VenusPilotEngine(settings)
    engine2._price_slots = engine._price_slots
    monkeypatch.setattr(engine2, "_refresh_external_forecasts", _noop_refresh)
    try:
        assert engine2.ev_charging is True
        assert engine2.ev_release_at_utc is not None
        released = await engine2.check_ev_pause_safety(
            now_utc=datetime.now(timezone.utc) + timedelta(seconds=60)
        )
        assert released is True
        assert engine2.ev_charging is False
        assert engine2.ev_release_at_utc is None
    finally:
        await engine2.stop()


@pytest.mark.asyncio
async def test_background_task_crash_triggers_sigterm_callback(monkeypatch) -> None:
    """Audit 5.1: Unexpected task crash logs CRITICAL and signals SIGTERM for clean shutdown."""
    import signal

    signals_sent: list[int] = []
    monkeypatch.setattr("venuspilot.scheduler.os.kill", lambda _pid, sig: signals_sent.append(sig))

    settings = Settings()
    settings.modbus.dry_run = True
    engine = _seed_engine(settings)

    async def _boom() -> None:
        raise RuntimeError("simulated fatal loop crash")

    try:
        task = asyncio.create_task(_boom(), name="vp-test-boom")
        task.add_done_callback(engine._on_background_task_done)
        with pytest.raises(RuntimeError):
            await task
        await asyncio.sleep(0)  # Let done_callback run
        assert signals_sent == [signal.SIGTERM]
    finally:
        await engine.stop()


def test_quarter_accumulator_rejects_post_outage_meter_and_uses_monotonic_elapsed() -> None:
    """SIL-4 #8 & #9: Rejects closing meter >90s past quarter end or >960s elapsed; monotonic immune to NTP jump."""
    from venuspilot.scheduler import QuarterAccumulator

    st = Storage(":memory:")
    t0 = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    acc = QuarterAccumulator(slot_start=t0)
    acc.add(
        grid_w=500.0, pv_w=None, batt_ac_w=0.0, soc_pct=50.0, chg_kwh=10.0, dis_kwh=10.0,
        ev_charging=False, net_meter_kwh=100.0, sample_ts=t0 + timedelta(seconds=10), sample_mono=1000.0,
    )
    # Outage until 12:18:00 (+1.0 kWh across 1070s) -> MUST discard closing meter & use 500 W sample avg!
    acc.flush(
        st,
        final=True,
        closing_net_meter_kwh=101.0,
        closing_ts=t0 + timedelta(minutes=18),
        closing_mono=2070.0,
    )
    row = st.get_telemetry_range(t0, t0 + timedelta(minutes=15))[0]
    assert row["grid_avg_w"] == 500.0

    # Normal boundary with NTP wall-clock jump (+3600s), monotonic elapsed=870s -> exact counter math!
    t1 = datetime(2027, 1, 10, 12, 15, tzinfo=timezone.utc)
    acc2 = QuarterAccumulator(slot_start=t1)
    acc2.add(
        grid_w=900.0, pv_w=None, batt_ac_w=0.0, soc_pct=50.0, chg_kwh=10.0, dis_kwh=10.0,
        ev_charging=False, net_meter_kwh=101.0, sample_ts=t1 + timedelta(seconds=10), sample_mono=3000.0,
    )
    acc2.flush(
        st,
        final=True,
        closing_net_meter_kwh=101.250,  # +0.250 kWh over 870s monotonic -> 1034.5 W
        closing_ts=t1 + timedelta(minutes=15, seconds=5),
        closing_mono=3870.0,
    )
    row2 = st.get_telemetry_range(t1, t1 + timedelta(minutes=15))[0]
    assert row2["grid_avg_w"] == pytest.approx(1034.5, abs=0.1)
    st.close()


@pytest.mark.asyncio
async def test_ev_idle_poll_catches_missed_start_and_prevents_debounce_livelock(monkeypatch) -> None:
    """SIL-4 #15: Idle poll catches missed EV-start webhook; active release debounce is never pushed forward."""
    settings = Settings()
    settings.modbus.dry_run = True
    settings.planner.ev_release_debounce_s = 120
    settings.homey.base_url = "http://192.168.1.10"
    settings.homey.api_key = "tok"
    settings.homey.ev_device_id = "ev-uuid"
    settings.homey.ev_poll_interval_s = 60  # Shorter than debounce_s=120 -> would livelock without guard!
    settings.homey.ev_idle_poll_interval_s = 60

    async def _noop_refresh(*, force: bool = False) -> None:
        return None

    with respx.mock:
        ev_route = respx.get("http://192.168.1.10/api/manager/devices/device/ev-uuid").mock(
            side_effect=[
                httpx.Response(200, json={"capabilitiesObj": {"measure_power": {"value": 7400.0}}}),
                httpx.Response(200, json={"capabilitiesObj": {"measure_power": {"value": 0.0}}}),
                httpx.Response(200, json={"capabilitiesObj": {"measure_power": {"value": 0.0}}}),
            ]
        )
        engine = _seed_engine(settings)
        monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
        try:
            # 1. Missed EV-start webhook: ev_charging=False -> idle poll detects 7400 W -> engages EV_PAUSE!
            assert engine.ev_charging is False
            caught = await engine.check_ev_pause_safety(now_mono=1000.0)
            assert caught is True
            assert engine.ev_charging is True
            assert engine.active_mode == BatteryMode.EV_PAUSE

            # 2. Charger stops -> poll schedules release debounce (120s)
            sched = await engine.check_ev_pause_safety(now_mono=1070.0)
            assert sched is True
            first_deadline = engine.ev_release_at_utc
            assert first_deadline is not None

            # 3. 70s later (> ev_poll_interval_s=60s, < debounce=120s): MUST NOT push deadline forward!
            again = await engine.check_ev_pause_safety(now_mono=1140.0)
            assert again is False
            assert engine.ev_release_at_utc == first_deadline
            assert ev_route.call_count == 2  # Did not even re-poll while release debounce pending!
        finally:
            await engine.stop()


@pytest.mark.asyncio
async def test_watchdog_sigterm_on_stall_ignores_offline_marstek_and_minimizes_sqlite_writes(monkeypatch) -> None:
    """SIL-4 #16 & #17: Offline Marstek keeps poll_attempt alive (no SIGTERM); 5m stall sends SIGTERM; no 30s DB writes."""
    import signal

    signals_sent: list[int] = []
    monkeypatch.setattr("venuspilot.scheduler.os.kill", lambda _pid, sig: signals_sent.append(sig))

    settings = Settings()
    settings.modbus.dry_run = True
    engine = _seed_engine(settings)

    async def _offline_poll(*, now_utc=None, now_mono=None):
        raise ConnectionError("Marstek powered off")

    monkeypatch.setattr(engine.modbus, "poll", _offline_poll)
    try:
        # 1. Poll fails (Marstek offline) -> last_poll_attempt_at STILL updates, 0 mid-quarter telemetry rows written!
        await engine.poll_once()
        assert engine.last_poll_attempt_at is not None
        assert engine._last_poll_attempt_mono is not None
        assert engine.last_poll_success_at is None
        engine._started_mono = engine._last_poll_attempt_mono - 500.0
        engine._last_plan_at_mono = engine._last_poll_attempt_mono
        rows = engine.storage.get_telemetry_range(
            datetime.now(timezone.utc) - timedelta(hours=1),
            datetime.now(timezone.utc) + timedelta(hours=1),
        )
        assert rows == []  # No 30-second mid-quarter telemetry_15m writes!

        # Health stays OK & watchdog does NOT fire while loop attempts keep running
        ok, info = engine.health_check(now_mono=engine._last_poll_attempt_mono + 10.0)
        assert ok is True
        assert info["last_poll_success_utc"] is None
        assert engine.check_watchdog_stall(now_mono=engine._last_poll_attempt_mono + 10.0) is False

        # 2. Genuine loop stall (>120s without poll attempt) persisting >= 300s -> sends SIGTERM!
        # Use an exact integer monotonic anchor so `(t + 300.0) - t` never hits IEEE-754 ULP truncation on fresh VMs.
        t_stall_start = float(int(engine._last_poll_attempt_mono) + 131)
        assert engine.check_watchdog_stall(now_mono=t_stall_start) is False
        assert engine.check_watchdog_stall(now_mono=t_stall_start + 299.0) is False
        assert signals_sent == []
        assert engine.check_watchdog_stall(now_mono=t_stall_start + 300.0) is True
        assert signals_sent == [signal.SIGTERM]

        # 3. WAL checkpoint runs cleanly
        ckpt = engine.storage.wal_checkpoint_truncate()
        assert len(ckpt) == 3
    finally:
        await engine.stop()


def test_api_security_hardening_x_api_key_only_nan_409_conflict_zero_w_and_no_xss() -> None:
    """SIL-4 #19 & #20: Reject ?token=, reject NaN/EV_PAUSE, 409 on CHARGE+ev_block, reject 0W, zero innerHTML."""
    settings = Settings()
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "top-secret-key"
    settings.planner.ev_block_grid_charging = True

    engine = _seed_engine(settings)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    # 1. Query-param ?token= is REMOVED -> MUST return 401!
    assert client.post("/api/ev?token=top-secret-key", json={"charging": True}).status_code == 401

    # 2. NaN power_w MUST be rejected (422) so /api/status can never crash with 500!
    resp_nan = client.post(
        "/api/ev",
        headers={"X-API-Key": "top-secret-key", "Content-Type": "application/json"},
        content=b'{"charging": true, "power_w": NaN}',
    )
    assert resp_nan.status_code == 422
    assert client.get("/api/status").status_code == 200

    # 3. Engage EV charging via X-API-Key header
    assert client.post("/api/ev", headers={"X-API-Key": "top-secret-key"}, json={"charging": True}).status_code == 200

    # 4. Override EV_PAUSE rejected (422)
    assert client.post(
        "/api/override",
        headers={"X-API-Key": "top-secret-key"},
        json={"mode": "EV_PAUSE", "duration_minutes": 30},
    ).status_code == 422

    # 5. Override CHARGE with charge_power_w=0 MUST be rejected with HTTP 422 (contradictory; use HOLD!)
    assert client.post(
        "/api/override",
        headers={"X-API-Key": "top-secret-key"},
        json={"mode": "CHARGE", "duration_minutes": 30, "charge_power_w": 0},
    ).status_code == 422
    assert client.post(
        "/api/override",
        headers={"X-API-Key": "top-secret-key"},
        json={"mode": "CHARGE", "duration_minutes": 30, "charge_power_w": 0, "force": True},
    ).status_code == 422

    # 6. Override CHARGE while ev_block_grid_charging=True & ev_charging=True -> HTTP 409 Conflict!
    resp_409 = client.post(
        "/api/override",
        headers={"X-API-Key": "top-secret-key"},
        json={"mode": "CHARGE", "duration_minutes": 30, "charge_power_w": 400},
    )
    assert resp_409.status_code == 409

    # 7. With explicit force=True and charge_power_w=400 -> 200 AND writes 400 W to reg 42020; None -> 800 W!
    from venuspilot.modbus import REG_FORCE_CHARGE_W

    resp_force = client.post(
        "/api/override",
        headers={"X-API-Key": "top-secret-key"},
        json={"mode": "CHARGE", "duration_minutes": 30, "charge_power_w": 400, "force": True},
    )
    assert resp_force.status_code == 200
    assert engine.override is not None
    assert engine.override.charge_power_w == 400
    assert engine.modbus._last_verified_registers[REG_FORCE_CHARGE_W] == 400

    resp_default_w = client.post(
        "/api/override",
        headers={"X-API-Key": "top-secret-key"},
        json={"mode": "CHARGE", "duration_minutes": 30, "force": True},
    )
    assert resp_default_w.status_code == 200
    assert engine.override.charge_power_w == 800
    assert engine.modbus._last_verified_registers[REG_FORCE_CHARGE_W] == 800

    # 8. /schedule widget MUST NOT contain any innerHTML DOM-XSS sinks!
    widget_html = client.get("/schedule").text
    assert "innerHTML" not in widget_html
    engine.storage.close()


@pytest.mark.asyncio
async def test_engine_restores_active_mode_daily_markers_and_handles_linprog_failure(tmp_path, monkeypatch) -> None:
    """SIL-4 #3, #4, #6: Boot restores active_mode + daily markers; linprog error falls back safely to DISCHARGE."""
    db_file = tmp_path / "restore.db"
    st = Storage(db_file)
    st.set_state("active_mode", value_text="SHADOW:CHARGE")
    st.set_state("last_insights_day", value_text="2027-03-28")
    st.set_state("last_calibration_day", value_text="2027-03-28")
    st.close()

    settings = Settings()
    settings.storage.db_path = str(db_file)
    settings.modbus.dry_run = True
    settings.homey.base_url = "http://192.168.1.10"
    settings.homey.alert_webhook_event = "venuspilot_alert"

    engine = VenusPilotEngine(settings)
    assert engine.active_mode == BatteryMode.CHARGE
    assert engine._last_insights_day == "2027-03-28"
    assert engine._last_calibration_day == "2027-03-28"

    now_q = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now_q = now_q.replace(minute=(now_q.minute // 15) * 15)
    engine._price_slots = [
        PriceSlot(
            start_utc=now_q + timedelta(minutes=15 * i),
            end_utc=now_q + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.15,
            buy_eur_kwh=settings.tariff.buy_price(0.15),
            sell_eur_kwh=settings.tariff.sell_price(0.15),
        )
        for i in range(8)
    ]

    async def _noop_refresh(*, force: bool = False) -> None:
        return None

    def _boom_plan(**_kwargs):
        raise RuntimeError("HiGHS numerical failure")

    monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
    monkeypatch.setattr("venuspilot.scheduler.build_plan", _boom_plan)

    with respx.mock:
        alert_route = respx.get("http://192.168.1.10/webhook").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        try:
            res = await engine.replan_and_apply()
            assert res is None
            assert engine.active_mode == BatteryMode.DISCHARGE
            assert engine.last_plan_at is not None
            assert engine.last_plan_attempt_at is not None
            assert alert_route.call_count == 1
        finally:
            await engine.stop()


@pytest.mark.asyncio
async def test_replan_records_attempt_on_unexpected_sqlite_error_and_stop_awaits_ev_release(
    tmp_path, monkeypatch
) -> None:
    """Unexpected SQLite error in replan still updates last_plan_attempt_at (no watchdog crash-loop); stop() awaits debounce task."""
    import asyncio
    import sqlite3

    settings = Settings()
    settings.storage.db_path = str(tmp_path / "attempt.db")
    settings.modbus.dry_run = True
    settings.planner.ev_release_debounce_s = 60
    engine = VenusPilotEngine(settings)

    now_q = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now_q = now_q.replace(minute=(now_q.minute // 15) * 15)
    engine._price_slots = [
        PriceSlot(
            start_utc=now_q + timedelta(minutes=15 * i),
            end_utc=now_q + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.15,
            buy_eur_kwh=settings.tariff.buy_price(0.15),
            sell_eur_kwh=settings.tariff.sell_price(0.15),
        )
        for i in range(4)
    ]

    async def _noop_refresh(*, force: bool = False) -> None:
        return None

    def _boom_db(_cfg):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
    monkeypatch.setattr(engine.storage, "load_calibration", _boom_db)

    with pytest.raises(sqlite3.OperationalError):
        await engine.replan_and_apply()

    assert engine.last_plan_attempt_at is not None
    assert engine._last_plan_attempt_mono is not None
    # Watchdog/health MUST remain healthy (loop is alive, not stalled!)
    engine._started_mono = engine._last_plan_attempt_mono - 500.0
    engine._last_poll_attempt_mono = engine._last_plan_attempt_mono
    ok, info = engine.health_check(now_mono=engine._last_plan_attempt_mono + 10.0)
    assert ok is True
    assert info["last_plan_attempt_age_s"] == 10.0

    # Schedule a pending EV release debounce task and verify stop() cancels & awaits it cleanly
    engine.ev_charging = True
    engine._ev_release_task = asyncio.create_task(engine._debounced_ev_release(60.0))
    pending_task = engine._ev_release_task
    await engine.stop()
    assert pending_task.done()
    assert engine._ev_release_task is None


@pytest.mark.asyncio
async def test_ev_idle_poll_catches_homey_timeout_without_alert_spam(tmp_path) -> None:
    """180s EV-idle poll catches httpx.TimeoutException cleanly with zero Homey alerts."""
    settings = Settings()
    settings.storage.db_path = str(tmp_path / "ev_idle_timeout.db")
    settings.modbus.dry_run = True
    settings.homey.base_url = "http://192.168.1.10"
    settings.homey.api_key = "key"
    settings.homey.ev_device_id = "ev-charger-1"
    settings.homey.ev_idle_poll_interval_s = 180
    engine = VenusPilotEngine(settings)

    with respx.mock:
        ev_route = respx.get("http://192.168.1.10/api/manager/devices/device/ev-charger-1").mock(
            side_effect=httpx.ReadTimeout("Homey timed out")
        )
        alert_route = respx.get("http://192.168.1.10/webhook").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        try:
            changed = await engine.check_ev_pause_safety(now_mono=1000.0)
            assert changed is False
            assert engine.ev_charging is False
            assert ev_route.call_count == 1
            assert alert_route.call_count == 0
        finally:
            await engine.stop()


@pytest.mark.asyncio
async def test_epex_pv_sqlite_cache_boot_restore_corrupt_json_and_operational_counters(
    tmp_path, monkeypatch
) -> None:
    """Commit 3A & 3B: Boot restores >144 EPEX + PV cache (survives API outage), handles corrupt JSON, tracks counters."""
    from zoneinfo import ZoneInfo

    from venuspilot.models import PvForecastSlot

    db_file = tmp_path / "cache_test.db"
    tz = ZoneInfo("Europe/Amsterdam")
    now_utc = datetime.now(timezone.utc)
    local_today = now_utc.astimezone(tz).date()
    today_start_utc = datetime(
        local_today.year, local_today.month, local_today.day, 0, 0, tzinfo=tz
    ).astimezone(timezone.utc)

    # 1. Seed 10 yesterday slots (must be dropped on boot) + 192 today+tomorrow slots (> 144!) + PV forecast
    settings = Settings()
    settings.storage.db_path = str(db_file)
    settings.modbus.dry_run = True
    tariff = settings.tariff

    st = Storage(db_file)
    cached_prices = [
        PriceSlot(
            start_utc=today_start_utc - timedelta(minutes=15 * (10 - i)),
            end_utc=today_start_utc - timedelta(minutes=15 * (9 - i)),
            spot_eur_kwh=0.10,
            buy_eur_kwh=tariff.buy_price(0.10),
            sell_eur_kwh=tariff.sell_price(0.10),
        )
        for i in range(10)
    ] + [
        PriceSlot(
            start_utc=today_start_utc + timedelta(minutes=15 * i),
            end_utc=today_start_utc + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.05 if i % 96 < 48 else 0.35,
            buy_eur_kwh=tariff.buy_price(0.05 if i % 96 < 48 else 0.35),
            sell_eur_kwh=tariff.sell_price(0.05 if i % 96 < 48 else 0.35),
        )
        for i in range(192)
    ]
    cached_pv = {
        today_start_utc + timedelta(minutes=15 * i): PvForecastSlot(
            start_utc=today_start_utc + timedelta(minutes=15 * i), raw_w=500.0
        )
        for i in range(96)
    }
    st.save_cached_price_slots(cached_prices, now_utc=now_utc)
    st.save_cached_pv_forecast(cached_pv, now_utc=now_utc)
    st.close()

    # 2. Boot a fresh engine while BOTH EnergyZero & Open-Meteo fail -> keeps planning from SQLite cache!
    engine = VenusPilotEngine(settings)
    assert len(engine._price_slots) == 192  # Yesterday's 10 dropped; all 192 today+tomorrow kept (max_quarters=200)!
    assert engine._tomorrow_available is True
    assert len(engine._pv_forecast) == 96

    async def _fail_epex(*_args, **_kwargs):
        raise httpx.ConnectError("EnergyZero down")

    async def _fail_pv(*_args, **_kwargs):
        raise httpx.ConnectError("Open-Meteo down")

    monkeypatch.setattr("venuspilot.scheduler.fetch_epex_prices", _fail_epex)
    monkeypatch.setattr("venuspilot.scheduler.fetch_pv_forecast", _fail_pv)

    # Also exercise operational counters (Modbus write count, BMS glitch count, P1 stale seconds)
    engine.modbus._write_register_calls += 7
    engine.modbus.soc_filter.filter(50.0)
    engine.modbus.soc_filter.filter(0.0)  # Suppressed 0% BMS glitch (#1)
    await engine._track_p1_stale(100.0, now_utc=now_utc)
    await engine._track_p1_stale(130.0, now_utc=now_utc)  # +30s stale

    try:
        plan = await engine.replan_and_apply(force_fetch=True)
        assert plan is not None
        assert plan.horizon_quarters > 0
        today_key = local_today.strftime("%Y-%m-%d")
        await engine.run_daily_calibration(target_day=today_key)
        summary = engine.storage.get_daily_summary(today_key)
        assert summary is not None
        assert summary.modbus_writes == 7
        assert summary.bms_glitches == 1
        assert summary.p1_stale_seconds == 30
    finally:
        await engine.stop()

    # 3. Corrupt JSON & NaN in SQLite cache -> boot never crashes!
    st_bad = Storage(db_file)
    st_bad.set_state("cached_price_slots_json", value_text="{corrupt-json!!!")
    st_bad.set_state("cached_pv_forecast_json", value_text='[["2027-01-01T00:00:00Z", NaN]]')
    st_bad.close()

    engine_bad = VenusPilotEngine(settings)
    try:
        assert engine_bad._price_slots == []
        assert engine_bad._pv_forecast == {}
    finally:
        await engine_bad.stop()


def test_schedule_api_single_request_fields_status_and_xss_free_widget(tmp_path) -> None:
    """Commit 3C: /api/schedule carries all widget status fields in 1 request; schedule.html has zero innerHTML."""
    settings = Settings()
    settings.storage.db_path = str(tmp_path / "widget.db")
    settings.modbus.dry_run = True
    engine = _seed_engine(settings)
    engine.storage.set_state(
        "last_full_balance_at",
        value_text=(datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    engine.modbus._drift_circuit_open = True
    engine.ev_charging = True

    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    sched = client.get("/api/schedule").json()
    assert sched["dry_run"] is True
    assert sched["ev_charging"] is True
    assert sched["override_active"] is False
    assert sched["circuit_breaker_open"] is True
    assert set(sched["load_profile_w"].keys()) == {"night", "morning", "afternoon", "evening_peak", "late_evening"}
    assert sched["days_since_balance"] is not None and 4.9 <= sched["days_since_balance"] <= 5.1

    status = client.get("/api/status").json()
    assert status["circuit_breaker_open"] is True
    assert status["days_since_balance"] is not None and 4.9 <= status["days_since_balance"] <= 5.1

    html = client.get("/schedule").text
    assert "innerHTML" not in html
    assert "outerHTML" not in html
    assert "insertAdjacentHTML" not in html
    assert 'fetch("/api/schedule")' in html
    assert 'fetch("/api/status")' not in html
    assert "Modbus Circuit Breaker OPEN" in html
    assert "SHADOW MODE" in html
    assert "EV_PAUSE" in html
    assert "OVERRIDE" in html
    assert "createElementNS" in html
    engine.storage.close()


@pytest.mark.asyncio
async def test_boot_epex_cache_ignores_old_morning_gap_and_missing_pv_persists_null(
    tmp_path, monkeypatch
) -> None:
    """Commit 1 #6 & #7: 03:00-05:00 gap earlier today does NOT truncate 18:00..tomorrow cache; missing PV stores NULL."""
    from zoneinfo import ZoneInfo

    db_file = tmp_path / "gap_and_null_pv.db"
    tz = ZoneInfo("Europe/Amsterdam")
    # Simulate restart at 18:00 local time on 2027-01-15
    boot_local = datetime(2027, 1, 15, 18, 0, tzinfo=tz)
    boot_utc = boot_local.astimezone(timezone.utc)
    today_start_local = datetime(2027, 1, 15, 0, 0, tzinfo=tz)

    settings = Settings()
    settings.storage.db_path = str(db_file)
    settings.modbus.dry_run = True
    tariff = settings.tariff

    # Build 2 days (192 slots) WITH a 2-hour gap at 03:00..05:00 local (indices 12..19 missing!)
    slots_with_morning_gap = []
    for q in range(192):
        if 12 <= q < 20:
            continue  # 2-hour historical gap earlier today!
        s_utc = (today_start_local + timedelta(minutes=15 * q)).astimezone(timezone.utc)
        slots_with_morning_gap.append(
            PriceSlot(
                start_utc=s_utc,
                end_utc=s_utc + timedelta(minutes=15),
                spot_eur_kwh=0.10 if q % 96 < 48 else 0.30,
                buy_eur_kwh=tariff.buy_price(0.10 if q % 96 < 48 else 0.30),
                sell_eur_kwh=tariff.sell_price(0.10 if q % 96 < 48 else 0.30),
            )
        )
    st = Storage(db_file)
    st.save_cached_price_slots(slots_with_morning_gap, now_utc=boot_utc)
    st.close()

    engine = VenusPilotEngine(settings)
    engine._price_slots = []
    engine._tomorrow_available = False
    engine._restore_forecast_caches(now_utc=boot_utc)

    # All active slots from 18:00 today through 23:45 tomorrow (24 + 96 = 120 slots) MUST survive!
    active_restored = [s for s in engine._price_slots if s.start_utc >= boot_utc]
    assert len(active_restored) == 120
    assert engine._tomorrow_available is True

    # Commit 1 #7: Planning when `_pv_forecast` misses current slot MUST store `pv_forecast_raw_w = NULL` (NOT 0.0!)
    now_q = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now_q = now_q.replace(minute=(now_q.minute // 15) * 15)
    engine._price_slots = [
        PriceSlot(
            start_utc=now_q + timedelta(minutes=15 * i),
            end_utc=now_q + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.15,
            buy_eur_kwh=tariff.buy_price(0.15),
            sell_eur_kwh=tariff.sell_price(0.15),
        )
        for i in range(8)
    ]
    engine._pv_forecast = {}  # Missing PV forecast (simulating Open-Meteo outage!)

    async def _noop_refresh(*, force: bool = False) -> None:
        return None

    monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
    try:
        plan = await engine.replan_and_apply()
        assert plan is not None
        rows = engine.storage.get_telemetry_range(now_q, now_q + timedelta(minutes=15))
        assert len(rows) == 1
        assert rows[0]["pv_forecast_raw_w"] is None
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_commit2_api_non_ascii_key_invalid_utf8_and_expired_override_cleanup(tmp_path, monkeypatch) -> None:
    """Commit 2C/2F: non-ASCII X-API-Key -> 401; invalid UTF-8 -> 422; expired override cleared in poll_once; skip AVD push pre-telemetry."""
    from venuspilot.config import ApiConfig, ModbusConfig, StorageConfig
    from venuspilot.models import PlannedSlot, PlanResult
    from venuspilot.scheduler import ManualOverride, extract_net_meter_kwh

    settings = Settings(
        storage=StorageConfig(db_path=str(tmp_path / "commit2.db")),
        modbus=ModbusConfig(dry_run=True),
        api=ApiConfig(webhook_secret="ascii-secret-123"),
    )
    engine = VenusPilotEngine(settings)
    app = create_app(engine, manage_lifecycle=False)
    try:
        with TestClient(app) as client:
            # 1. Non-ASCII X-API-Key header (Latin-1 wire bytes decoded to non-ASCII str by ASGI) -> 401 (never 500 TypeError!)
            r_non_ascii = client.post(
                "/api/ev",
                headers={b"X-API-Key": b"secret-\xe9"},
                json={"charging": True},
            )
            assert r_non_ascii.status_code == 401

            # 2. Raw invalid UTF-8 bytes body (e.g. text/plain) puts `bytes` in exc.errors() -> clean HTTP 422 (not 500!)
            r_bad_utf8 = client.post(
                "/api/ev",
                headers={"X-API-Key": "ascii-secret-123", "Content-Type": "text/plain"},
                content=b"\xff\xfe\x80",
            )
            assert r_bad_utf8.status_code == 422

        # 3. extract_net_meter_kwh rejects NaN / Inf
        assert extract_net_meter_kwh(
            {"import_t1_kwh": float("nan"), "import_t2_kwh": 1.0, "export_t1_kwh": 0.0, "export_t2_kwh": 0.0}
        ) is None

        # 4. push_homey_state skips push while latest_telemetry is None (prevents false 0% SoC dip on boot)
        pushed: list[float] = []

        async def _spy_push(**kwargs):
            pushed.append(kwargs["soc_pct"])
            return True

        monkeypatch.setattr(engine.homey, "push_avd_state", _spy_push)
        await engine.push_homey_state()
        assert pushed == []

        # 5. Expired override hidden immediately in status/schedule and cleared in poll_once() within 30s
        now = datetime.now(timezone.utc)
        engine.active_mode = BatteryMode.CHARGE
        engine.override = ManualOverride(
            mode=BatteryMode.CHARGE,
            until_utc=now - timedelta(seconds=5),
            charge_power_w=800,
            target_soc_pct=100,
        )
        engine.latest_plan = PlanResult(
            generated_at=now,
            current_soc_pct=60.0,
            horizon_quarters=1,
            tomorrow_available=True,
            terminal_value_eur_kwh=0.15,
            balancing_active=False,
            ev_charging=False,
            slots=[
                PlannedSlot(
                    start_utc=now,
                    end_utc=now + timedelta(minutes=15),
                    mode=BatteryMode.DISCHARGE,
                    target_charge_w=0,
                    target_soc_pct=100.0,
                    expected_soc_pct=55.0,
                    price_spot_eur=0.25,
                    price_buy_eur=0.43,
                    price_sell_eur=0.27,
                    pv_pred_w=0.0,
                    base_load_w=500.0,
                    charge_grid_kwh=0.0,
                    charge_pv_kwh=0.0,
                    discharge_kwh=0.125,
                    reason="Expensive quarter",
                )
            ],
        )
        assert engine.status_dict()["override_active"] is False
        assert engine.schedule_dict()["override_active"] is False

        async def _fake_poll(**_kwargs):
            raise RuntimeError("offline modbus ok for override test")

        monkeypatch.setattr(engine.modbus, "poll", _fake_poll)
        await engine.poll_once()
        assert engine.override is None
        assert engine.active_mode == BatteryMode.DISCHARGE
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_api_override_export_and_quantiles_in_status(tmp_path) -> None:
    """POST /api/override supports EXPORT (rejecting 0 W with 422), and /api/status exposes P25/P50/P75 quantiles."""
    settings = Settings()
    settings.storage.db_path = str(tmp_path / "export_ov.db")
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "exp-secret"
    engine = _seed_engine(settings)
    try:
        client = TestClient(create_app(engine, manage_lifecycle=False))
        headers = {"X-API-Key": "exp-secret"}

        # discharge_power_w == 0 for EXPORT rejected with 422
        r_bad = client.post(
            "/api/override",
            headers=headers,
            json={"mode": "EXPORT", "duration_minutes": 30, "discharge_power_w": 0},
        )
        assert r_bad.status_code == 422

        # Valid EXPORT override succeeds and applies EXPORT mode
        r_ok = client.post(
            "/api/override",
            headers=headers,
            json={"mode": "EXPORT", "duration_minutes": 30, "discharge_power_w": 750},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["active_mode"] == "EXPORT"
        assert engine.override is not None
        assert engine.override.discharge_power_w == 750

        # /api/status includes calibration.load_profile_quantiles (p25/p50/p75)
        r_st = client.get("/api/status")
        assert r_st.status_code == 200
        q_map = r_st.json()["calibration"]["load_profile_quantiles"]
        assert "night" in q_map and {"p25", "p50", "p75"} <= set(q_map["night"].keys())
    finally:
        await engine.stop()
