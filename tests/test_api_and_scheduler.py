"""Tests for FastAPI endpoints, EV debounce logic, POST /api/pv, alarms, and /schedule widget."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from venuspilot.core.api import create_app
from venuspilot.core.config import Settings
from venuspilot.adapters.batteries.marstek_venus_e3.driver import MarstekModbusDriver
from venuspilot.core.models import BatteryMode, PriceSlot
from venuspilot.core.scheduler import (
    VenusPilotEngine,
    compute_grid_avg_w_from_counters,
    extract_net_meter_kwh,
)
from venuspilot.core.storage import Storage


def _seed_engine(settings: Settings) -> VenusPilotEngine:
    storage = Storage(":memory:")
    now_utc = datetime.now(timezone.utc)
    # Recently balanced so EV/API tests run in normal non-balancing mode
    storage.set_state(
        "last_full_balance_at",
        value_text=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now_utc=now_utc,
    )
    if not settings.modbus.host:
        settings.modbus.host = "192.168.1.50"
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
async def test_pre_hardware_standby_skips_battery_polls_without_outage_alarms(tmp_path) -> None:
    """PR 2: Empty battery host runs in pre-hardware standby with zero battery polls or outage alarms."""
    settings = Settings()
    settings.storage.db_path = str(tmp_path / "standby.db")
    assert settings.modbus.host == ""
    engine = VenusPilotEngine(settings)
    assert engine.battery.is_configured is False
    try:
        await engine.poll_once()
        assert engine.latest_telemetry is None
        assert engine.battery.poll_attempts == 0
        assert engine.alarms_dict()["battery_unreachable"] is False
        st = engine.status_dict()
        assert st["battery"]["soc_pct"] is None
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_ev_debounce_blocks_immediately_and_delays_release() -> None:
    settings = Settings()
    settings.modbus.dry_run = True
    settings.planner.ev_release_debounce_s = 1  # Fast 1s debounce for unit test
    settings.planner.ev_allow_peak_discharge = False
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
    settings.planner.ev_allow_peak_discharge = False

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
    assert status_body["alarms"] == {
        "any_active": False,
        "battery_unreachable": False,
        "circuit_breaker_open": False,
        "meter_stale": False,
        "epex_fallback": False,
        "planner_error": False,
    }
    assert client.get("/api/schedule").status_code == 200

    widget = client.get("/schedule")
    assert widget.status_code == 200
    assert "VenusPilot" in widget.text
    assert "api/schedule" in widget.text
    assert "innerHTML" not in widget.text

    live_page = client.get("/live")
    assert live_page.status_code == 200
    assert "api/live" in live_page.text
    assert "visibilitychange" in live_page.text
    assert "innerHTML" not in live_page.text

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
async def test_post_api_pv_live_push_staleness_and_backfill(tmp_path) -> None:
    """PR 1: POST /api/pv stores live PV (fresh 120s), backfills 15m slots safely, and enforces auth/bounds."""
    settings = Settings()
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "pv-secret"
    settings.storage.db_path = str(tmp_path / "pv.db")
    engine = _seed_engine(settings)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    try:
        # Missing auth -> 401
        assert client.post("/api/pv", json={"power_w": 1200.0}).status_code == 401
        # Empty payload -> 422
        assert (
            client.post("/api/pv", headers={"X-API-Key": "pv-secret"}, json={}).status_code == 422
        )
        # Negative power -> 422
        assert (
            client.post("/api/pv", headers={"X-API-Key": "pv-secret"}, json={"power_w": -50.0}).status_code
            == 422
        )

        # Live PV push succeeds and is fresh within 120s
        resp = client.post(
            "/api/pv",
            headers={"X-API-Key": "pv-secret"},
            json={"power_w": 1450.0},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["latest_pv_w"] == 1450.0
        assert body["updated_at"] is not None
        assert body["slots_filled"] == 0
        assert engine._fresh_pv_w() == 1450.0

        # Stale after > 120s
        assert engine._latest_pv_mono is not None
        assert engine._fresh_pv_w(now_mono=engine._latest_pv_mono + 121.0) is None

        # 15m historical backfill fills missing rows without overwriting existing live pv_actual_w
        slot1 = datetime(2027, 6, 15, 10, 0, tzinfo=timezone.utc)
        slot2 = datetime(2027, 6, 15, 10, 15, tzinfo=timezone.utc)
        engine.storage.upsert_telemetry_15m(slot1, pv_actual_w=999.0)
        resp_bf = client.post(
            "/api/pv",
            headers={"X-API-Key": "pv-secret"},
            json={
                "slots": [
                    {"start_utc": slot1.isoformat(), "avg_w": 111.0},
                    {"start_utc": slot2.isoformat(), "avg_w": 1250.0},
                ]
            },
        )
        assert resp_bf.status_code == 200
        assert resp_bf.json()["slots_filled"] == 1
        rows = engine.storage.get_telemetry_range(slot1, slot2 + timedelta(minutes=15))
        by_slot = {r["slot_start"]: r["pv_actual_w"] for r in rows}
        assert by_slot["2027-06-15T10:00:00Z"] == 999.0
        assert by_slot["2027-06-15T10:15:00Z"] == 1250.0
    finally:
        await engine.stop()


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
async def test_empty_epex_cache_falls_back_to_discharge_and_sets_alarm(monkeypatch) -> None:
    """Item 4 & PR 1: Completely empty EPEX cache safely falls back to DISCHARGE + raises epex_fallback alarm & event_log."""
    settings = Settings()
    settings.modbus.dry_run = True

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
        alarms = engine.alarms_dict()
        assert alarms["any_active"] is True
        assert alarms["epex_fallback"] is True
        events = engine.storage.get_event_logs(min_level="WARNING", limit=20)
        assert any(e["event"] == "epex_cache_empty" for e in events)
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_ev_pause_timeout_survives_restart(tmp_path, monkeypatch) -> None:
    """Item 6: Persistent 12h EV_PAUSE timeout survives restart and logs ev_pause_timeout event."""
    db_file = tmp_path / "ev_test.db"
    settings = Settings()
    settings.storage.db_path = str(db_file)
    settings.modbus.dry_run = True
    settings.planner.ev_max_pause_hours = 12.0
    settings.planner.ev_release_debounce_s = 0  # Immediate release for deterministic test

    # Seed persistent DB with EV pause started 13 hours ago (simulating pre-restart state)
    t_now = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)
    t_old = t_now - timedelta(hours=13)
    st = Storage(db_file)
    st.set_state("ev_charging", value_num=1.0, now_utc=t_old)
    st.set_state("ev_charging_since", value_text=t_old.strftime("%Y-%m-%dT%H:%M:%SZ"), now_utc=t_old)
    st.close()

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
        events = engine.storage.get_event_logs(min_level="WARNING", limit=20)
        assert any(e["event"] == "ev_pause_timeout" for e in events)
    finally:
        await engine.stop()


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
    settings.planner.ev_allow_peak_discharge = False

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
            ov = await engine.set_override(mode="DISCHARGE", duration_minutes=30, force=True)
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
    monkeypatch.setattr("venuspilot.core.scheduler.os.kill", lambda _pid, sig: signals_sent.append(sig))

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
    from venuspilot.core.scheduler import QuarterAccumulator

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
async def test_watchdog_sigterm_on_stall_ignores_offline_marstek_and_minimizes_sqlite_writes(monkeypatch) -> None:
    """SIL-4 #16 & #17: Offline Marstek keeps poll_attempt alive (no SIGTERM); 5m stall sends SIGTERM; no 30s DB writes."""
    import signal

    signals_sent: list[int] = []
    monkeypatch.setattr("venuspilot.core.scheduler.os.kill", lambda _pid, sig: signals_sent.append(sig))

    settings = Settings()
    settings.modbus.dry_run = True
    engine = _seed_engine(settings)

    async def _offline_poll(*, now_utc=None, now_mono=None):
        raise ConnectionError("Marstek powered off")

    monkeypatch.setattr(engine.battery, "poll", _offline_poll)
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
    from venuspilot.adapters.batteries.marstek_venus_e3.driver import REG_FORCE_CHARGE_W

    resp_force = client.post(
        "/api/override",
        headers={"X-API-Key": "top-secret-key"},
        json={"mode": "CHARGE", "duration_minutes": 30, "charge_power_w": 400, "force": True},
    )
    assert resp_force.status_code == 200
    assert engine.override is not None
    assert engine.override.charge_power_w == 400
    assert engine.battery._last_verified_registers[REG_FORCE_CHARGE_W] == 400

    resp_default_w = client.post(
        "/api/override",
        headers={"X-API-Key": "top-secret-key"},
        json={"mode": "CHARGE", "duration_minutes": 30, "force": True},
    )
    assert resp_default_w.status_code == 200
    assert engine.override.charge_power_w == 800
    assert engine.battery._last_verified_registers[REG_FORCE_CHARGE_W] == 800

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

    engine = VenusPilotEngine(settings)
    assert engine.active_mode == BatteryMode.CHARGE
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
    monkeypatch.setattr("venuspilot.core.scheduler.build_plan", _boom_plan)

    try:
        res = await engine.replan_and_apply()
        assert res is None
        assert engine.active_mode == BatteryMode.DISCHARGE
        assert engine.last_plan_at is not None
        assert engine.last_plan_attempt_at is not None
        assert engine.alarms_dict()["planner_error"] is True
        events = engine.storage.get_event_logs(min_level="ERROR", limit=20)
        assert any(e["event"] == "planner_error" for e in events)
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
async def test_epex_pv_sqlite_cache_boot_restore_corrupt_json_and_operational_counters(
    tmp_path, monkeypatch
) -> None:
    """Commit 3A & 3B: Boot restores >144 EPEX + PV cache (survives API outage), handles corrupt JSON, tracks counters."""
    from zoneinfo import ZoneInfo

    from venuspilot.core.models import PvForecastSlot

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

    monkeypatch.setattr(engine.prices, "fetch_prices", _fail_epex)
    monkeypatch.setattr(engine.solar, "fetch_forecast", _fail_pv)

    # Also exercise operational counters (Modbus write count, BMS glitch count, P1 stale seconds)
    engine.battery._write_register_calls += 7
    engine.battery.soc_filter.filter(50.0)
    engine.battery.soc_filter.filter(0.0)  # Suppressed 0% BMS glitch (#1)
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
    engine.battery._drift_circuit_open = True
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
    assert 'fetch("api/schedule")' in html
    assert 'fetch("/api/status")' not in html
    assert "Battery Circuit Breaker OPEN" in html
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
    from venuspilot.core.config import ApiConfig, ModbusConfig, StorageConfig
    from venuspilot.core.models import PlannedSlot, PlanResult
    from venuspilot.core.scheduler import ManualOverride, extract_net_meter_kwh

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

        # 4. Expired override hidden immediately in status/schedule and cleared in poll_once() within 30s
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

        monkeypatch.setattr(engine.battery, "poll", _fake_poll)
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


@pytest.mark.asyncio
async def test_pr4_strict_bool_empty_marstek_host_and_ev_override_interlocks(tmp_path, monkeypatch) -> None:
    """PR 4: Strict DRY_RUN bool, empty MARSTEK_HOST= standby, EV_PAUSE fallback, and 409 override interlocks."""
    from pydantic import ValidationError
    from venuspilot.core.config import LocationConfig, ModbusConfig, TariffConfig, load_settings

    # 1. Strict boolean parsing rejects typos like DRY_RUN=tru
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text('battery:\n  driver:\n    host: "192.168.1.50"\n', encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("DRY_RUN", "tru")
    with pytest.raises(ValueError, match="Invalid boolean value"):
        load_settings()

    # 2. Explicit empty MARSTEK_HOST= clears host to "" (pre-hardware standby)
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("MARSTEK_HOST", "")
    s_empty = load_settings()
    assert s_empty.modbus.host == ""

    # 3. Extra Pydantic validators
    with pytest.raises(ValidationError):
        LocationConfig(timezone="Mars/Olympus_Mons")
    with pytest.raises(ValidationError):
        ModbusConfig(balance_soft_days=15, balance_hard_days=14)
    with pytest.raises(ValidationError):
        TariffConfig(type="fixed")

    # 4. EV_PAUSE fail-closed fallback & override interlocks
    settings = Settings()
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "sec"
    settings.planner.ev_release_debounce_s = 0
    settings.planner.ev_allow_peak_discharge = False
    engine = _seed_engine(settings)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    async def _noop_refresh(*, force: bool = False) -> None:
        return None

    monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
    try:
        # Start EV charging -> DISCHARGE and EXPORT overrides MUST be rejected with 409 unless force=true
        await engine.handle_ev_event(charging=True, power_w=7400)
        assert engine.active_mode == BatteryMode.EV_PAUSE

        r_dis = client.post(
            "/api/override",
            headers={"X-API-Key": "sec"},
            json={"mode": "DISCHARGE", "duration_minutes": 30},
        )
        assert r_dis.status_code == 409

        r_exp = client.post(
            "/api/override",
            headers={"X-API-Key": "sec"},
            json={"mode": "EXPORT", "duration_minutes": 30},
        )
        assert r_exp.status_code == 409

        # HOLD override IS allowed during EV charging
        r_hold = client.post(
            "/api/override",
            headers={"X-API-Key": "sec"},
            json={"mode": "HOLD", "duration_minutes": 30},
        )
        assert r_hold.status_code == 200

        # Empty EPEX cache while EV is charging MUST fall back to EV_PAUSE (never DISCHARGE!)
        engine._price_slots = []
        await engine.replan_and_apply()
        assert engine.active_mode == BatteryMode.EV_PAUSE

        # Stop EV, set non-forced DISCHARGE override, then start EV -> override MUST auto-abort to EV_PAUSE!
        await engine.handle_ev_event(charging=False)
        r_dis2 = client.post(
            "/api/override",
            headers={"X-API-Key": "sec"},
            json={"mode": "DISCHARGE", "duration_minutes": 30},
        )
        assert r_dis2.status_code == 200
        assert engine.override is not None
        await engine.handle_ev_event(charging=True, power_w=7400)
        assert engine.override is None
        assert engine.active_mode == BatteryMode.EV_PAUSE
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_pr6_api_live_zero_extra_modbus_polls_fallback_and_calibration_accuracy(tmp_path) -> None:
    """PR 6: GET /api/live does zero extra Modbus polls, falls back silently on meter timeout, and /api/status reports 24h/7d accuracy."""
    from venuspilot.core.models import MeterReading

    settings = Settings()
    settings.storage.db_path = str(tmp_path / "live.db")
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "live-sec"

    class _FlakyMeter:
        def __init__(self) -> None:
            self.fail = False

        async def read(self, *, client=None):
            _ = client
            if self.fail:
                raise TimeoutError("p1-bridge timeout")
            return MeterReading(
                power_w=650.0,
                import_w=650.0,
                export_w=0.0,
                import_t1_kwh=100.0,
                import_t2_kwh=200.0,
                export_t1_kwh=10.0,
                export_t2_kwh=20.0,
                updated_at=datetime.now(timezone.utc),
                stale=False,
                age_s=0.4,
            )

    meter = _FlakyMeter()
    engine = VenusPilotEngine(settings, meter=meter)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    try:
        # Seed a few recent night telemetry rows for 24h/7d accuracy check
        now_q = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        for i in range(4):
            engine.storage.upsert_telemetry_15m(
                now_q - timedelta(hours=i + 1),
                grid_avg_w=420.0,
                pv_actual_w=0.0,
                batt_ac_avg_w=0.0,
                ev_charging=False,
            )

        r1 = client.get("/api/live")
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["p1"]["power_w"] == 650.0
        assert b1["home_net_load_w"] == 650.0
        assert b1["home_load_includes_pv"] is False
        assert b1["battery"]["configured"] is False
        assert engine.battery.poll_attempts == 0  # Zero extra Modbus polls!

        # Push live PV -> home_net_load_w includes PV!
        client.post("/api/pv", headers={"X-API-Key": "live-sec"}, json={"power_w": 300.0})
        r2 = client.get("/api/live")
        assert r2.json()["home_net_load_w"] == 950.0
        assert r2.json()["home_load_includes_pv"] is True

        # Meter times out -> falls back to cached P1 with zero WARNING/ERROR spam
        meter.fail = True
        r3 = client.get("/api/live")
        assert r3.status_code == 200
        assert r3.json()["p1"]["power_w"] == 650.0
        assert engine.log_handler.query(min_level="WARNING", limit=20) == []

        # Status includes block_defaults_w, block_bounds_w, block_hours, calibrated_blocks, and accuracy
        st = client.get("/api/status").json()
        cal = st["calibration"]
        assert "block_defaults_w" in cal and cal["block_defaults_w"]["night"] == 400.0
        assert "block_bounds_w" in cal and cal["block_hours"]["night"] == [0, 7]
        assert cal["accuracy"]["last_24h"]["quarters_compared"] == 4
        assert cal["accuracy"]["last_7d"]["quarters_compared"] == 4
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_api_status_today_summary_and_live_pv_charging(tmp_path) -> None:
    """GET /api/status exposes `today` energy/savings totals; GET /api/live exposes `pv_charging` & `pv_charge_w`."""
    from zoneinfo import ZoneInfo

    from venuspilot.core.models import BatteryTelemetry, MeterReading

    settings = Settings()
    settings.storage.db_path = str(tmp_path / "today_pv.db")
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "pv-sec"

    meter_power = {"w": -200.0}

    class _Meter:
        async def read(self, *, client=None):
            _ = client
            w = meter_power["w"]
            return MeterReading(
                power_w=w,
                import_w=max(0.0, w),
                export_w=max(0.0, -w),
                updated_at=datetime.now(timezone.utc),
                stale=False,
                age_s=0.2,
            )

    engine = VenusPilotEngine(settings, meter=_Meter())
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    try:
        tz = ZoneInfo(settings.location.timezone)
        today_local = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        # Seed 4 today quarters:
        #   Q0 (00:00): grid import 800 W, batt charging +800 W at €0.10 buy (0.20 kWh chg, 0.20 kWh imp)
        #   Q1 (00:15): grid export -1000 W, PV 2000 W, batt charging +800 W at €0.05 sell (0.20 kWh chg, 0.50 kWh PV, 0.25 kWh exp)
        #   Q2 (00:30): grid import 400 W, batt discharging -800 W at €0.40 buy (0.20 kWh dis, 0.10 kWh imp)
        #   Q3 (00:45): grid import 0 W, PV 1000 W, batt idle 0 W (0.25 kWh PV)
        rows_spec = [
            (0, 800.0, 0.0, 800.0, 0.10, 0.05),
            (15, -1000.0, 2000.0, 800.0, 0.15, 0.05),
            (30, 400.0, 0.0, -800.0, 0.40, 0.20),
            (45, 0.0, 1000.0, 0.0, 0.20, 0.10),
        ]
        for mins, g_w, pv_w, b_w, p_buy, p_sell in rows_spec:
            slot_utc = (today_local + timedelta(minutes=mins)).astimezone(timezone.utc)
            engine.storage.upsert_telemetry_15m(
                slot_utc,
                grid_avg_w=g_w,
                pv_actual_w=pv_w,
                batt_ac_avg_w=b_w,
                price_buy_eur=p_buy,
                price_sell_eur=p_sell,
            )

        st = client.get("/api/status").json()
        assert st["battery"]["type"] == settings.battery.type
        assert st["battery"]["min_soc_pct"] == settings.battery.min_soc_pct
        assert st["battery"]["max_soc_pct"] == settings.battery.max_soc_pct
        assert st["battery"]["usable_capacity_kwh"] == settings.battery.usable_capacity_kwh
        today = st["today"]
        assert today["charged_kwh"] == pytest.approx(0.40, abs=1e-6)
        assert today["discharged_kwh"] == pytest.approx(0.20, abs=1e-6)
        assert today["pv_kwh"] == pytest.approx(0.75, abs=1e-6)
        assert today["grid_import_kwh"] == pytest.approx(0.30, abs=1e-6)
        assert today["grid_export_kwh"] == pytest.approx(0.25, abs=1e-6)
        assert today["savings_eur"] == st["savings_today_eur"]

        # 1. Live PV surplus charging in DISCHARGE/HOLD mode
        engine.active_mode = BatteryMode.DISCHARGE
        engine.latest_telemetry = BatteryTelemetry(
            timestamp=datetime.now(timezone.utc),
            soc_raw_pct=55.0,
            soc_filtered_pct=55.0,
            ac_voltage_v=230.0,
            ac_power_w=800,
            battery_power_dc_w=800,
            battery_voltage_v=52.0,
            battery_current_a=15.0,
            total_charge_kwh=10.0,
            total_discharge_kwh=8.0,
        )
        client.post("/api/pv", headers={"X-API-Key": "pv-sec"}, json={"power_w": 1200.0})
        live1 = client.get("/api/live").json()
        assert live1["pv_charging"] is True
        assert live1["pv_charge_w"] == 800.0

        # 2. Nighttime Force CHARGE (PV = 0 W, grid import = +1200 W) -> NOT pv_charging
        engine.active_mode = BatteryMode.CHARGE
        meter_power["w"] = 1200.0
        client.post("/api/pv", headers={"X-API-Key": "pv-sec"}, json={"power_w": 0.0})
        live2 = client.get("/api/live").json()
        assert live2["pv_charging"] is False
        assert live2["pv_charge_w"] == 0.0

        # 3. Daytime Force CHARGE with partial PV (batt +800 W, grid import +500 W, PV 600 W) -> 300 W from PV
        meter_power["w"] = 500.0
        client.post("/api/pv", headers={"X-API-Key": "pv-sec"}, json={"power_w": 600.0})
        live3 = client.get("/api/live").json()
        assert live3["pv_charging"] is True
        assert live3["pv_charge_w"] == 300.0

        # 4. Discharging (-500 W) -> NOT pv_charging
        engine.active_mode = BatteryMode.DISCHARGE
        engine.latest_telemetry = BatteryTelemetry(
            timestamp=datetime.now(timezone.utc),
            soc_raw_pct=55.0,
            soc_filtered_pct=55.0,
            ac_voltage_v=230.0,
            ac_power_w=-500,
            battery_power_dc_w=-500,
            battery_voltage_v=52.0,
            battery_current_a=-10.0,
            total_charge_kwh=10.0,
            total_discharge_kwh=8.0,
        )
        live4 = client.get("/api/live").json()
        assert live4["pv_charging"] is False
        assert live4["pv_charge_w"] == 0.0
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_solar_spill_today_and_curtail_pv_recommended_signals(tmp_path) -> None:
    """5.2 + 4.5c: expected_solar_spill_today_kwh and curtail_pv_recommended (full battery OR 800W overflow at neg sell)."""
    from venuspilot.core.models import BatteryTelemetry, MeterReading, PlannedSlot, PlanResult

    settings = Settings()
    settings.storage.db_path = str(tmp_path / "spill.db")
    settings.modbus.dry_run = True

    meter_w = {"w": -600.0}  # 600 W overflow spilling onto grid while battery charges at 800 W

    class _Meter:
        async def read(self, *, client=None):
            _ = client
            w = meter_w["w"]
            return MeterReading(
                power_w=w, import_w=max(0.0, w), export_w=max(0.0, -w),
                updated_at=datetime.now(timezone.utc), stale=False, age_s=0.1,
            )

    engine = VenusPilotEngine(settings, meter=_Meter())
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    try:
        now_utc = datetime.now(timezone.utc)
        neg_slot = PlannedSlot(
            start_utc=now_utc,
            end_utc=now_utc + timedelta(minutes=15),
            mode=BatteryMode.HOLD,
            target_charge_w=0,
            target_soc_pct=100.0,
            expected_soc_pct=60.0,
            price_spot_eur=-0.08,
            price_buy_eur=0.03,
            price_sell_eur=-0.08,
            pv_pred_w=2000.0,
            base_load_w=400.0,
            charge_grid_kwh=0.0,
            charge_pv_kwh=0.20,
            discharge_kwh=0.0,
            reason="Hold — absorbing free PV surplus",
        )
        engine.active_mode = BatteryMode.HOLD
        engine.latest_plan = PlanResult(
            generated_at=now_utc,
            current_soc_pct=55.0,
            horizon_quarters=1,
            tomorrow_available=False,
            terminal_value_eur_kwh=0.15,
            balancing_active=False,
            ev_charging=False,
            slots=[neg_slot],
            expected_solar_spill_today_kwh=3.45,
        )
        engine.latest_telemetry = BatteryTelemetry(
            timestamp=now_utc,
            battery_voltage_v=52.0,
            battery_current_a=15.0,
            battery_power_dc_w=800,
            soc_raw_pct=55.0,
            soc_filtered_pct=55.0,
            ac_voltage_v=230.0,
            ac_power_w=800,
            total_charge_kwh=1.0,
            total_discharge_kwh=0.5,
        )
        # 1. Battery at 55% charging at 800 W, STILL exporting 600 W at -€0.08 -> curtail recommended!
        live1 = client.get("/api/live").json()
        assert live1["curtail_pv_recommended"] is True
        st1 = client.get("/api/status").json()
        assert st1["expected_solar_spill_today_kwh"] == 3.45
        assert st1["curtail_pv_recommended"] is True
        sched1 = client.get("/api/schedule").json()
        assert sched1["expected_solar_spill_today_kwh"] == 3.45

        # 2. If grid export stops (importing +50 W) and battery is not full -> curtail False
        meter_w["w"] = 50.0
        assert client.get("/api/live").json()["curtail_pv_recommended"] is False

        # 3. Battery full (99% SoC) at negative export price -> curtail True even at 0 W grid
        engine.latest_telemetry = BatteryTelemetry(
            timestamp=now_utc,
            battery_voltage_v=53.5,
            battery_current_a=0.0,
            battery_power_dc_w=0,
            soc_raw_pct=99.0,
            soc_filtered_pct=99.0,
            ac_voltage_v=230.0,
            ac_power_w=0,
            total_charge_kwh=1.0,
            total_discharge_kwh=0.5,
        )
        assert client.get("/api/live").json()["curtail_pv_recommended"] is True

        # 4. In EXPORT mode -> never recommends curtailing PV
        engine.active_mode = BatteryMode.EXPORT
        assert client.get("/api/live").json()["curtail_pv_recommended"] is False
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_ev_lookahead_and_post_api_state_away_ttl_and_calibration_exclusion(tmp_path) -> None:
    """2a + 2b: EV lookahead blocks discharge for 2h (8q); POST /api/state persists away/TTL, uses night load, excludes away from calibration."""
    from venuspilot.core.calibration import calibrate_load_profile_w
    from venuspilot.core.config import CalibrationConfig
    from venuspilot.core.planner import build_plan

    settings = Settings()
    settings.storage.db_path = str(tmp_path / "state.db")
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "state-sec"

    engine = VenusPilotEngine(settings)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    try:
        # 1. Auth guard on POST /api/state
        assert client.post("/api/state", json={"state": "away"}).status_code == 401

        # 2. Set away with 24h TTL -> persisted in SQLite & exposed in /api/status + /api/live
        r_away = client.post(
            "/api/state",
            headers={"X-API-Key": "state-sec"},
            json={"state": "away", "ttl_hours": 24.0},
        )
        assert r_away.status_code == 200
        assert r_away.json()["home_state"] == "away"
        assert r_away.json()["home_state_until_utc"] is not None
        assert engine.storage.get_state_text("home_state") == "away"
        assert client.get("/api/status").json()["home_state"] == "away"
        assert client.get("/api/live").json()["home_state"] == "away"

        # 2b. Regression VP-M1: POST /api/state with populated `_price_slots` MUST replan cleanly (not HTTP 500!)
        from venuspilot.core.scheduler import floor_quarter

        now_q = floor_quarter(datetime.now(timezone.utc))
        engine._price_slots = [
            PriceSlot(
                start_utc=now_q + timedelta(minutes=15 * i),
                end_utc=now_q + timedelta(minutes=15 * (i + 1)),
                spot_eur_kwh=0.15,
                buy_eur_kwh=settings.prices.tariff.buy_price(0.15),
                sell_eur_kwh=settings.prices.tariff.sell_price(0.15),
            )
            for i in range(16)
        ]
        r_replan = client.post(
            "/api/state",
            headers={"X-API-Key": "state-sec"},
            json={"state": "away", "ttl_hours": 12.0},
        )
        assert r_replan.status_code == 200
        assert engine.latest_plan is not None
        assert engine.latest_plan.slots[0].base_load_w == pytest.approx(400.0, abs=0.1)
        sched_body = client.get("/api/schedule").json()
        assert sched_body["home_state"] == "away"
        assert "pv_charging" in sched_body and "curtail_pv_recommended" in sched_body

        # 3. Planner in `away` mode uses `night` load (400 W) even during evening_peak (18:00 CET = 17:00 UTC)
        t_eve = datetime(2027, 1, 15, 17, 0, tzinfo=timezone.utc)
        cal = engine.storage.load_calibration(settings.calibration)
        slots = [
            PriceSlot(
                start_utc=t_eve + timedelta(minutes=15 * i),
                end_utc=t_eve + timedelta(minutes=15 * (i + 1)),
                spot_eur_kwh=0.15,
                buy_eur_kwh=settings.prices.tariff.buy_price(0.15),
                sell_eur_kwh=settings.prices.tariff.sell_price(0.15),
            )
            for i in range(16)
        ]
        plan_away = build_plan(
            price_slots=slots,
            pv_forecast={},
            current_soc_pct=60.0,
            calibration=cal,
            battery_cfg=settings.battery,
            planner_cfg=settings.planner,
            home_state="away",
            now_utc=t_eve,
        )
        assert plan_away.slots[0].base_load_w == pytest.approx(400.0, abs=0.1)

        # 4. EV lookahead (8q = 2h): blocks DISCHARGE for slots 0..7 when ev_charging=True (without blocking CHARGE)
        plan_ev = build_plan(
            price_slots=slots,
            pv_forecast={},
            current_soc_pct=80.0,
            calibration=cal,
            battery_cfg=settings.battery,
            planner_cfg=settings.planner.model_copy(
                update={"ev_lookahead_quarters": 8, "ev_allow_peak_discharge": False}
            ),
            ev_charging=True,
            now_utc=t_eve,
        )
        assert all(plan_ev.slots[q].mode == BatteryMode.EV_PAUSE for q in range(8))

        # 5. TTL auto-expiry restores `home`
        expired_now = datetime.now(timezone.utc) + timedelta(hours=25)
        expired = await engine._check_home_state_expiry(now_utc=expired_now)
        assert expired is True
        assert engine.home_state == "home"
        assert engine.storage.get_state_text("home_state") == "home"

        # 6. `away` quarters in telemetry_15m are excluded from load_profile_w calibration
        cal_cfg = CalibrationConfig(load_profile_min_days=1, load_profile_min_day_coverage=0.5)
        day_start = datetime(2027, 1, 10, 23, 0, tzinfo=timezone.utc)  # 2027-01-11 00:00 CET
        for q in range(28):  # night 00:00-07:00 CET
            engine.storage.upsert_telemetry_15m(
                day_start + timedelta(minutes=15 * q),
                grid_avg_w=220.0,  # super low vacation load
                pv_actual_w=0.0,
                batt_ac_avg_w=0.0,
                home_state="away",
            )
        profile = calibrate_load_profile_w(
            engine.storage, cal_cfg, now_utc=datetime(2027, 1, 12, 2, 15, tzinfo=timezone.utc)
        )
        # Because all rows were `away`, night block stays at default 400 W (not dragged down to 220 W!)
        assert profile["night"] == pytest.approx(400.0, abs=0.1)
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_manual_override_persists_across_engine_restart(tmp_path) -> None:
    """VP-L1: Active ManualOverride survives container restart via SQLite calibration_state."""
    db_file = str(tmp_path / "ov_persist.db")
    settings = Settings()
    settings.storage.db_path = db_file
    settings.modbus.dry_run = True

    engine1 = VenusPilotEngine(settings)
    try:
        await engine1.set_override(mode="HOLD", duration_minutes=120)
        assert engine1.override is not None
        assert engine1.override.mode == BatteryMode.HOLD
    finally:
        await engine1.stop()

    engine2 = VenusPilotEngine(settings)
    try:
        assert engine2.override is not None
        assert engine2.override.mode == BatteryMode.HOLD
        # Clearing to AUTO removes persisted override
        await engine2.set_override(mode="AUTO")
        assert engine2.override is None
        assert engine2.storage.get_state_text("override_json") is None
    finally:
        await engine2.stop()


@pytest.mark.asyncio
async def test_two_tier_api_dashboards_and_simulator_efficiency(tmp_path) -> None:
    """rc.19/rc.20: 2-tier power settings exposed across /api/status, /api/live, /api/schedule,
    rendered in /live & /schedule (XSS-free), and reflected in SimulatedBatteryDriver energy integration.
    """
    from venuspilot.adapters.batteries.base import ModeCommand
    from venuspilot.adapters.batteries.simulator.driver import SimulatedBatteryDriver
    from venuspilot.core.config import BatteryConfig

    settings = Settings()
    settings.storage.db_path = str(tmp_path / "two_tier.db")
    settings.modbus.dry_run = True
    settings.battery = BatteryConfig(
        type="simulator",
        max_charge_w=2500,
        max_discharge_w=1200,
        charge_low_tier_w=1500,
        charge_high_tier_rte_penalty=0.03,
        discharge_low_tier_w=1500,
        discharge_high_tier_rte_penalty=0.03,
    )

    engine = VenusPilotEngine(settings)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)
    try:
        expected_batt = {
            "max_charge_w": 2500,
            "max_discharge_w": 1200,
            "charge_low_tier_w": 1500,
            "charge_high_tier_rte_penalty": 0.03,
            "discharge_low_tier_w": 1500,
            "discharge_high_tier_rte_penalty": 0.03,
        }
        for ep in ("/api/status", "/api/live", "/api/schedule"):
            body = client.get(ep)
            assert body.status_code == 200
            batt_obj = body.json()["battery"]
            for k, v in expected_batt.items():
                assert batt_obj[k] == v, f"{ep} battery.{k} mismatch"

        live_html = client.get("/live")
        assert live_html.status_code == 200
        assert "cal-power" in live_html.text
        assert "innerHTML" not in live_html.text

        sched_html = client.get("/schedule")
        assert sched_html.status_code == 200
        assert "st-limits" in sched_html.text
        assert "innerHTML" not in sched_html.text
    finally:
        await engine.stop()

    # SimulatedBatteryDriver: charging 15m at 1500 W (low tier, RTE 0.80) vs 2500 W (high tier penalty 0.03)
    sim_low = SimulatedBatteryDriver(settings.battery, initial_soc_pct=30.0, rte=0.80, idle_loss_w=0.0)
    sim_high = SimulatedBatteryDriver(settings.battery, initial_soc_pct=30.0, rte=0.80, idle_loss_w=0.0)
    t0 = datetime(2027, 1, 15, 0, 0, tzinfo=timezone.utc)
    await sim_low.poll(now_utc=t0, now_mono=0.0)
    await sim_high.poll(now_utc=t0, now_mono=0.0)
    await sim_low.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=1500, target_soc_pct=100))
    await sim_high.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=2500, target_soc_pct=100))
    tel_low = await sim_low.poll(now_utc=t0 + timedelta(minutes=15), now_mono=900.0)
    tel_high = await sim_high.poll(now_utc=t0 + timedelta(minutes=15), now_mono=900.0)
    gain_low_per_in = settings.battery.delta_soc_to_usable_kwh(tel_low.soc_raw_pct - 30.0) / tel_low.total_charge_kwh
    gain_high_per_in = settings.battery.delta_soc_to_usable_kwh(tel_high.soc_raw_pct - 30.0) / tel_high.total_charge_kwh
    assert gain_low_per_in == pytest.approx(0.80, abs=0.005)
    # 1500 W @ 0.80 + 1000 W @ 0.77 -> weighted RTE = 0.788
    assert gain_high_per_in == pytest.approx(0.788, abs=0.005)
    assert gain_high_per_in < gain_low_per_in


@pytest.mark.asyncio
async def test_modbus_stats_persistence_and_status_api_timeseries(tmp_path) -> None:
    """Modbus RAM/EEPROM/shadow writes & errors persist in SQLite and render in /api/status + /live."""
    from venuspilot.core.models import DailySummary
    from venuspilot.core.scheduler import QuarterAccumulator, floor_quarter

    settings = Settings()
    settings.storage.db_path = str(tmp_path / "modbus_health.db")
    settings.modbus.dry_run = False
    settings.modbus.host = "192.168.1.50"
    engine = _seed_engine(settings)
    try:
        now = datetime.now(timezone.utc)
        q_cur = floor_quarter(now)
        q_prev = q_cur - timedelta(minutes=15)

        # Seed a prior completed quarter and a prior day summary in SQLite
        engine.storage.upsert_telemetry_15m(
            q_prev,
            modbus_writes=5,
            modbus_eeprom_writes=1,
            modbus_shadow_writes=0,
            modbus_errors=2,
        )
        # Additive upsert in the same quarter MUST sum (5+2=7, 1+0=1, 2+1=3)
        engine.storage.upsert_telemetry_15m(
            q_prev,
            modbus_writes=2,
            modbus_eeprom_writes=0,
            modbus_errors=1,
        )
        prev_day = (now.astimezone(engine.tz) - timedelta(days=1)).strftime("%Y-%m-%d")
        engine.storage.upsert_daily_summary(
            DailySummary(
                day=prev_day,
                base_load_w=400.0,
                pv_factor=0.85,
                measured_rte=0.80,
                charged_kwh=4.0,
                discharged_kwh=3.2,
                savings_eur=0.55,
                pv_pred_kwh=2.0,
                pv_actual_kwh=1.8,
                pv_error_kwh=-0.2,
                mode_switches=6,
                modbus_uptime_pct=99.5,
                balanced_full=False,
                modbus_writes=18,
                modbus_eeprom_writes=3,
                modbus_shadow_writes=0,
                modbus_errors=1,
                bms_glitches=0,
                p1_stale_seconds=0,
            )
        )

        # Simulate live in-progress quarter counters harvested from battery driver
        engine._accumulator = QuarterAccumulator(slot_start=q_cur)
        engine.battery._stats["writes"] = 4
        engine.battery._stats["eeprom_writes"] = 1
        engine.battery._stats["ram_writes"] = 3
        engine.battery._stats["write_errors"] = 1
        engine.battery._stats["drift_events"] = 1

        client = TestClient(create_app(engine, manage_lifecycle=False))
        resp = client.get("/api/status")
        assert resp.status_code == 200
        mh = resp.json()["modbus_health"]
        assert mh["today"]["writes"] == 4
        assert mh["today"]["eeprom_writes"] == 1
        assert mh["today"]["ram_writes"] == 3
        assert mh["today"]["errors"] == 1
        assert mh["today"]["write_errors"] == 1
        assert mh["today"]["drift_events"] == 1

        q_map = {r["slot_start"]: r for r in mh["quarters_24h"]}
        prev_key = q_prev.strftime("%Y-%m-%dT%H:%M:%SZ")
        cur_key = q_cur.strftime("%Y-%m-%dT%H:%M:%SZ")
        assert q_map[prev_key]["writes"] == 7
        assert q_map[prev_key]["eeprom_writes"] == 1
        assert q_map[prev_key]["errors"] == 3
        assert q_map[cur_key]["writes"] == 4
        assert q_map[cur_key]["eeprom_writes"] == 1
        assert q_map[cur_key]["errors"] == 1

        d_map = {r["day"]: r for r in mh["days_14d"]}
        assert d_map[prev_day]["writes"] == 18
        assert d_map[prev_day]["eeprom_writes"] == 3
        assert d_map[prev_day]["errors"] == 1

        live_html = client.get("/live")
        assert live_html.status_code == 200
        assert "modbus-svg" in live_html.text
        assert "svgEl(" not in live_html.text
        assert "innerHTML" not in live_html.text
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_hardcoded_audit_fixes_config_consistency_and_adapter_options() -> None:
    """Verify H1-H10 & adapter options wiring from the hardcoded-variables audit."""
    from venuspilot.adapters.batteries.marstek_venus_e3.driver import MarstekModbusDriver
    from venuspilot.adapters.batteries.simulator.driver import SimulatedBatteryDriver
    from venuspilot.adapters.registry import (
        create_meter_provider,
        create_price_provider,
        create_solar_provider,
    )
    from venuspilot.core.api import OverridePayload
    from venuspilot.core.config import NeutralStrategy, P1BridgeConfig

    # H8: No hardcoded private LAN IP default
    assert P1BridgeConfig().dongle_ws_url == ""

    # H5: OverridePayload aligns with BatteryConfig (up to 20 kW, target_soc >= 0%)
    ov = OverridePayload(mode="CHARGE", charge_power_w=15000, target_soc_pct=5)
    assert ov.charge_power_w == 15000 and ov.target_soc_pct == 5

    # H1: health_check poll_age_s threshold scales with modbus.poll_interval_s
    settings = Settings()
    settings.modbus.poll_interval_s = 120
    engine = _seed_engine(settings)
    try:
        now = datetime.now(timezone.utc)
        engine.last_poll_attempt_at = now - timedelta(seconds=200)
        engine.last_plan_attempt_at = now - timedelta(seconds=60)
        healthy, info = engine.health_check(now_utc=now)
        assert healthy is True and info["poll_age_s"] == pytest.approx(200.0, abs=1.0)
    finally:
        await engine.stop()

    # H4: MarstekModbusDriver scales plausible power bound with BatteryConfig
    s_big = Settings()
    s_big.battery.max_charge_w = 10000
    drv = MarstekModbusDriver(s_big.modbus, s_big.battery)
    assert drv._max_plausible_power_w == 20000

    # H7: SimulatedBatteryDriver derives absorbs_pv_in_hold from neutral_strategy & honors ac_voltage_v
    s_sim = Settings()
    s_sim.modbus.neutral_strategy = NeutralStrategy.FORCE_STANDBY
    sim = SimulatedBatteryDriver(s_sim.battery, balance_cfg=s_sim.modbus, ac_voltage_v=240.0)
    assert sim.capabilities.absorbs_pv_in_hold is False
    tel = await sim.poll()
    assert tel.ac_voltage_v == 240.0

    # 2.2: Adapter options (timeout_s, url, api_key, publish_hour/minute) are honored
    s_opts = Settings()
    s_opts.prices.type = "energyzero_nl"
    s_opts.prices.fallback_type = "entsoe"
    s_opts.prices.day_ahead_publish_hour = 14
    s_opts.prices.day_ahead_publish_minute = 10
    s_opts.prices.options = {"timeout_s": 22.0, "url": "https://example.invalid/prices", "api_key": "k"}
    s_opts.solar.options = {"timeout_s": 19.0, "url": "https://example.invalid/solar", "api_key": "sk"}
    s_opts.meter.options = {"timeout_s": 8.5}

    price_prov = create_price_provider(s_opts)
    assert price_prov.publish_hour == 14 and price_prov.publish_minute == 10
    assert price_prov.primary.timeout_s == 22.0
    assert price_prov.primary.public_url == "https://example.invalid/prices"
    assert price_prov.fallback.api_url == "https://example.invalid/prices"

    solar_prov = create_solar_provider(s_opts)
    assert solar_prov.timeout_s == 19.0
    assert solar_prov.api_url == "https://example.invalid/solar"
    assert solar_prov.api_key == "sk"

    meter_prov = create_meter_provider(s_opts)
    assert meter_prov.timeout_s == 8.5


def test_group_a_b_c_dynamic_calibration_planner_and_safety_fixes() -> None:
    """Verify Group A/B/C fixes: winter min_soc usable capacity, standby min_quarters, soft-balance small PV, glitch band."""
    from venuspilot.core.calibration import calibrate_standby_loss_w, calibrate_usable_capacity_kwh
    from venuspilot.core.config import BatteryConfig, CalibrationConfig
    from venuspilot.core.planner import _pick_soft_balance_slot
    from venuspilot.core.safety import SocGlitchFilter

    # A1: calibrate_usable_capacity_kwh works with winter min_soc_pct=25% (usable 3.20 kWh < 0.65 * 5.12!)
    st = Storage(":memory:")
    try:
        batt_winter = BatteryConfig(nominal_capacity_kwh=5.12, usable_capacity_kwh=3.20, min_soc_pct=25.0, max_soc_pct=100.0)
        cal_cfg = CalibrationConfig()
        t0 = datetime(2026, 12, 20, 16, 0, tzinfo=timezone.utc)
        # 10 quarters discharging 3.10 kWh across 75% SoC swing (100% -> 25%) -> implied 3.10 kWh
        for i in range(10):
            s0 = 100.0 - i * 7.5
            s1 = 100.0 - (i + 1) * 7.5
            st.upsert_telemetry_15m(
                t0 + timedelta(minutes=15 * i),
                grid_avg_w=100.0,
                batt_ac_avg_w=-1240.0,
                soc_start_pct=s0,
                soc_end_pct=s1,
            )
        val, updated = calibrate_usable_capacity_kwh(st, cal_cfg, batt_winter, now_utc=t0 + timedelta(hours=3))
        assert updated is True and val is not None and 3.0 <= val <= 3.3

        # A3: calibrate_standby_loss_w requires >= 8 quarters (2h) by default, ignoring 4-quarter (1h) noisy runs
        st_sb = Storage(":memory:")
        try:
            for i in range(4):
                st_sb.upsert_telemetry_15m(
                    t0 + timedelta(minutes=15 * i),
                    grid_avg_w=300.0,
                    batt_ac_avg_w=0.0,
                    soc_start_pct=60.0 - i * 0.1,
                    soc_end_pct=60.0 - (i + 1) * 0.1,
                )
            _, upd_short = calibrate_standby_loss_w(st_sb, cal_cfg, batt_winter, now_utc=t0 + timedelta(hours=2))
            assert upd_short is False
            for i in range(4, 8):
                st_sb.upsert_telemetry_15m(
                    t0 + timedelta(minutes=15 * i),
                    grid_avg_w=300.0,
                    batt_ac_avg_w=0.0,
                    soc_start_pct=60.0 - i * 0.1,
                    soc_end_pct=60.0 - (i + 1) * 0.1,
                )
            loss_w, upd_long = calibrate_standby_loss_w(st_sb, cal_cfg, batt_winter, now_utc=t0 + timedelta(hours=3))
            assert upd_long is True and loss_w is not None and loss_w > 0.0
        finally:
            st_sb.close()
    finally:
        st.close()

    # A6: _pick_soft_balance_slot uses 0.20 kWh PV surplus when battery only needs 0.16 kWh to reach 100%
    idx = _pick_soft_balance_slot(
        buy_prices=[0.10] * 4 + [0.25] * 4,
        sell_prices=[0.05] * 8,
        pv_surpluses_kwh=[0.0, 0.0, 0.0, 0.0, 0.10, 0.10, 0.0, 0.0],
        e_init=3.94,
        e_max=4.10,
        max_chg_kwh=0.20,
        rte=0.80,
    )
    assert idx == 5

    # A9: SocGlitchFilter with wider confirm_band_pct accepts real fast-charging jump across 3 polls
    gf = SocGlitchFilter(max_jump_pct=15.0, confirm_reads=3, confirm_band_pct=3.5)
    assert gf.filter(50.0) == 50.0
    assert gf.filter(72.0) == 50.0
    assert gf.filter(74.5) == 50.0
    assert gf.filter(77.0) == 77.0


