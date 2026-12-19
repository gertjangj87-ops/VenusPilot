"""Tests for SQLite WAL storage (3 tables, INSERT OR IGNORE) and calibration math."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from venuspilot.calibration import (
    build_daily_summary,
    calibrate_base_load_w,
    calibrate_measured_rte,
    calibrate_pv_factor_for_day,
)
from venuspilot.config import BatteryConfig, CalibrationConfig
from venuspilot.storage import Storage


def test_sqlite_has_exactly_three_tables_and_preserves_live_15m_rows(tmp_path) -> None:
    db_file = tmp_path / "test.db"
    storage = Storage(db_file)
    try:
        tables = {
            r[0]
            for r in storage._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert tables == {"telemetry_15m", "calibration_state", "daily_summary"}

        slot = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        # Live 15m row recorded by VenusPilot (no live PV yet)
        storage.upsert_telemetry_15m(slot, grid_avg_w=312.5, batt_ac_avg_w=-200.0)

        # Hourly Homey Insights grid backfill MUST NOT overwrite live 15m grid_avg_w!
        storage.backfill_insights_grid([(slot, 999.0)])
        row = storage.get_telemetry_range(slot, slot + timedelta(minutes=15))[0]
        assert row["grid_avg_w"] == 312.5

        # PV Insights backfill fills NULL pv_actual_w without touching grid_avg_w
        storage.backfill_insights_pv([(slot, 1450.0)])
        row = storage.get_telemetry_range(slot, slot + timedelta(minutes=15))[0]
        assert row["grid_avg_w"] == 312.5
        assert row["pv_actual_w"] == 1450.0

        # Second PV backfill MUST NOT overwrite existing pv_actual_w
        storage.backfill_insights_pv([(slot, 111.0)])
        row = storage.get_telemetry_range(slot, slot + timedelta(minutes=15))[0]
        assert row["pv_actual_w"] == 1450.0
    finally:
        storage.close()


def test_base_load_p25_corrects_for_battery_and_excludes_ev() -> None:
    storage = Storage(":memory:")
    cfg = CalibrationConfig()  # default=400, clamp [200, 700], min_samples=48
    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

    # Item 14: 20 quarters (< 48 minimum) keeps default 400 W!
    for i in range(20):
        t = now - timedelta(hours=20) + timedelta(minutes=15 * i)
        storage.upsert_telemetry_15m(
            t,
            grid_avg_w=50.0,
            batt_ac_avg_w=-400.0,  # discharging 400 W -> house = 50 - (-400) = 450 W
            pv_forecast_raw_w=0.0,
            ev_charging=False,
        )
    assert calibrate_base_load_w(storage, cfg, now_utc=now) == 400.0

    # Add 30 more valid quarters (total 50 >= 48) + 10 EV quarters at 7400 W (excluded)
    for i in range(20, 50):
        t = now - timedelta(hours=20) + timedelta(minutes=15 * i)
        storage.upsert_telemetry_15m(
            t,
            grid_avg_w=50.0,
            batt_ac_avg_w=-400.0,
            pv_forecast_raw_w=0.0,
            ev_charging=False,
        )
    for i in range(10):
        t = now - timedelta(hours=4) + timedelta(minutes=15 * i)
        storage.upsert_telemetry_15m(
            t,
            grid_avg_w=7400.0,
            batt_ac_avg_w=0.0,
            pv_forecast_raw_w=0.0,
            ev_charging=True,
        )

    base = calibrate_base_load_w(storage, cfg, now_utc=now)
    assert base == pytest.approx(450.0, abs=1.0)
    storage.close()


def test_pv_factor_requires_80pct_daylight_coverage() -> None:
    """Item 15: < 80% daylight coverage skips pv_factor update; >= 80% updates normally."""
    storage = Storage(":memory:")
    cfg = CalibrationConfig()  # start=0.85, min_coverage=0.80
    base_t = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)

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
    storage = Storage(":memory:")
    cfg = CalibrationConfig()  # start=0.85, alpha=0.10, clamp [0.50, 1.30]

    # Yesterday = 2026-12-18 (CET starts 2026-12-17T23:00Z). Add 8 sunny quarters:
    # raw = 1000 W (total 2.0 kWh), actual = 1000 W (ratio = 1.00)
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
    batt_cfg = BatteryConfig()     # usable=4.70 across 12..100 (88%)
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

    # 1. Initialize anchor at t0, SoC=50%, chg=100, dis=80
    rte, updated = calibrate_measured_rte(
        storage, cal_cfg, batt_cfg, current_soc_pct=50.0, current_chg_kwh=100.0, current_dis_kwh=80.0, now_utc=t0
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
        storage, cal_cfg, batt_cfg, current_soc_pct=50.0, current_chg_kwh=100.0, current_dis_kwh=80.0, now_utc=t0
    )

    # delta_chg == 0.0 must NOT reset anchor
    t1 = t0 + timedelta(days=2)
    rte, upd = calibrate_measured_rte(
        storage, cal_cfg, batt_cfg, current_soc_pct=50.0, current_chg_kwh=100.0, current_dis_kwh=80.0, now_utc=t1
    )
    assert upd is False and rte == 0.80
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t0

    # Negative counter rollback -> resets anchor without updating measured_rte
    t2 = t0 + timedelta(days=3)
    rte, upd = calibrate_measured_rte(
        storage, cal_cfg, batt_cfg, current_soc_pct=60.0, current_chg_kwh=5.0, current_dis_kwh=4.0, now_utc=t2
    )
    assert upd is False and rte == 0.80
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t2
    assert storage.load_calibration(cal_cfg).rte_anchor_chg_kwh == 5.0

    # Implausible window raw_rte = 1.15 (> 1.00) after 8d and 20 kWh -> resets anchor, keeps measured_rte=0.80
    t3 = t2 + timedelta(days=8)
    rte, upd = calibrate_measured_rte(
        storage, cal_cfg, batt_cfg, current_soc_pct=60.0, current_chg_kwh=25.0, current_dis_kwh=27.0, now_utc=t3
    )
    assert upd is False and rte == 0.80
    assert storage.load_calibration(cal_cfg).rte_anchor_ts == t3
    storage.close()
