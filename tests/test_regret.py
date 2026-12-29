"""Unit tests for offline regret analysis (`src/venuspilot/regret.py`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from venuspilot.core.config import Settings
from venuspilot.core.models import BatteryMode
from venuspilot.core.regret import render_regret_report, run_regret_analysis
from venuspilot.core.storage import Storage


def _seed_day_telemetry(
    storage: Storage,
    *,
    day_local: datetime,
    settings: Settings,
    with_live_battery: bool = False,
) -> None:
    """Insert 96 realistic winter-spread quarters (cheap night, expensive evening, daytime PV)."""
    tariff = settings.tariff
    soc = 20.0
    for q in range(96):
        dt_local = day_local + timedelta(minutes=15 * q)
        dt_utc = dt_local.astimezone(timezone.utc)
        hr = dt_local.hour

        if 1 <= hr < 5:
            spot = 0.04
            planned = BatteryMode.CHARGE
        elif 17 <= hr < 21:
            spot = 0.35
            planned = BatteryMode.DISCHARGE
        else:
            spot = 0.16
            planned = BatteryMode.HOLD

        pv_raw = 800.0 if 10 <= hr < 15 else 0.0
        pv_actual = 720.0 if 10 <= hr < 15 else 0.0  # true_pv_factor = 0.90 vs default 0.85
        house_w = 700.0 if 17 <= hr < 21 else 400.0

        batt_w = 0.0
        soc_start = soc
        if with_live_battery:
            if planned == BatteryMode.CHARGE and soc < 95.0:
                batt_w = 800.0
                soc = min(100.0, soc + 3.0)
            elif planned == BatteryMode.DISCHARGE and soc > 14.0:
                batt_w = -min(house_w, 800.0)
                soc = max(12.0, soc - 3.0)
        grid_w = house_w - pv_actual + batt_w

        storage.upsert_telemetry_15m(
            dt_utc,
            grid_avg_w=grid_w,
            pv_actual_w=pv_actual,
            pv_forecast_raw_w=pv_raw,
            batt_ac_avg_w=batt_w,
            soc_start_pct=soc_start,
            soc_end_pct=soc,
            ev_charging=(hr == 22),
            price_buy_eur=tariff.buy_price(spot),
            price_sell_eur=tariff.sell_price(spot),
            planned_mode=planned.value,
            actual_mode=f"SHADOW:{planned.value}" if not with_live_battery else planned.value,
        )


def test_regret_empty_db_returns_none_and_renders_hint() -> None:
    st = Storage(":memory:")
    try:
        settings = Settings()
        rep = run_regret_analysis(
            st, settings, days=7, now_utc=datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
        )
        assert rep is None
        text = render_regret_report(rep, days=7)
        assert "Insufficient complete days" in text
    finally:
        st.close()


def test_regret_shadow_mode_compares_dumb_planned_and_oracle_and_skips_partial_day() -> None:
    tz = ZoneInfo("Europe/Amsterdam")
    st = Storage(":memory:")
    settings = Settings()
    try:
        # 2 full days + 1 partial outage day (only 10 quarters -> MUST be skipped!)
        _seed_day_telemetry(st, day_local=datetime(2027, 1, 11, 0, 0, tzinfo=tz), settings=settings)
        _seed_day_telemetry(st, day_local=datetime(2027, 1, 12, 0, 0, tzinfo=tz), settings=settings)
        for q in range(10):
            dt_utc = (datetime(2027, 1, 13, 0, 0, tzinfo=tz) + timedelta(minutes=15 * q)).astimezone(
                timezone.utc
            )
            st.upsert_telemetry_15m(
                dt_utc,
                grid_avg_w=400.0,
                pv_actual_w=0.0,
                pv_forecast_raw_w=0.0,
                price_buy_eur=0.25,
                price_sell_eur=0.10,
                planned_mode="HOLD",
            )

        now_utc = datetime(2027, 1, 14, 10, 0, tzinfo=tz).astimezone(timezone.utc)
        rep = run_regret_analysis(st, settings, days=7, now_utc=now_utc)
        assert rep is not None
        assert rep.days_analyzed == 2
        assert rep.days_skipped == 1
        assert rep.quarters_analyzed == 192
        assert rep.live_actual is None  # Shadow mode: batt_ac_avg_w == 0 everywhere

        # Oracle >= VenusPilot planned > Dumb self-consumption on winter arbitrage days
        assert rep.oracle.net_savings_eur >= rep.planned.net_savings_eur - 0.02
        assert rep.planned.net_savings_eur > rep.dumb.net_savings_eur
        assert rep.regret_planned_net_eur >= -0.02

        # PV bias diagnostic: actual 720 W vs predicted 800 * 0.85 = 680 W -> bias +40 W, MAE 40 W
        assert rep.pv_mae_w == pytest.approx(40.0, abs=0.5)
        assert rep.pv_bias_w == pytest.approx(40.0, abs=0.5)
        assert rep.block_load_actual_w["evening_peak"] == pytest.approx(700.0, abs=1.0)
        assert rep.block_load_actual_w["night"] == pytest.approx(400.0, abs=1.0)

        # Lower degradation override (0.00 vs default 0.02) increases oracle net savings cleanly,
        # and higher degradation (0.06) decreases it cleanly.
        rep_low_deg = run_regret_analysis(
            st, settings, days=7, degradation_override=0.00, now_utc=now_utc
        )
        rep_high_deg = run_regret_analysis(
            st, settings, days=7, degradation_override=0.06, now_utc=now_utc
        )
        assert rep_low_deg is not None and rep_high_deg is not None
        assert rep_low_deg.oracle.net_savings_eur > rep.oracle.net_savings_eur > rep_high_deg.oracle.net_savings_eur

        rendered = render_regret_report(rep, days=7)
        assert "1. Self-consumption only" in rendered
        assert "2. VenusPilot (planned modes)" in rendered
        assert "4. Perfect-foresight LP oracle" in rendered
        assert "3. VenusPilot (live metered)" not in rendered
    finally:
        st.close()


def test_regret_live_mode_includes_actual_metered_battery_row() -> None:
    tz = ZoneInfo("Europe/Amsterdam")
    st = Storage(":memory:")
    settings = Settings()
    try:
        _seed_day_telemetry(
            st,
            day_local=datetime(2027, 1, 12, 0, 0, tzinfo=tz),
            settings=settings,
            with_live_battery=True,
        )
        now_utc = datetime(2027, 1, 13, 10, 0, tzinfo=tz).astimezone(timezone.utc)
        rep = run_regret_analysis(st, settings, days=7, now_utc=now_utc)
        assert rep is not None
        assert rep.live_actual is not None
        assert rep.live_actual.charged_kwh > 0.0
        assert rep.live_actual.discharged_kwh > 0.0
        assert rep.regret_live_net_eur is not None
        rendered = render_regret_report(rep, days=7)
        assert "3. VenusPilot (live metered)" in rendered
        assert "Live metered regret" in rendered
    finally:
        st.close()


def test_pr5_regret_estimate_pv_from_forecast_and_contiguous_day_segments(tmp_path) -> None:
    """PR 5: Regret supports --estimate-pv-from-forecast and splits non-contiguous days without SoC teleportation."""
    from venuspilot.core.config import Settings
    from venuspilot.core.regret import run_regret_analysis
    from venuspilot.core.storage import Storage

    settings = Settings()
    storage = Storage(tmp_path / "regret_pr5.db")
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Europe/Amsterdam")
        # Seed Day 1 (Feb 5) and Day 3 (Feb 7) in local time with a 1-day outage gap (Feb 6 missing) and NULL pv_actual_w
        for day_num in (5, 7):
            day_start = datetime(2027, 2, day_num, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
            for i in range(96):
                t = day_start + timedelta(minutes=15 * i)
                is_sun = 36 <= i < 64
                storage.upsert_telemetry_15m(
                    t,
                    grid_avg_w=400.0 if not is_sun else -500.0,
                    pv_actual_w=None,
                    pv_forecast_raw_w=1200.0 if is_sun else 0.0,
                    batt_ac_avg_w=0.0,
                    soc_start_pct=50.0,
                    soc_end_pct=50.0,
                    price_buy_eur=0.20 if i < 60 else 0.40,
                    price_sell_eur=0.08,
                    planned_mode="DISCHARGE",
                )
        now = datetime(2027, 2, 8, 12, 0, 0, tzinfo=timezone.utc)
        # Without estimate_pv_from_forecast: daytime slots skipped -> insufficient coverage -> None
        assert run_regret_analysis(storage, settings, days=7, now_utc=now) is None
        # With estimate_pv_from_forecast=True: both non-contiguous days analyzed cleanly!
        rep = run_regret_analysis(
            storage, settings, days=7, estimate_pv_from_forecast=True, now_utc=now
        )
        assert rep is not None
        assert rep.days_analyzed == 2
        assert rep.quarters_analyzed == 192
    finally:
        storage.close()
