"""Tests for SQLite WAL storage (3 tables, INSERT OR IGNORE) and calibration math."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from pydantic import ValidationError

from venuspilot.core.calibration import (
    build_daily_summary,
    calibrate_base_load_w,
    calibrate_load_profile_w,
    calibrate_measured_rte,
    calibrate_pv_factor_for_day,
)
from venuspilot.core.config import BatteryConfig, CalibrationConfig, LoadProfileBlockConfig
from venuspilot.core.storage import Storage


def test_sqlite_has_four_tables_and_preserves_live_15m_rows(tmp_path) -> None:
    db_file = tmp_path / "test.db"
    storage = Storage(db_file)
    try:
        tables = {
            r[0]
            for r in storage._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert tables == {"telemetry_15m", "calibration_state", "daily_summary", "event_log"}

        slot = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        # Live 15m row recorded by VenusPilot (no live PV yet)
        storage.upsert_telemetry_15m(slot, grid_avg_w=312.5, batt_ac_avg_w=-200.0)

        # Hourly Homey Insights grid backfill MUST NOT overwrite live 15m grid_avg_w!
        storage.backfill_insights_grid([(slot, 999.0)])
        row = storage.get_telemetry_range(slot, slot + timedelta(minutes=15))[0]
        assert row["grid_avg_w"] == 312.5

        # PV Insights backfill fills NULL pv_actual_w without touching grid_avg_w
        storage.backfill_pv_15m([(slot, 1450.0)])
        row = storage.get_telemetry_range(slot, slot + timedelta(minutes=15))[0]
        assert row["grid_avg_w"] == 312.5
        assert row["pv_actual_w"] == 1450.0

        # Second PV backfill MUST NOT overwrite existing pv_actual_w
        storage.backfill_pv_15m([(slot, 111.0)])
        row = storage.get_telemetry_range(slot, slot + timedelta(minutes=15))[0]
        assert row["pv_actual_w"] == 1450.0
    finally:
        storage.close()


def test_load_profile_config_validation_rejects_gaps_overlaps_and_midnight_crossing() -> None:
    """5-block load profile validation: must be contiguous [0, 24) with no gap, overlap, or midnight crossing."""
    # Default 5 blocks are valid
    cfg = CalibrationConfig()
    assert [b.name for b in cfg.load_profile_blocks] == [
        "night",
        "morning",
        "afternoon",
        "evening_peak",
        "late_evening",
    ]

    # Midnight crossing (start_hour >= end_hour) fails
    with pytest.raises(ValidationError):
        LoadProfileBlockConfig(name="bad", start_hour=21, end_hour=2, default_w=400, min_w=200, max_w=700)

    # Gap between 7 and 8 fails
    with pytest.raises(ValidationError):
        CalibrationConfig(
            load_profile_blocks=[
                LoadProfileBlockConfig(name="a", start_hour=0, end_hour=7, default_w=400, min_w=200, max_w=700),
                LoadProfileBlockConfig(name="b", start_hour=8, end_hour=24, default_w=450, min_w=200, max_w=1200),
            ]
        )

    # Overlap between 7 and 8 fails
    with pytest.raises(ValidationError):
        CalibrationConfig(
            load_profile_blocks=[
                LoadProfileBlockConfig(name="a", start_hour=0, end_hour=8, default_w=400, min_w=200, max_w=700),
                LoadProfileBlockConfig(name="b", start_hour=7, end_hour=24, default_w=450, min_w=200, max_w=1200),
            ]
        )

    # Incomplete coverage (ends at 23 instead of 24) fails
    with pytest.raises(ValidationError):
        CalibrationConfig(
            load_profile_blocks=[
                LoadProfileBlockConfig(name="a", start_hour=0, end_hour=23, default_w=400, min_w=200, max_w=700),
            ]
        )


def test_load_profile_median_of_daily_means_preserves_cooking_and_filters_outliers() -> None:
    """P50 of 7 daily block means preserves 1h cooking (1200 W) while filtering sauna & dining-out days."""
    from zoneinfo import ZoneInfo

    storage = Storage(":memory:")
    cfg = CalibrationConfig()
    tz = ZoneInfo("Europe/Amsterdam")
    # Run calibration at 2027-01-15 03:15 CET -> completed 7 days = Jan 8..14
    now_utc = datetime(2027, 1, 15, 3, 15, tzinfo=tz).astimezone(timezone.utc)

    for day_offset in range(7):
        day = datetime(2027, 1, 8 + day_offset, 0, 0, tzinfo=tz)
        for q in range(96):
            slot_local = day + timedelta(minutes=15 * q)
            slot_utc = slot_local.astimezone(timezone.utc)
            hr = slot_local.hour
            # Default quiet house load by block
            if 0 <= hr < 7:
                p_house = 360.0
            elif 17 <= hr < 21:
                if day_offset == 0:
                    p_house = 2500.0  # Extreme sauna evening -> filtered out by P50 across 7 days
                elif day_offset == 1:
                    p_house = 380.0   # Dining-out evening -> filtered out by P50 across 7 days
                else:
                    # 5 normal days: 1 cooking hour (18:00-19:00) at 1200 W + 3 quiet hours at 400 W
                    # Arithmetic daily mean = (4*1200 + 12*400) / 16 = 600 W (quarter-median would be 400 W!)
                    p_house = 1200.0 if hr == 18 else 400.0
            elif 12 <= hr < 17:
                p_house = 1200.0      # AC 1200 W (> 800 W max_discharge_w must NOT be clipped!)
            else:
                p_house = 450.0

            # Battery discharging 300 W -> grid = p_house - 300 (batt_ac = -300)
            storage.upsert_telemetry_15m(
                slot_utc,
                grid_avg_w=p_house - 300.0,
                batt_ac_avg_w=-300.0,
                pv_actual_w=0.0,
                pv_forecast_raw_w=0.0,
                ev_charging=False,
            )

    # Also add EV sessions on day 3 late_evening (must be ignored)
    ev_day = datetime(2027, 1, 10, 21, 0, tzinfo=tz)
    for q in range(12):
        storage.upsert_telemetry_15m(
            (ev_day + timedelta(minutes=15 * q)).astimezone(timezone.utc),
            grid_avg_w=7400.0,
            batt_ac_avg_w=0.0,
            pv_actual_w=0.0,
            ev_charging=True,
        )

    profile = calibrate_load_profile_w(storage, cfg, tz_name="Europe/Amsterdam", now_utc=now_utc)
    assert profile["night"] == pytest.approx(360.0, abs=0.5)
    assert profile["evening_peak"] == pytest.approx(600.0, abs=0.5)  # Preserves cooking hour; ignores sauna & dining-out!
    assert profile["afternoon"] == pytest.approx(1200.0, abs=0.5)    # Not capped at 800 W!
    assert profile["morning"] == pytest.approx(450.0, abs=0.5)
    assert profile["late_evening"] == pytest.approx(450.0, abs=0.5)

    # Legacy `base_load_w` in CalibrationSnapshot mirrors `night` (no breaking change on Homey AVD)
    snap = storage.load_calibration(cfg)
    assert snap.base_load_w == pytest.approx(360.0, abs=0.5)
    assert snap.load_profile_w == profile
    storage.close()


def test_load_profile_fallback_to_night_when_daytime_pv_missing_and_default_on_cold_start() -> None:
    """Missing daytime pv_actual_w (< 60% coverage) falls back to calibrated `night`; cold start uses defaults."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Amsterdam")
    cfg = CalibrationConfig()
    now_utc = datetime(2027, 6, 15, 3, 15, tzinfo=tz).astimezone(timezone.utc)

    # 1. Cold start (empty DB, < 3 days everywhere) -> uses block defaults
    st_cold = Storage(":memory:")
    prof_cold = calibrate_load_profile_w(st_cold, cfg, tz_name="Europe/Amsterdam", now_utc=now_utc)
    assert prof_cold == {"night": 400.0, "morning": 450.0, "afternoon": 450.0, "evening_peak": 600.0, "late_evening": 450.0}
    st_cold.close()

    # 2. 5 days where night (dark, pv_raw=0) is valid at 350 W, but daytime pv_actual_w is missing (pv_raw=600 W)
    st = Storage(":memory:")
    for day_offset in range(5):
        day = datetime(2027, 6, 10 + day_offset, 0, 0, tzinfo=tz)
        for q in range(96):
            slot_local = day + timedelta(minutes=15 * q)
            slot_utc = slot_local.astimezone(timezone.utc)
            hr = slot_local.hour
            is_daytime = 7 <= hr < 21
            st.upsert_telemetry_15m(
                slot_utc,
                grid_avg_w=350.0 if not is_daytime else 200.0,
                batt_ac_avg_w=0.0,
                pv_actual_w=None,
                pv_forecast_raw_w=600.0 if is_daytime else 0.0,
                ev_charging=False,
            )

    prof = calibrate_load_profile_w(st, cfg, tz_name="Europe/Amsterdam", now_utc=now_utc)
    assert prof["night"] == pytest.approx(350.0, abs=0.5)
    assert prof["late_evening"] == pytest.approx(350.0, abs=0.5)
    # H5: Uncalibrated daytime/evening blocks (< 60% valid coverage) retain their configured default_w!
    assert prof["morning"] == pytest.approx(450.0, abs=0.5)
    assert prof["afternoon"] == pytest.approx(450.0, abs=0.5)
    assert prof["evening_peak"] == pytest.approx(600.0, abs=0.5)
    st.close()


def test_load_profile_dst_spring_and_autumn_transitions() -> None:
    """DST 23h (spring, 2027-03-28) and 25h (autumn, 2027-10-31) days calibrate cleanly without crash."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Amsterdam")
    cfg = CalibrationConfig()

    for run_day_local, start_day_local in [
        (datetime(2027, 3, 31, 3, 15, tzinfo=tz), datetime(2027, 3, 24, 0, 0, tzinfo=tz)),  # includes 2027-03-28 (23h)
        (datetime(2027, 11, 3, 3, 15, tzinfo=tz), datetime(2027, 10, 27, 0, 0, tzinfo=tz)),  # includes 2027-10-31 (25h)
    ]:
        st = Storage(":memory:")
        cur_utc = start_day_local.astimezone(timezone.utc)
        end_utc = run_day_local.replace(hour=0, minute=0).astimezone(timezone.utc)
        while cur_utc < end_utc:
            hr = cur_utc.astimezone(tz).hour
            w = 340.0 if hr < 7 else (620.0 if 17 <= hr < 21 else 460.0)
            st.upsert_telemetry_15m(cur_utc, grid_avg_w=w, batt_ac_avg_w=0.0, pv_actual_w=0.0, ev_charging=False)
            cur_utc += timedelta(minutes=15)

        prof = calibrate_load_profile_w(st, cfg, tz_name="Europe/Amsterdam", now_utc=run_day_local.astimezone(timezone.utc))
        assert prof["night"] == pytest.approx(340.0, abs=0.5)
        assert prof["evening_peak"] == pytest.approx(620.0, abs=0.5)
        assert prof["afternoon"] == pytest.approx(460.0, abs=0.5)
        st.close()


def test_pv_factor_requires_80pct_daylight_coverage() -> None:
    """Item 15 + 1B.4: requires >=60% full-day forecast coverage AND >=80% daylight pv_actual coverage."""
    from zoneinfo import ZoneInfo

    storage = Storage(":memory:")
    cfg = CalibrationConfig()  # start=0.85, min_coverage=0.80
    tz = ZoneInfo("Europe/Amsterdam")
    day_start = datetime(2026, 12, 18, 0, 0, tzinfo=tz)
    base_t = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)

    # Seed full-day night forecast (0 W) so partial-day guard passes
    for q in range(96):
        storage.upsert_telemetry_15m(
            (day_start + timedelta(minutes=15 * q)).astimezone(timezone.utc),
            pv_forecast_raw_w=0.0,
        )

    # 10 daylight slots, only 5 have pv_actual_w (50% < 80% coverage) -> MUST skip!
    for i in range(10):
        storage.upsert_telemetry_15m(
            base_t + timedelta(minutes=15 * i),
            pv_forecast_raw_w=1000.0,
            pv_actual_w=1000.0 if i < 5 else None,
        )
    factor_half, _, _, _ = calibrate_pv_factor_for_day(
        storage, cfg, "2026-12-18", tz_name="Europe/Amsterdam"
    )
    assert factor_half == pytest.approx(0.85, abs=1e-6)

    # Fill 3 more slots -> 8/10 = 80% coverage -> MUST update!
    for i in range(5, 8):
        storage.upsert_telemetry_15m(
            base_t + timedelta(minutes=15 * i),
            pv_actual_w=1000.0,
        )
    factor_ok, _, _, _ = calibrate_pv_factor_for_day(
        storage, cfg, "2026-12-18", tz_name="Europe/Amsterdam"
    )
    assert factor_ok == pytest.approx(0.865, abs=1e-4)
    storage.close()


def test_pv_factor_ewma_alpha_010_and_daily_summary_pv_columns() -> None:
    from zoneinfo import ZoneInfo

    storage = Storage(":memory:")
    cfg = CalibrationConfig()  # start=0.85, alpha=0.10, clamp [0.50, 1.30]
    tz = ZoneInfo("Europe/Amsterdam")
    day_start = datetime(2026, 12, 18, 0, 0, tzinfo=tz)

    # Seed full day (night = 0 W) so >=60% full-day forecast coverage passes
    for q in range(96):
        storage.upsert_telemetry_15m(
            (day_start + timedelta(minutes=15 * q)).astimezone(timezone.utc),
            pv_forecast_raw_w=0.0,
        )

    # Add 8 sunny quarters: raw = 1000 W (total 2.0 kWh), actual = 1000 W (ratio = 1.00)
    base_t = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    for i in range(8):
        storage.upsert_telemetry_15m(
            base_t + timedelta(minutes=15 * i),
            pv_forecast_raw_w=1000.0,
            pv_actual_w=1000.0,
            batt_ac_avg_w=-400.0,
            price_buy_eur=0.30,
            price_sell_eur=0.10,
        )

    new_factor, pv_pred, pv_actual, pv_error = calibrate_pv_factor_for_day(
        storage, cfg, "2026-12-18", tz_name="Europe/Amsterdam"
    )
    # 0.10 * 1.00 + 0.90 * 0.85 = 0.865
    assert new_factor == pytest.approx(0.865, abs=1e-4)
    assert pv_pred == pytest.approx(2.0 * 0.85, abs=1e-3)
    assert pv_actual == pytest.approx(2.0, abs=1e-3)
    assert pv_error == pytest.approx(2.0 - 1.7, abs=1e-3)

    summary = build_daily_summary(
        storage,
        cfg,
        "2026-12-18",
        pv_pred_kwh=pv_pred,
        pv_actual_kwh=pv_actual,
        pv_error_kwh=pv_error,
    )
    loaded = storage.get_daily_summary("2026-12-18")
    assert loaded is not None
    assert loaded.pv_pred_kwh == summary.pv_pred_kwh
    assert loaded.pv_actual_kwh == pytest.approx(2.0, abs=1e-3)
    assert loaded.pv_error_kwh == pytest.approx(0.3, abs=1e-3)
    storage.close()


def test_measured_rte_fixed_anchor_requires_both_7d_and_15kwh() -> None:
    storage = Storage(":memory:")
    cal_cfg = CalibrationConfig()  # start=0.80, alpha=0.05, min_days=7, min_chg=15.0, clamp [0.74, 0.86]
    batt_cfg = BatteryConfig(usable_capacity_kwh=4.70, min_soc_pct=12.0)  # usable=4.70 across 12..100 (88%)
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

    # 1. Initialize anchor at t0, SoC=50%, chg=100, dis=80 (idle ac_power_w=0)
    rte, updated = calibrate_measured_rte(
        storage,
        cal_cfg,
        batt_cfg,
        current_soc_pct=50.0,
        current_chg_kwh=100.0,
        current_dis_kwh=80.0,
        ac_power_w=0,
        now_utc=t0,
    )
    assert updated is False
    assert rte == 0.80

    # 2. Only 5 days elapsed (even with 20 kWh charged) -> must NOT update or reset anchor
    rte, updated = calibrate_measured_rte(
        storage,
        cal_cfg,
        batt_cfg,
        current_soc_pct=50.0,
        current_chg_kwh=120.0,
        current_dis_kwh=97.0,
        ac_power_w=0,
        now_utc=t0 + timedelta(days=5),
    )
    assert updated is False
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t0

    # 3. 8 days elapsed, only 10 kWh charged -> must NOT update or reset anchor
    rte, updated = calibrate_measured_rte(
        storage,
        cal_cfg,
        batt_cfg,
        current_soc_pct=50.0,
        current_chg_kwh=110.0,
        current_dis_kwh=88.5,
        ac_power_w=0,
        now_utc=t0 + timedelta(days=8),
    )
    assert updated is False
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t0

    # 4. 8 days elapsed AND 20 kWh charged, with SoC increased by +22% (+1.175 kWh AC usable)
    # True window RTE = 0.84 -> delta_dis + 1.175 = 20 * 0.84 = 16.80 -> delta_dis = 15.625
    t_upd = t0 + timedelta(days=8)
    rte, updated = calibrate_measured_rte(
        storage,
        cal_cfg,
        batt_cfg,
        current_soc_pct=72.0,
        current_chg_kwh=120.0,
        current_dis_kwh=80.0 + 15.625,
        ac_power_w=0,
        now_utc=t_upd,
    )
    assert updated is True
    # EWMA: 0.05 * 0.84 + 0.95 * 0.80 = 0.802
    assert rte == pytest.approx(0.802, abs=1e-4)
    # Anchor MUST now be reset to t_upd
    snap = storage.load_calibration(cal_cfg)
    assert snap.rte_anchor_ts == t_upd
    assert snap.rte_anchor_soc == 72.0
    storage.close()


def test_measured_rte_resets_anchor_on_rollback_or_implausible_rte() -> None:
    """Item 16: Negative counter delta or raw_rte outside [0.50, 1.00] resets anchor without updating RTE."""
    storage = Storage(":memory:")
    cal_cfg = CalibrationConfig()
    batt_cfg = BatteryConfig()
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

    # Seed anchor
    calibrate_measured_rte(
        storage,
        cal_cfg,
        batt_cfg,
        current_soc_pct=50.0,
        current_chg_kwh=100.0,
        current_dis_kwh=80.0,
        ac_power_w=0,
        now_utc=t0,
    )

    # delta_chg == 0.0 must NOT reset anchor
    t1 = t0 + timedelta(days=2)
    rte, upd = calibrate_measured_rte(
        storage,
        cal_cfg,
        batt_cfg,
        current_soc_pct=50.0,
        current_chg_kwh=100.0,
        current_dis_kwh=80.0,
        ac_power_w=0,
        now_utc=t1,
    )
    assert upd is False and rte == 0.80
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t0

    # Negative counter rollback -> resets anchor without updating measured_rte
    t2 = t0 + timedelta(days=3)
    rte, upd = calibrate_measured_rte(
        storage,
        cal_cfg,
        batt_cfg,
        current_soc_pct=60.0,
        current_chg_kwh=5.0,
        current_dis_kwh=4.0,
        ac_power_w=0,
        now_utc=t2,
    )
    assert upd is False and rte == 0.80
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t2
    assert storage.load_calibration(cal_cfg).rte_anchor_chg_kwh == 5.0

    # Implausible window raw_rte = 1.15 (> 1.00) after 8d and 20 kWh -> resets anchor, keeps measured_rte=0.80
    t3 = t2 + timedelta(days=8)
    rte, upd = calibrate_measured_rte(
        storage,
        cal_cfg,
        batt_cfg,
        current_soc_pct=60.0,
        current_chg_kwh=25.0,
        current_dis_kwh=27.0,
        ac_power_w=0,
        now_utc=t3,
    )
    assert upd is False and rte == 0.80
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t3
    storage.close()


def test_base_load_filters_outage_null_batt_low_power_and_cold_start_ev_spikes() -> None:
    """Audit 6.1 & 6.3: Excludes p_house < 50W, ignores NULL batt_ac once Modbus exists, caps cold-start EV > 2500W."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Amsterdam")
    storage = Storage(":memory:")
    cfg = CalibrationConfig()
    now = datetime(2027, 1, 15, 3, 15, tzinfo=tz).astimezone(timezone.utc)

    # Part A: Cold start (NO Modbus rows yet) across 4 completed days -> Insights allowed, <50W and >2500W EV filtered!
    rows_cold = []
    for d in range(4):
        day = datetime(2027, 1, 11 + d, 0, 0, tzinfo=tz)
        for q in range(28):  # night 00:00..07:00
            t = (day + timedelta(minutes=15 * q)).astimezone(timezone.utc)
            if q < 22:
                rows_cold.append((t, 380.0))
            elif q < 25:
                rows_cold.append((t, 20.0))     # < 50 W -> ignored
            else:
                rows_cold.append((t, 7400.0))   # > 2500 W unlabeled EV -> ignored
    storage.backfill_insights_grid(rows_cold)
    assert calibrate_base_load_w(storage, cfg, now_utc=now) == pytest.approx(380.0, abs=1.0)

    # Verify backfill_insights_grid also fills grid_avg_w on existing rows where grid_avg_w IS NULL
    t_gap = now - timedelta(hours=1)
    storage.upsert_telemetry_15m(t_gap, pv_forecast_raw_w=0.0, price_buy_eur=0.25)
    storage.backfill_insights_grid([(t_gap, 415.0)])
    gap_row = storage.get_telemetry_range(t_gap, t_gap + timedelta(minutes=15))[0]
    assert gap_row["grid_avg_w"] == 415.0

    # Part B: Once Modbus telemetry exists, NULL batt_ac_avg_w rows (outage backfill at 60W) are ignored!
    storage2 = Storage(":memory:")
    for d in range(4):
        day = datetime(2027, 1, 11 + d, 0, 0, tzinfo=tz)
        for q in range(28):
            t = (day + timedelta(minutes=15 * q)).astimezone(timezone.utc)
            storage2.upsert_telemetry_15m(t, grid_avg_w=450.0, batt_ac_avg_w=0.0, pv_forecast_raw_w=0.0)
    # 3 backfilled outage days with grid=60 W and batt_ac_avg_w=NULL -> MUST NOT drag night down from 450 W!
    outage_rows = [
        ((datetime(2027, 1, 8 + d, 0, 0, tzinfo=tz) + timedelta(minutes=15 * q)).astimezone(timezone.utc), 60.0)
        for d in range(3)
        for q in range(28)
    ]
    storage2.backfill_insights_grid(outage_rows)
    assert calibrate_base_load_w(storage2, cfg, now_utc=now) == pytest.approx(450.0, abs=1.0)
    storage.close()
    storage2.close()


def test_measured_rte_skips_active_charge_or_glitched_soc_and_allows_post_balance() -> None:
    """Audit 6.5: RTE init/update only runs when |AC| <= 50W and soc_is_clean, or force_post_balance=True."""
    storage = Storage(":memory:")
    cal_cfg = CalibrationConfig()
    batt_cfg = BatteryConfig()
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

    # Active 800 W charge -> must NOT initialize anchor
    rte, upd = calibrate_measured_rte(
        storage, cal_cfg, batt_cfg,
        current_soc_pct=54.0, current_chg_kwh=100.0, current_dis_kwh=80.0,
        ac_power_w=800, soc_is_clean=True, now_utc=t0,
    )
    assert upd is False
    assert storage.load_calibration(cal_cfg).rte_anchor_ts is None

    # Glitched SoC (soc_is_clean=False) even at 0 W -> must NOT initialize anchor
    calibrate_measured_rte(
        storage, cal_cfg, batt_cfg,
        current_soc_pct=54.0, current_chg_kwh=100.0, current_dis_kwh=80.0,
        ac_power_w=0, soc_is_clean=False, now_utc=t0,
    )
    assert storage.load_calibration(cal_cfg).rte_anchor_ts is None

    # Idle & clean -> initializes anchor
    calibrate_measured_rte(
        storage, cal_cfg, batt_cfg,
        current_soc_pct=50.0, current_chg_kwh=100.0, current_dis_kwh=80.0,
        ac_power_w=20, soc_is_clean=True, now_utc=t0,
    )
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t0

    # After 8d & 20 kWh while actively discharging (-600 W) -> deferred!
    t1 = t0 + timedelta(days=8)
    rte, upd = calibrate_measured_rte(
        storage, cal_cfg, batt_cfg,
        current_soc_pct=50.0, current_chg_kwh=120.0, current_dis_kwh=96.8,
        ac_power_w=-600, soc_is_clean=True, now_utc=t1,
    )
    assert upd is False and rte == 0.80

    # Direct post-balance (`force_post_balance=True`) -> updates immediately!
    rte, upd = calibrate_measured_rte(
        storage, cal_cfg, batt_cfg,
        current_soc_pct=50.0, current_chg_kwh=120.0, current_dis_kwh=96.8,
        ac_power_w=80, soc_is_clean=True, force_post_balance=True, now_utc=t1,
    )
    assert upd is True
    assert rte == pytest.approx(0.802, abs=1e-4)
    storage.close()


def test_config_drift_clamps_profile_syncs_renamed_night_and_preserves_ev_week_block(caplog) -> None:
    """SIL-4 #5: Loaded profile clamped to new max_w; renamed night->sleep syncs base_load_w; EV week keeps prior block."""
    from zoneinfo import ZoneInfo

    st = Storage(":memory:")
    # Seed old profile with `night` and high `evening_peak=1400 W`
    st.save_load_profile(
        {"night": 410.0, "morning": 1100.0, "afternoon": 1400.0, "evening_peak": 1400.0, "late_evening": 900.0},
        calibrated_blocks=["night", "morning", "afternoon", "evening_peak", "late_evening"],
    )
    st.set_state("base_load_w", value_num=410.0)

    # 1. User renames `night -> sleep` and tightens `max_w=800`
    new_cfg = CalibrationConfig(
        load_profile_blocks=[
            LoadProfileBlockConfig(name="sleep", start_hour=0, end_hour=7, default_w=350.0, min_w=200.0, max_w=600.0),
            LoadProfileBlockConfig(name="morning", start_hour=7, end_hour=12, default_w=400.0, min_w=200.0, max_w=800.0),
            LoadProfileBlockConfig(name="afternoon", start_hour=12, end_hour=17, default_w=400.0, min_w=200.0, max_w=800.0),
            LoadProfileBlockConfig(name="evening_peak", start_hour=17, end_hour=21, default_w=500.0, min_w=200.0, max_w=800.0),
            LoadProfileBlockConfig(name="late_evening", start_hour=21, end_hour=24, default_w=400.0, min_w=200.0, max_w=700.0),
        ]
    )
    snap = st.load_calibration(new_cfg)
    assert snap.load_profile_w["sleep"] == 350.0
    assert snap.base_load_w == 350.0  # Synced with renamed night block (NOT stale 410!)
    assert snap.load_profile_w["morning"] == 800.0
    assert snap.load_profile_w["afternoon"] == 800.0
    assert snap.load_profile_w["evening_peak"] == 800.0
    assert snap.load_profile_w["late_evening"] == 700.0

    # 2. EV-heavy week: 5 of 7 days have ev_charging=True during evening_peak (< 3 valid days)
    # Previously calibrated evening_peak (800 W) MUST be preserved with WARNING instead of dropping to sleep (380 W)!
    tz = ZoneInfo("Europe/Amsterdam")
    now_utc = datetime(2027, 1, 15, 3, 15, tzinfo=tz).astimezone(timezone.utc)
    for d in range(7):
        day = datetime(2027, 1, 8 + d, 0, 0, tzinfo=tz)
        for q in range(96):
            slot_loc = day + timedelta(minutes=15 * q)
            hr = slot_loc.hour
            is_ev = (17 <= hr < 21) and (d < 5)  # 5/7 EV evenings -> only 2 valid days!
            st.upsert_telemetry_15m(
                slot_loc.astimezone(timezone.utc),
                grid_avg_w=380.0 if hr < 7 else 500.0,
                batt_ac_avg_w=0.0,
                pv_actual_w=0.0,
                ev_charging=is_ev,
            )
    with caplog.at_level("WARNING", logger="venuspilot.calibration"):
        prof = calibrate_load_profile_w(st, new_cfg, tz_name="Europe/Amsterdam", now_utc=now_utc)
    assert prof["sleep"] == pytest.approx(380.0, abs=0.5)
    assert prof["evening_peak"] == pytest.approx(800.0, abs=0.5)  # Preserved, NOT dropped to 380 W!
    assert any("preserving previous calibrated value" in r.message for r in caplog.records)
    st.close()


def test_calibration_1b_nan_guards_pv_fail_closed_rte_guards_and_savings_null_grid() -> None:
    """Commit 1B: NaN/Inf guards, 00:00-05:00 PV-null rule, legacy base_load_w fallback, partial-day PV, RTE & savings."""
    from zoneinfo import ZoneInfo

    from venuspilot.core.calibration import _clamp, compute_savings_eur

    # 1. _clamp rejects NaN / Inf explicitly (never silently returns hi!)
    with pytest.raises(ValueError):
        _clamp(float("nan"), 0.0, 1.0)
    with pytest.raises(ValueError):
        _clamp(float("inf"), 0.0, 1.0)

    # 2. compute_savings_eur: grid_avg_w=None during CHARGE conservatively counts full c_kwh as c_grid (NOT free PV!)
    sav_none_grid, chg_kwh, _ = compute_savings_eur(
        [
            {"batt_ac_avg_w": 800.0, "grid_avg_w": None, "price_buy_eur": 0.30, "price_sell_eur": 0.05},
            {"batt_ac_avg_w": float("nan"), "grid_avg_w": 800.0, "price_buy_eur": 0.30, "price_sell_eur": 0.05},
        ]
    )
    assert chg_kwh == pytest.approx(0.20, abs=1e-4)
    assert sav_none_grid == pytest.approx(-0.20 * 0.30, abs=1e-4)

    # 3. calibrate_load_profile_w: pv_actual=None & pv_raw=None fails closed outside 00:00-05:00,
    #    while 00:00-05:00 (20/28 = 71% >= 60%) still calibrates night!
    tz = ZoneInfo("Europe/Amsterdam")
    st = Storage(":memory:")
    cfg = CalibrationConfig()
    now_june = datetime(2027, 6, 15, 3, 15, tzinfo=tz).astimezone(timezone.utc)
    for d in range(4):
        day = datetime(2027, 6, 11 + d, 0, 0, tzinfo=tz)
        for q in range(96):
            t = (day + timedelta(minutes=15 * q)).astimezone(timezone.utc)
            hr = (day + timedelta(minutes=15 * q)).hour
            # 00:00-05:00 = 360 W, 05:00-07:00 = 100 W (would drag night down if not skipped!), midday = 150 W
            w = 360.0 if hr < 5 else (100.0 if hr < 7 else 150.0)
            st.upsert_telemetry_15m(t, grid_avg_w=w, batt_ac_avg_w=0.0, pv_actual_w=None, pv_forecast_raw_w=None)
    prof = calibrate_load_profile_w(st, cfg, tz_name="Europe/Amsterdam", now_utc=now_june)
    assert prof["night"] == pytest.approx(360.0, abs=0.5)  # 05:00-07:00 (100 W) skipped!
    # H5: Daytime blocks skipped (fail-closed) -> retain default_w=450 W (NOT 150 W!)
    assert prof["afternoon"] == pytest.approx(450.0, abs=0.5)
    st.close()

    # 4. Legacy base_load_w fallback keeps night_calibrated=False -> evening_peak keeps default 600 W!
    st_leg = Storage(":memory:")
    st_leg.set_state("base_load_w", value_num=390.0)
    prof_leg = calibrate_load_profile_w(st_leg, cfg, tz_name="Europe/Amsterdam", now_utc=now_june)
    assert prof_leg["night"] == 390.0
    assert prof_leg["evening_peak"] == 600.0  # NOT collapsed to 390 W!
    st_leg.close()

    # 5. calibrate_pv_factor_for_day: partial-day outage (12/96 morning slots) skips; paired pv_error_kwh exact!
    st_pv = Storage(":memory:")
    base_t = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
    for i in range(12):
        st_pv.upsert_telemetry_15m(base_t + timedelta(minutes=15 * i), pv_forecast_raw_w=1000.0, pv_actual_w=1200.0)
    f_partial, _, _, _ = calibrate_pv_factor_for_day(st_pv, cfg, "2026-12-18", tz_name="Europe/Amsterdam")
    assert f_partial == pytest.approx(0.85, abs=1e-6)  # Skipped due to 12/96 < 60% full-day coverage!
    # Fill rest of day with night=0 W + 1 missing daylight pv_actual -> paired error ignores the unpaired slot
    day_start = datetime(2026, 12, 18, 0, 0, tzinfo=tz)
    for q in range(96):
        slot_utc = (day_start + timedelta(minutes=15 * q)).astimezone(timezone.utc)
        if not (base_t <= slot_utc < base_t + timedelta(minutes=15 * 13)):
            st_pv.upsert_telemetry_15m(slot_utc, pv_forecast_raw_w=0.0)
    st_pv.upsert_telemetry_15m(base_t + timedelta(minutes=15 * 12), pv_forecast_raw_w=2000.0, pv_actual_w=None)
    f_ok, pred_all, act_all, err_paired = calibrate_pv_factor_for_day(st_pv, cfg, "2026-12-18", tz_name="Europe/Amsterdam")
    assert f_ok > 0.85
    # Paired raw = 12*0.25 = 3.0 kWh, paired actual = 12*0.30 = 3.6 kWh -> paired err = 3.6 - 3.0*0.85 = +1.05 kWh
    assert pred_all == pytest.approx(3.5 * 0.85, abs=1e-3)
    assert act_all == pytest.approx(3.6, abs=1e-3)
    assert err_paired == pytest.approx(3.6 - 3.0 * 0.85, abs=1e-3)
    st_pv.close()

    # 6. calibrate_measured_rte: ac_power_w=None is NOT calm; force_post_balance does NOT bypass soc_is_clean=False; NaN skipped
    st_rte = Storage(":memory:")
    batt_cfg = BatteryConfig()
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    assert calibrate_measured_rte(
        st_rte, cfg, batt_cfg, current_soc_pct=50.0, current_chg_kwh=10.0, current_dis_kwh=8.0, ac_power_w=None, now_utc=t0
    ) == (0.80, False)
    assert st_rte.load_calibration(cfg).rte_anchor_ts is None

    assert calibrate_measured_rte(
        st_rte, cfg, batt_cfg, current_soc_pct=50.0, current_chg_kwh=10.0, current_dis_kwh=8.0,
        ac_power_w=0, soc_is_clean=False, force_post_balance=True, now_utc=t0
    ) == (0.80, False)
    assert st_rte.load_calibration(cfg).rte_anchor_ts is None

    assert calibrate_measured_rte(
        st_rte, cfg, batt_cfg, current_soc_pct=float("nan"), current_chg_kwh=10.0, current_dis_kwh=8.0,
        ac_power_w=0, soc_is_clean=True, now_utc=t0
    ) == (0.80, False)
    st_rte.close()


def test_storage_schema_migration_backup_7d_retention_and_cli_report(tmp_path) -> None:
    """Commit 3B: Idempotent daily_summary ALTER TABLE migration, WAL-safe backup + 7d retention, and cli.py report."""
    import sqlite3

    from venuspilot.cli import render_report
    from venuspilot.core.config import Settings
    from venuspilot.core.models import DailySummary

    # 1. Create a pre-migration legacy DB WITHOUT modbus_writes / bms_glitches / p1_stale_seconds
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE daily_summary (
            day TEXT PRIMARY KEY,
            base_load_w REAL, pv_factor REAL, measured_rte REAL,
            charged_kwh REAL, discharged_kwh REAL, savings_eur REAL,
            pv_pred_kwh REAL, pv_actual_kwh REAL, pv_error_kwh REAL,
            mode_switches INTEGER, modbus_uptime_pct REAL, balanced_full INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO daily_summary VALUES (
            '2026-12-10', 380.0, 0.88, 0.805, 5.0, 4.0, 1.24, 3.0, 3.1, 0.1, 6, 99.5, 0
        );
        """
    )
    conn.commit()
    conn.close()

    # Open with Storage -> idempotently migrates columns while preserving existing row
    st = Storage(db_file)
    try:
        cols = {
            r["name"] for r in st._conn.execute("PRAGMA table_info(daily_summary)").fetchall()
        }
        assert {"modbus_writes", "bms_glitches", "p1_stale_seconds"} <= cols
        legacy_row = st.get_daily_summary("2026-12-10")
        assert legacy_row is not None
        assert legacy_row.savings_eur == pytest.approx(1.24)
        assert legacy_row.modbus_writes == 0
        assert legacy_row.bms_glitches == 0
        assert legacy_row.p1_stale_seconds == 0

        # Upsert a second day WITH operational counters & verify CLI report gross/net math!
        st.upsert_daily_summary(
            DailySummary(
                day="2026-12-11",
                base_load_w=375.0,
                pv_factor=0.89,
                measured_rte=0.806,
                charged_kwh=6.0,
                discharged_kwh=5.0,
                savings_eur=1.50,
                pv_pred_kwh=4.0,
                pv_actual_kwh=4.2,
                pv_error_kwh=0.2,
                mode_switches=8,
                modbus_uptime_pct=100.0,
                balanced_full=True,
                modbus_writes=14,
                bms_glitches=2,
                p1_stale_seconds=45,
            )
        )
        t_bal = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
        st.set_state("last_full_balance_at", value_text="2026-12-09T12:00:00Z", now_utc=t_bal)

        settings = Settings()
        report = render_report(
            st, settings, days=7, now_utc=datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        )
        assert "Gross (€)" in report
        assert "Net (€)" in report
        assert "2026-12-11" in report
        # Day 2026-12-11: gross +1.50, discharged 5.0 kWh * 0.02 = 0.10 -> net +1.40
        assert "+1.50" in report
        assert "+1.40" in report
        assert "14" in report
        assert "45" in report
        assert "3.0 days ago" in report
        assert "5-block profile" in report

        # 2. WAL-safe backup & 7-day retention pruning (create 9 backups -> keep newest 7, no .tmp left)
        backup_dir = tmp_path / "backups"
        for d_idx in range(1, 10):
            out = st.create_backup(
                backup_dir=backup_dir,
                day_str=f"2026-12-{d_idx:02d}",
                retention_days=7,
            )
            assert out is not None and out.exists()

        kept = sorted(p.name for p in backup_dir.glob("venuspilot-*.db"))
        assert len(kept) == 7
        assert kept[0] == "venuspilot-2026-12-03.db"
        assert kept[-1] == "venuspilot-2026-12-09.db"
        assert list(backup_dir.glob("*.tmp")) == []

        # Verify newest backup is a valid standalone readable SQLite DB containing our rows
        verify_conn = sqlite3.connect(str(backup_dir / kept[-1]))
        try:
            count = verify_conn.execute("SELECT COUNT(*) FROM daily_summary").fetchone()[0]
            assert count == 2
        finally:
            verify_conn.close()
    finally:
        st.close()


def test_commit2_storage_load_calibration_nan_clamping_and_corrupt_iso() -> None:
    """Commit 2E/2G: load_calibration guards & clamps NaN/out-of-range values; _parse_iso handles corrupt timestamps."""
    import math

    from venuspilot.core.storage import _parse_iso

    st = Storage(":memory:")
    cfg = CalibrationConfig()
    try:
        # Inject NaN / Inf / out-of-range values directly into SQLite calibration_state
        st.set_state("pv_factor", value_num=float("nan"))
        st.set_state("measured_rte", value_num=float("inf"))
        st.set_state("base_load_w", value_num=float("nan"))
        st.set_state("last_full_balance_at", value_text="not-a-valid-iso-timestamp")
        st.set_state("rte_anchor_ts", value_text="2027-99-99T99:99:99Z")

        snap = st.load_calibration(cfg)
        assert snap.pv_factor == cfg.pv_factor_default
        assert snap.measured_rte == cfg.rte_default
        assert snap.base_load_w == cfg.night_block.default_w
        assert snap.last_full_balance_at is None
        assert snap.rte_anchor_ts is None
        assert _parse_iso("corrupt-iso") is None

        # Out-of-range finite values are clamped strictly to configured bounds
        st.set_state("pv_factor", value_num=9.99)
        st.set_state("measured_rte", value_num=0.10)
        snap2 = st.load_calibration(cfg)
        assert snap2.pv_factor == cfg.pv_factor_max
        assert snap2.measured_rte == cfg.rte_min
        assert math.isfinite(snap2.pv_factor) and math.isfinite(snap2.measured_rte)

        # calibrate_measured_rte survives even if passed NaN telemetry or clamped snapshot
        rte, upd = calibrate_measured_rte(
            st, cfg, BatteryConfig(),
            current_soc_pct=50.0, current_chg_kwh=10.0, current_dis_kwh=8.0,
            ac_power_w=0, soc_is_clean=True,
        )
        assert upd is False and rte == cfg.rte_min
    finally:
        st.close()


def test_load_profile_recency_weighted_p25_p50_p75_and_export_savings() -> None:
    """Recency-weighted P25/P50/P75 prioritizes recent days, resists 1 outlier, and splits export savings."""
    from zoneinfo import ZoneInfo

    from venuspilot.core.calibration import compute_savings_eur

    st = Storage(":memory:")
    cfg = CalibrationConfig(load_profile_window_days=7, load_profile_recency_half_life_days=5.0)
    tz = ZoneInfo("Europe/Amsterdam")
    now_local = datetime(2027, 7, 20, 3, 15, tzinfo=tz)
    now_utc = now_local.astimezone(timezone.utc)
    try:
        # 7 days: older 4 days afternoon=400W, newest 3 days afternoon=1000W (heatwave shift!),
        # and evening_peak has 1 extreme 2500W sauna on the VERY NEWEST day (must NOT hijack P25/P50/P75!)
        for age_days in range(1, 8):
            d_local = now_local.date() - timedelta(days=age_days)
            day_start = datetime(d_local.year, d_local.month, d_local.day, 0, 0, tzinfo=tz)
            for q in range(96):
                t_local = day_start + timedelta(minutes=15 * q)
                hr = t_local.hour
                if 12 <= hr < 17:
                    load_w = 1000.0 if age_days <= 3 else 400.0
                elif 17 <= hr < 21:
                    load_w = 2500.0 if age_days == 1 else 600.0
                else:
                    load_w = 350.0
                st.upsert_telemetry_15m(
                    t_local.astimezone(timezone.utc),
                    grid_avg_w=load_w,
                    pv_actual_w=0.0,
                    pv_forecast_raw_w=0.0,
                    batt_ac_avg_w=0.0,
                    ev_charging=False,
                )

        prof = calibrate_load_profile_w(st, cfg, tz_name="Europe/Amsterdam", now_utc=now_utc)
        snap = st.load_calibration(cfg)

        # Afternoon: recent 3 days (weight ~55%) pull P50 up to 1000W (faster adaptation than unweighted!)
        aft_q = snap.load_profile_quantiles["afternoon"]
        assert aft_q["p25"] <= aft_q["p50"] <= aft_q["p75"]
        assert aft_q["p50"] > 700.0
        assert aft_q["p75"] == pytest.approx(1000.0, abs=1.0)
        assert prof["afternoon"] == pytest.approx(
            0.25 * aft_q["p25"] + 0.50 * aft_q["p50"] + 0.25 * aft_q["p75"], abs=0.2
        )

        # Evening peak: single newest-day sauna (weight ~20.8% < 25%) does NOT hijack P25 or P50!
        eve_q = snap.load_profile_quantiles["evening_peak"]
        assert eve_q["p25"] == pytest.approx(600.0, abs=1.0)
        assert eve_q["p50"] == pytest.approx(600.0, abs=1.0)
        assert eve_q["p75"] < 1200.0  # Resists jumping all the way to 2500W outlier!

        # Export savings accounting: discharging 800 W while house uses 300 W -> 500 W net export (-500 W grid)
        # House 0.075 kWh valued at buy (€0.50), export 0.125 kWh valued at sell (€0.30)
        rows = [
            {
                "batt_ac_avg_w": -800.0,
                "grid_avg_w": -500.0,
                "price_buy_eur": 0.50,
                "price_sell_eur": 0.30,
            }
        ]
        sav, chg, dis = compute_savings_eur(rows)
        assert chg == 0.0
        assert dis == pytest.approx(0.20, abs=1e-4)
        assert sav == pytest.approx(0.075 * 0.50 + 0.125 * 0.30, abs=1e-4)
    finally:
        st.close()


def test_pv_lag_negative_quarter_noise_does_not_bias_daytime_load_profile() -> None:
    """Symmetric PV lag noise (-20 W / +420 W around true 200 W) cancels out instead of truncating at 50 W."""
    from zoneinfo import ZoneInfo

    st = Storage(":memory:")
    cfg = CalibrationConfig(load_profile_window_days=7, load_profile_min_days=3)
    tz = ZoneInfo("Europe/Amsterdam")
    now_local = datetime(2027, 6, 15, 3, 15, tzinfo=tz)
    now_utc = now_local.astimezone(timezone.utc)
    try:
        for age_days in range(1, 5):
            d_local = now_local.date() - timedelta(days=age_days)
            day_start = datetime(d_local.year, d_local.month, d_local.day, 0, 0, tzinfo=tz)
            for q in range(96):
                t_local = day_start + timedelta(minutes=15 * q)
                if 12 <= t_local.hour < 17:
                    # True house load = 200 W, PV = 2000 W, alternating +-220 W PV sampling lag
                    # Even quarters: p_house = -20 W; odd quarters: p_house = +420 W -> exact mean = 200 W!
                    pv_act = 2000.0
                    grid_w = -2020.0 if (q % 2 == 0) else -1580.0
                else:
                    pv_act = 0.0
                    grid_w = 350.0
                st.upsert_telemetry_15m(
                    t_local.astimezone(timezone.utc),
                    grid_avg_w=grid_w,
                    pv_actual_w=pv_act,
                    pv_forecast_raw_w=pv_act,
                    batt_ac_avg_w=0.0,
                    ev_charging=False,
                )

        prof = calibrate_load_profile_w(st, cfg, tz_name="Europe/Amsterdam", now_utc=now_utc)
        assert prof["afternoon"] == pytest.approx(200.0, abs=1.0)
    finally:
        st.close()


def test_measured_rte_reanchors_after_rte_max_days_without_updating() -> None:
    """A stale >rte_max_days winter window re-anchors cleanly so standby self-discharge never biases RTE."""
    st = Storage(":memory:")
    cfg = CalibrationConfig(rte_min_days=7, rte_max_days=21, rte_min_charged_kwh=15.0)
    batt_cfg = BatteryConfig()
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    try:
        calibrate_measured_rte(
            st, cfg, batt_cfg, current_soc_pct=50.0, current_chg_kwh=10.0, current_dis_kwh=8.0,
            ac_power_w=0, soc_is_clean=True, now_utc=t0,
        )
        # 25 days later (> 21d max), even with 16 kWh charged and low apparent RTE from standby drain -> re-anchor only
        t_late = t0 + timedelta(days=25)
        rte, updated = calibrate_measured_rte(
            st, cfg, batt_cfg, current_soc_pct=50.0, current_chg_kwh=26.0, current_dis_kwh=18.0,
            ac_power_w=0, soc_is_clean=True, now_utc=t_late,
        )
        assert updated is False
        assert rte == pytest.approx(0.80)
        assert st.load_calibration(cfg).rte_anchor_ts == t_late
    finally:
        st.close()


def test_pv_multiplane_nnls_growth_model_fallback_active_and_winter_persistence() -> None:
    """1: 4-plane NNLS growth model stays in fallback on diffuse-only winter, recovers East-West roof on sunny days, and survives gray weeks."""
    from venuspilot.adapters.solar.open_meteo.provider import compute_virtual_plane_irradiances
    from venuspilot.core.calibration import calibrate_pv_multiplane, predict_pv_multiplane_w
    from venuspilot.core.config import PvPlaneConfig

    st = Storage(":memory:")
    cfg = CalibrationConfig(
        pv_multiplane_enabled=True,
        pv_multiplane_min_samples=48,
        pv_multiplane_min_direct_samples=24,
        pv_multiplane_min_morning_samples=8,
        pv_multiplane_min_afternoon_samples=8,
        pv_multiplane_blend_full_samples=96,
        pv_multiplane_ridge_alpha=0.01,
    )
    planes = [PvPlaneConfig(kwp=4.0, tilt=35.0, azimuth=0.0)]  # User misconfigured as 4 kWp South!
    try:
        # 1. Diffuse-only overcast winter (DNI = 0): MUST stay strictly in `fallback` (no collinearity blow-up!)
        t_winter = datetime(2027, 1, 10, 9, 0, tzinfo=timezone.utc)
        for q in range(60):
            ts = t_winter + timedelta(minutes=15 * q)
            st.upsert_telemetry_15m(ts, pv_actual_w=200.0, pv_forecast_raw_w=250.0, dni_w_m2=0.0, dhi_w_m2=100.0)
        st_win = calibrate_pv_multiplane(
            st, cfg, pv_planes=planes, now_utc=t_winter + timedelta(days=2)
        )
        assert st_win["status"] == "fallback"
        assert st_win["blend_weight"] == 0.0
        assert st_win["direct_samples"] == 0

        # 2. Seed 4 sunny June days of true East-West roof (2.0 kWp East + 2.0 kWp West, 0 South, 0 Flat)
        st2 = Storage(":memory:")
        try:
            for d_off in range(4):
                day_base = datetime(2027, 6, 10 + d_off, 5, 0, tzinfo=timezone.utc)
                for q in range(48):  # 05:00..17:00 UTC (07:00..19:00 CEST)
                    ts = day_base + timedelta(minutes=15 * q)
                    dni = 650.0 if (q % 5 != 0) else 80.0
                    dhi = 110.0 if (q % 5 != 0) else 220.0
                    g_e, g_s, g_w, g_f = compute_virtual_plane_irradiances(ts, dni, dhi)
                    true_pv_w = 2.0 * g_e + 2.0 * g_w
                    st2.upsert_telemetry_15m(
                        ts,
                        pv_actual_w=round(true_pv_w, 1),
                        pv_forecast_raw_w=round(4.0 * g_s, 1),  # misconfigured South forecast
                        dni_w_m2=dni,
                        dhi_w_m2=dhi,
                    )

            now_june = datetime(2027, 6, 15, 2, 15, tzinfo=timezone.utc)
            st_sun = calibrate_pv_multiplane(st2, cfg, pv_planes=planes, now_utc=now_june)
            assert st_sun["status"] == "active"
            assert st_sun["blend_weight"] == 1.0
            assert st_sun["condition_number"] is not None and st_sun["condition_number"] < 250.0
            # Recovers East (~2.0 kWp) and West (~2.0 kWp) and drops misconfigured South near 0!
            assert st_sun["weights_kwp"]["east"] == pytest.approx(2.0, abs=0.25)
            assert st_sun["weights_kwp"]["west"] == pytest.approx(2.0, abs=0.25)
            assert st_sun["weights_kwp"]["south"] < 0.35
            assert st_sun["shadow_mae_w"] < st_sun["single_factor_mae_w"]

            # Predict using learned multi-plane model matches true morning East-West generation!
            ts_morn = datetime(2027, 6, 15, 6, 30, tzinfo=timezone.utc)
            g_e, g_s, g_w, _ = compute_virtual_plane_irradiances(ts_morn, 700.0, 100.0)
            pred_w = predict_pv_multiplane_w(
                4.0 * g_s,
                ts_utc=ts_morn,
                dni_w_m2=700.0,
                dhi_w_m2=100.0,
                pv_factor=0.85,
                mp_state=st_sun,
                enabled=True,
            )
            assert pred_w == pytest.approx(2.0 * g_e + 2.0 * g_w, rel=0.10)

            # 3. Survives 90-day retention / gray winter window without losing persisted active weights
            st_later = calibrate_pv_multiplane(
                st2, cfg, pv_planes=planes, now_utc=datetime(2027, 12, 15, 2, 15, tzinfo=timezone.utc)
            )
            assert st_later["status"] == "active"
            assert st_later["blend_weight"] == 1.0
            assert st_later["weights_kwp"]["east"] == pytest.approx(st_sun["weights_kwp"]["east"], abs=1e-3)
        finally:
            st2.close()
    finally:
        st.close()
