"""Tests for Load Profile 2.0 (battery-coverable load, 24h smoothed growth model, weekday/weekend split,
pure 04:00-07:00 away floor) and Battery Calibration 2.0 (usable_capacity_kwh, standby_loss_w,
standby-compensated RTE, and BMS SoC drift tracking).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from venuspilot.core.calibration import (
    calibrate_load_profile_w,
    calibrate_measured_rte,
    calibrate_standby_loss_w,
    calibrate_usable_capacity_kwh,
    count_idle_hours_in_range,
    record_bms_drift,
)
from venuspilot.core.config import BatteryConfig, CalibrationConfig, PlannerConfig, TariffConfig
from venuspilot.core.models import BatteryMode, PriceSlot
from venuspilot.core.planner import build_plan
from venuspilot.core.storage import Storage

TZ_NL = ZoneInfo("Europe/Amsterdam")


def _seed_day_telemetry(
    storage: Storage,
    local_day: datetime,
    hour_to_w: dict[int, float],
    *,
    spike_hour: int | None = None,
    spike_w: float = 3200.0,
) -> None:
    for q in range(96):
        dt_loc = local_day + timedelta(minutes=15 * q)
        dt_utc = dt_loc.astimezone(timezone.utc)
        w = hour_to_w.get(dt_loc.hour, 500.0)
        if spike_hour is not None and dt_loc.hour == spike_hour and dt_loc.minute < 30:
            w = spike_w
        storage.upsert_telemetry_15m(
            slot_start=dt_utc,
            grid_avg_w=w,
            pv_actual_w=0.0,
            pv_forecast_raw_w=0.0,
            batt_ac_avg_w=0.0,
            soc_start_pct=50.0,
            soc_end_pct=50.0,
            ev_charging=False,
        )


def test_battery_coverable_load_and_pure_away_floor() -> None:
    """Cooking spikes (3200 W) are capped at max_discharge_w (1200 W) in coverable load,
    while away_base_load_w uses quiet 04:00-07:00 P25 (ignoring 02:00 2000 W spikes).
    """
    storage = Storage(":memory:")
    cal_cfg = CalibrationConfig(load_profile_window_days=14, hourly_profile_min_days=7)
    # Seed 4 completed days (below 7d hourly threshold -> 5-block mode)
    now_loc = datetime(2027, 1, 15, 4, 0, tzinfo=TZ_NL)
    hour_map = {h: 400.0 for h in range(24)}
    for h in (0, 1, 2, 3):
        hour_map[h] = 750.0  # noisy early night (00:00-04:00)
    for h in (4, 5, 6):
        hour_map[h] = 360.0  # quiet pre-dawn floor (04:00-07:00)
    for h in range(17, 21):
        hour_map[h] = 600.0  # base evening load

    for d_back in range(1, 5):
        day_loc = datetime(2027, 1, 15 - d_back, 0, 0, tzinfo=TZ_NL)
        _seed_day_telemetry(storage, day_loc, hour_map, spike_hour=18, spike_w=3200.0)

    calibrate_load_profile_w(
        storage,
        cal_cfg,
        max_discharge_w=1200.0,
        now_utc=now_loc.astimezone(timezone.utc),
    )
    snap = storage.load_calibration(cal_cfg)
    assert snap.load_profile_coverable_w is not None
    # Total evening_peak includes the 3200 W cooking spikes -> ~925 W
    # Coverable evening_peak caps those 2 quarters at 1200 W -> ~675 W
    assert snap.load_profile_w["evening_peak"] > 850.0
    assert snap.load_profile_coverable_w["evening_peak"] < 720.0
    assert snap.load_profile_coverable_w["evening_peak"] < snap.load_profile_w["evening_peak"] - 150.0

    # Pure away floor uses 04:00-07:00 P25 (~360 W), NOT the noisy 00:00-07:00 night block (~580 W)!
    assert snap.away_base_load_w == pytest.approx(360.0, abs=5.0)
    assert snap.load_profile_w["night"] > 500.0
    # Hourly profile not yet active at 4 days (< 7)
    assert snap.load_profile_hourly_w is None

    # Verify planner uses coverable load for LP discharge and away_base_load_w when away
    tariff = TariffConfig()
    batt = BatteryConfig(usable_capacity_kwh=4.1, max_charge_w=2500, max_discharge_w=1200)
    t_eve = datetime(2027, 1, 15, 16, 0, tzinfo=timezone.utc)  # 17:00 CET
    slots = [
        PriceSlot(
            start_utc=t_eve + timedelta(minutes=15 * i),
            end_utc=t_eve + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.25,
            buy_eur_kwh=tariff.buy_price(0.25),
            sell_eur_kwh=tariff.sell_price(0.25),
        )
        for i in range(16)
    ]
    plan_home = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=90.0,
        calibration=snap,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        calibration_cfg=cal_cfg,
        tariff_cfg=tariff,
        now_utc=t_eve,
    )
    # Discharged energy per quarter reflects coverable_w (~675 W -> 0.169 kWh), NOT untruncated ~925 W (0.231 kWh)
    dis_slots = [s for s in plan_home.slots if s.mode == BatteryMode.DISCHARGE]
    assert dis_slots
    assert dis_slots[0].discharge_kwh < 0.19

    plan_away = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=90.0,
        calibration=snap,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        calibration_cfg=cal_cfg,
        tariff_cfg=tariff,
        home_state="away",
        now_utc=t_eve,
    )
    assert plan_away.slots[0].base_load_w == pytest.approx(360.0, abs=5.0)


def test_24h_hourly_profile_and_weekday_weekend_split_after_7_days() -> None:
    storage = Storage(":memory:")
    cal_cfg = CalibrationConfig(load_profile_window_days=14, hourly_profile_min_days=7)
    now_loc = datetime(2027, 1, 18, 4, 0, tzinfo=TZ_NL)  # Monday

    for d_back in range(1, 11):  # 10 days -> >= 7 weekdays + >= 2 weekend days
        day_loc = datetime(2027, 1, 18 - d_back, 0, 0, tzinfo=TZ_NL)
        is_we = day_loc.weekday() >= 5
        h_map = {h: (400.0 if h < 7 else 500.0) for h in range(24)}
        h_map[18] = 1400.0 if is_we else 800.0
        _seed_day_telemetry(storage, day_loc, h_map)

    calibrate_load_profile_w(
        storage,
        cal_cfg,
        max_discharge_w=1200.0,
        now_utc=now_loc.astimezone(timezone.utc),
    )
    snap = storage.load_calibration(cal_cfg)
    assert snap.load_profile_hourly_w is not None
    assert "all" in snap.load_profile_hourly_w
    assert "weekday" in snap.load_profile_hourly_w
    assert "weekend" in snap.load_profile_hourly_w
    assert len(snap.load_profile_hourly_w["weekday"]) == 24
    # Weekend 18:00 must be noticeably higher than weekday 18:00
    assert snap.load_profile_hourly_w["weekend"][18] > snap.load_profile_hourly_w["weekday"][18] + 150.0


def test_calibrate_usable_capacity_kwh_from_monotonic_discharge_and_idempotency() -> None:
    storage = Storage(":memory:")
    cal_cfg = CalibrationConfig(usable_capacity_alpha=0.50, usable_capacity_min_soc_swing_pct=45.0)
    batt_cfg = BatteryConfig(nominal_capacity_kwh=5.12, usable_capacity_kwh=4.10, min_soc_pct=15.0, max_soc_pct=100.0)

    # Simulate a true 4.40 kWh usable pack discharging from 95% -> 35% (60% swing out of 85% span)
    # True AC discharged = 4.40 * (60 / 85) = 3.10588 kWh across 12 quarters = 1035.3 W
    t0 = datetime(2027, 1, 14, 17, 0, tzinfo=timezone.utc)
    n_q = 12
    dis_w = (4.40 * (60.0 / 85.0)) / (n_q * 0.25) * 1000.0
    soc_step = 60.0 / n_q
    cum_dis = 10.0
    for i in range(n_q):
        s_start = 95.0 - i * soc_step
        s_end = s_start - soc_step
        cum_dis += dis_w * 0.25 / 1000.0
        storage.upsert_telemetry_15m(
            slot_start=t0 + timedelta(minutes=15 * i),
            grid_avg_w=0.0,
            batt_ac_avg_w=-dis_w,
            soc_start_pct=s_start,
            soc_end_pct=s_end,
            dis_kwh_counter=cum_dis,
        )

    now_utc = t0 + timedelta(hours=5)
    val1, upd1 = calibrate_usable_capacity_kwh(storage, cal_cfg, batt_cfg, now_utc=now_utc)
    assert upd1 is True
    assert val1 is not None
    # EWMA with alpha=0.50: 0.5*4.40 + 0.5*4.10 = 4.25 kWh
    assert val1 == pytest.approx(4.25, abs=0.03)

    # Running again without new swings must be idempotent (never double-counted!)
    val2, upd2 = calibrate_usable_capacity_kwh(storage, cal_cfg, batt_cfg, now_utc=now_utc + timedelta(hours=1))
    assert upd2 is False
    assert val2 == val1


def test_calibrate_standby_loss_w_and_standby_compensated_rte_and_bms_drift() -> None:
    storage = Storage(":memory:")
    cal_cfg = CalibrationConfig(standby_loss_alpha=1.0, rte_alpha=1.0)
    batt_cfg = BatteryConfig(nominal_capacity_kwh=5.12, usable_capacity_kwh=4.10, min_soc_pct=15.0, max_soc_pct=100.0)

    # 8 consecutive quiet HOLD quarters (2 hours) losing 10 W = 0.020 kWh -> dSoC = (0.020 / 4.10) * 85 = 0.4146%
    t0 = datetime(2027, 1, 10, 0, 0, tzinfo=timezone.utc)
    drop_per_q = (0.020 / 4.10) * 85.0 / 8.0
    for i in range(8):
        storage.upsert_telemetry_15m(
            slot_start=t0 + timedelta(minutes=15 * i),
            grid_avg_w=400.0,
            batt_ac_avg_w=0.0,
            soc_start_pct=70.0 - i * drop_per_q,
            soc_end_pct=70.0 - (i + 1) * drop_per_q,
        )

    loss_w, updated = calibrate_standby_loss_w(storage, cal_cfg, batt_cfg, now_utc=t0 + timedelta(hours=3))
    assert updated is True
    assert loss_w == pytest.approx(10.0, abs=0.2)
    assert count_idle_hours_in_range(storage, t0, t0 + timedelta(hours=3)) == pytest.approx(2.0)

    # Standby-compensated RTE: 20 kWh charged, 15.2 kWh discharged, same SoC, 100 idle hours @ 10 W (= 1.0 kWh)
    # Without standby compensation: 15.2 / 20 = 0.76; WITH compensation: (15.2 + 1.0) / 20 = 0.81!
    t_anchor = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    calibrate_measured_rte(
        storage, cal_cfg, batt_cfg,
        current_soc_pct=50.0, current_chg_kwh=100.0, current_dis_kwh=80.0,
        ac_power_w=0, now_utc=t_anchor,
    )
    rte, rte_upd = calibrate_measured_rte(
        storage, cal_cfg, batt_cfg,
        current_soc_pct=50.0, current_chg_kwh=120.0, current_dis_kwh=95.2,
        ac_power_w=0, standby_loss_w=10.0, idle_hours=100.0,
        now_utc=t_anchor + timedelta(days=8),
    )
    assert rte_upd is True
    assert rte == pytest.approx(0.81, abs=1e-3)

    # BMS drift recording at 100% balance
    drift = record_bms_drift(storage, drift_pct=3.45, now_utc=t_anchor + timedelta(days=8))
    assert drift == pytest.approx(3.45)
    snap = storage.load_calibration(cal_cfg)
    assert snap.last_bms_drift_pct == pytest.approx(3.45)
    assert snap.last_bms_drift_at is not None
