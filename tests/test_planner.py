"""Tests for the 36-hour LP planner (usable capacity, arbitrage, negative prices, EV, balancing)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from venuspilot.config import BatteryConfig, PlannerConfig, TariffConfig
from venuspilot.models import BatteryMode, CalibrationSnapshot, PriceSlot, PvForecastSlot
from venuspilot.planner import build_plan


def _make_slots(spots: list[float], start: datetime | None = None) -> list[PriceSlot]:
    tariff = TariffConfig()
    t0 = start or datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)
    return [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=spot,
            buy_eur_kwh=tariff.buy_price(spot),
            sell_eur_kwh=tariff.sell_price(spot),
        )
        for i, spot in enumerate(spots)
    ]


def test_usable_capacity_maps_directly_without_double_dod() -> None:
    batt = BatteryConfig(
        nominal_capacity_kwh=5.12,
        usable_capacity_kwh=4.70,
        min_soc_pct=12.0,
        max_soc_pct=100.0,
    )
    assert batt.soc_to_usable_kwh(12.0) == pytest.approx(0.0)
    assert batt.soc_to_usable_kwh(100.0) == pytest.approx(4.70)
    assert batt.soc_to_usable_kwh(56.0) == pytest.approx(2.35)
    assert batt.usable_kwh_to_soc(4.70) == pytest.approx(100.0)
    assert batt.usable_kwh_to_soc(0.0) == pytest.approx(12.0)
    assert batt.usable_kwh_to_soc(batt.soc_to_usable_kwh(73.4)) == pytest.approx(73.4)


def test_planner_arbitrages_large_spread_and_skips_small_spread() -> None:
    batt = BatteryConfig()
    planner_cfg = PlannerConfig()
    cal = CalibrationSnapshot(base_load_w=500.0, pv_factor=0.85, measured_rte=0.80)

    # Large spread: 16 cheap quarters (spot=0.00 -> buy=0.1265), 16 mid (0.15), 16 peak (0.35 -> buy=0.55)
    big_spots = [0.00] * 16 + [0.15] * 16 + [0.35] * 16
    plan = build_plan(
        price_slots=_make_slots(big_spots),
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=planner_cfg,
    )
    cheap_modes = [s.mode for s in plan.slots[:16]]
    peak_modes = [s.mode for s in plan.slots[32:48]]
    assert BatteryMode.LADEN in cheap_modes
    assert BatteryMode.ONTLADEN in peak_modes
    # Target SoC on first LADEN block acts as crash safety net (not blindly 100% if partial charge)
    first_laden = next(s for s in plan.slots[:16] if s.mode == BatteryMode.LADEN)
    assert 12.0 < first_laden.target_soc_pct <= 100.0

    # Small spread: spot 0.10 -> 0.13 (buy 0.2475 -> 0.2838): spread < RTE loss + €0.06 wear
    small_spots = [0.10] * 16 + [0.13] * 16
    plan_small = build_plan(
        price_slots=_make_slots(small_spots),
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=planner_cfg,
    )
    assert all(s.mode != BatteryMode.LADEN for s in plan_small.slots)


def test_planner_handles_extreme_negative_prices_bounded() -> None:
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    # Extreme -0.60 EUR/kWh spot (where buy < sell!) followed by +0.20 peak
    spots = [-0.60] * 8 + [0.20] * 16
    slots = _make_slots(spots, start=t0)
    pv = {
        t0 + timedelta(minutes=15 * i): PvForecastSlot(start_utc=t0 + timedelta(minutes=15 * i), raw_w=2000.0)
        for i in range(8)
    }

    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv,
        current_soc_pct=20.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
    )
    assert len(plan.slots) == 24
    # Must absorb negative-priced energy and discharge at the +0.20 peak
    assert plan.slots[0].expected_soc_pct > 20.0
    assert any(s.mode == BatteryMode.ONTLADEN for s in plan.slots[8:])


def test_planner_before_1305_uses_conservative_terminal_value() -> None:
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    # Remaining 16 quarters of today at flat 0.15 spot (buy = 0.3080, avg = 0.3080, v_end = 0.2480)
    # Since discharging gives 0.3080 - 0.06 = 0.2480 == v_end (minus tie-breaker),
    # battery should NOT dump at average evening price nor grid-charge at average price!
    slots = _make_slots([0.15] * 16)
    plan = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=60.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
        tomorrow_available=False,
    )
    assert plan.horizon_quarters == 16
    assert plan.tomorrow_available is False
    assert plan.terminal_value_eur_kwh == pytest.approx(slots[0].buy_eur_kwh - 0.06, abs=1e-4)
    assert all(s.mode == BatteryMode.NEUTRAAL for s in plan.slots)


def test_planner_ev_pauze_blocks_discharge_but_allows_laden() -> None:
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=500.0, pv_factor=0.85, measured_rte=0.80)

    # Peak first -> normally ONTLADEN, but with ev_charging=True -> EV-PAUZE
    peak_first = _make_slots([0.35] * 8 + [0.05] * 8)
    plan_ev = build_plan(
        price_slots=peak_first,
        pv_forecast={},
        current_soc_pct=80.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
        ev_charging=True,
    )
    assert plan_ev.slots[0].mode == BatteryMode.EV_PAUZE

    # Cheap first -> LADEN must stay LADEN even when EV is charging
    cheap_first = _make_slots([0.00] * 12 + [0.40] * 12)
    plan_cheap_ev = build_plan(
        price_slots=cheap_first,
        pv_forecast={},
        current_soc_pct=15.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
        ev_charging=True,
    )
    assert plan_cheap_ev.slots[0].mode == BatteryMode.LADEN


def test_planner_hard_balance_sets_target_soc_100() -> None:
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    # Flat prices where normal LP would stay NEUTRAAL, but hard balance forces LADEN to 100%
    slots = _make_slots([0.15] * 40)
    plan = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
        balancing_hard=True,
    )
    assert plan.balancing_active is True
    assert plan.slots[0].mode == BatteryMode.LADEN
    assert plan.slots[0].target_soc_pct == 100.0
