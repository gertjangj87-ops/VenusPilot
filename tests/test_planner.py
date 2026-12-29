"""Tests for the 36-hour LP planner (usable capacity, arbitrage, negative prices, EV, balancing)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from venuspilot.core.config import BatteryConfig, PlannerConfig, TariffConfig
from venuspilot.core.models import BatteryMode, CalibrationSnapshot, PriceSlot, PvForecastSlot
from venuspilot.core.planner import build_plan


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
    assert BatteryMode.CHARGE in cheap_modes
    assert BatteryMode.DISCHARGE in peak_modes
    # Target SoC on first CHARGE block acts as crash safety net (not blindly 100% if partial charge)
    first_charge = next(s for s in plan.slots[:16] if s.mode == BatteryMode.CHARGE)
    assert 12.0 < first_charge.target_soc_pct <= 100.0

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
    assert all(s.mode != BatteryMode.CHARGE for s in plan_small.slots)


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
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
    )
    assert len(plan.slots) == 24
    # Must absorb negative-priced energy and discharge at the +0.20 peak
    assert plan.slots[0].expected_soc_pct > 20.0
    assert any(s.mode == BatteryMode.DISCHARGE for s in plan.slots[8:])


def test_planner_before_1305_uses_conservative_terminal_value() -> None:
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    # Remaining 16 quarters of today at flat 0.15 spot (buy = 0.3080, avg = 0.3080, v_end = 0.2480)
    # Since discharging gives 0.3080 - 0.06 = 0.2480 == v_end (minus tie-breaker),
    # battery should NOT dump at average evening price nor grid-charge at average price!
    slots = _make_slots([0.15] * 16)
    planner_cfg = PlannerConfig()
    plan = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=60.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=planner_cfg,
        tomorrow_available=False,
    )
    assert plan.horizon_quarters == 16
    assert plan.tomorrow_available is False
    assert plan.terminal_value_eur_kwh == pytest.approx(
        slots[0].buy_eur_kwh - batt.degradation_eur_per_kwh - 2.0 * planner_cfg.tie_breaker_eur_per_kwh,
        abs=1e-4,
    )
    assert all(s.mode != BatteryMode.CHARGE for s in plan.slots)


def test_planner_ev_pause_blocks_discharge_but_allows_charge() -> None:
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=500.0, pv_factor=0.85, measured_rte=0.80)

    # Peak first -> normally DISCHARGE, but with ev_charging=True -> EV_PAUSE
    peak_first = _make_slots([0.35] * 8 + [0.05] * 8)
    plan_ev = build_plan(
        price_slots=peak_first,
        pv_forecast={},
        current_soc_pct=80.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        ev_charging=True,
    )
    assert plan_ev.slots[0].mode == BatteryMode.EV_PAUSE

    # Cheap first (6 cheap quarters = 0.96 kWh < 1.50 kWh peak demand, so all 6 are genuinely needed)
    # -> CHARGE stays CHARGE when ev_block_grid_charging=False (default), and switches to EV_PAUSE when True!
    cheap_first = _make_slots([0.00] * 6 + [0.40] * 12)
    plan_cheap_ev = build_plan(
        price_slots=cheap_first,
        pv_forecast={},
        current_soc_pct=15.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_block_grid_charging=False),
        ev_charging=True,
    )
    assert plan_cheap_ev.slots[0].mode == BatteryMode.CHARGE

    plan_cheap_ev_blocked = build_plan(
        price_slots=cheap_first,
        pv_forecast={},
        current_soc_pct=15.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_block_grid_charging=True),
        ev_charging=True,
    )
    assert plan_cheap_ev_blocked.slots[0].mode == BatteryMode.EV_PAUSE
    assert plan_cheap_ev_blocked.slots[0].target_charge_w == 0


def test_planner_hard_balance_sets_target_soc_100() -> None:
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    # Flat prices where normal LP would stay HOLD, but hard balance forces CHARGE to 100%
    slots = _make_slots([0.15] * 40)
    plan = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        balancing_hard=True,
    )
    assert plan.balancing_active is True
    assert plan.slots[0].mode == BatteryMode.CHARGE
    assert plan.slots[0].target_soc_pct == 100.0


def test_min_arbitrage_margin_blocks_marginal_grid_charge_but_allows_pv_storage() -> None:
    """`min_arbitrage_margin_eur` applies ONLY to grid charging (`c_grid`), NOT PV storage."""
    batt = BatteryConfig(degradation_eur_per_kwh=0.06)
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)

    # Craft exact marginal prices:
    #   cheap buy = 0.240, peak buy = 0.370, RTE = 0.80, deg = 0.06
    #   Without 0.02 margin: 0.240 / 0.80 + 0.06 = 0.360 < 0.370 (marginal profit +0.01 -> charges)
    #   With 0.02 margin:   (0.240 + 0.02) / 0.80 + 0.06 = 0.385 > 0.370 (blocked!)
    #   PV storage with sell = 0.240 (NO margin): 0.240 / 0.80 + 0.06 = 0.360 < 0.370 (allowed!)
    slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.09 if i < 8 else 0.20,
            buy_eur_kwh=0.240 if i < 8 else 0.370,
            sell_eur_kwh=0.240 if i < 8 else 0.220,
        )
        for i in range(16)
    ]

    # 1. Grid-only (no PV) WITH default margin=0.02 -> marginal grid charging is BLOCKED
    plan_grid_blocked = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_arbitrage_margin_eur=0.02),
    )
    assert all(s.mode != BatteryMode.CHARGE for s in plan_grid_blocked.slots)
    assert sum(s.charge_grid_kwh for s in plan_grid_blocked.slots) == pytest.approx(0.0, abs=1e-6)

    # Sanity check: same grid-only scenario with margin=0.00 WOULD grid-charge
    plan_grid_zero_margin = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_arbitrage_margin_eur=0.0),
    )
    assert any(s.mode == BatteryMode.CHARGE for s in plan_grid_zero_margin.slots[:8])

    # 2. Same spread & margin=0.02, WITH PV surplus in cheap slots -> PV storage IS allowed!
    pv = {
        t0 + timedelta(minutes=15 * i): PvForecastSlot(
            start_utc=t0 + timedelta(minutes=15 * i), raw_w=1200.0
        )
        for i in range(8)
    }
    plan_pv = build_plan(
        price_slots=slots,
        pv_forecast=pv,
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_arbitrage_margin_eur=0.02),
    )
    assert sum(s.charge_pv_kwh for s in plan_pv.slots[:8]) > 0.5
    assert sum(s.charge_grid_kwh for s in plan_pv.slots[:8]) == pytest.approx(0.0, abs=1e-6)
    assert any(s.mode == BatteryMode.DISCHARGE for s in plan_pv.slots[8:])


def test_hard_balance_pauses_in_hold_during_peak_and_resumes_charge() -> None:
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)

    # Case 1: Starts IN a peak (slots 0..7 expensive), followed by cheap slots (8..39)
    slots_peak_now = _make_slots([0.35] * 8 + [0.08] * 32, start=t0)
    plan1 = build_plan(
        price_slots=slots_peak_now,
        pv_forecast={},
        current_soc_pct=60.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        balancing_hard=True,
    )
    assert plan1.balancing_active is True
    # Must pause in HOLD during peak (preserving 60% SoC, no discharging!)
    assert all(s.mode == BatteryMode.HOLD for s in plan1.slots[:8])
    assert plan1.slots[7].expected_soc_pct == pytest.approx(60.0, abs=0.2)
    assert "paused" in plan1.slots[0].reason.lower()
    # Must resume CHARGE right after peak and finish to 100%
    assert plan1.slots[8].mode == BatteryMode.CHARGE
    assert plan1.slots[8].target_soc_pct == 100.0
    assert max(s.expected_soc_pct for s in plan1.slots[8:]) >= 99.5

    # Case 2: Cheap -> Peak -> Cheap (charges, holds progress during peak, resumes to 100%)
    slots_mid_peak = _make_slots([0.08] * 6 + [0.35] * 8 + [0.08] * 26, start=t0)
    plan2 = build_plan(
        price_slots=slots_mid_peak,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        balancing_hard=True,
    )
    assert all(s.mode == BatteryMode.CHARGE for s in plan2.slots[:6])
    soc_before_peak = plan2.slots[5].expected_soc_pct
    assert soc_before_peak > 65.0
    assert all(s.mode == BatteryMode.HOLD for s in plan2.slots[6:14])
    assert plan2.slots[13].expected_soc_pct == pytest.approx(soc_before_peak, abs=0.2)
    assert plan2.slots[14].mode == BatteryMode.CHARGE
    assert max(s.expected_soc_pct for s in plan2.slots[14:]) >= 99.5


def test_negative_epex_without_sell_clamp_incentivizes_pv_absorption() -> None:
    """Negative EPEX keeps sell_eur_kwh < 0 (no max(0, ...)) so battery avoids export penalty."""
    tariff = TariffConfig()
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)

    # Spot = -0.10 -> sell = -0.10 (< 0!, Zonnebonus inactive when spot + 0.02 <= 0), buy = +0.0055.
    # Later evening spot = +0.02 -> buy = +0.1507 (net discharge value = 0.0907 > storm-day v_end 0.0665).
    slots = _make_slots([-0.10] * 8 + [0.02] * 16, start=t0)
    assert slots[0].sell_eur_kwh == pytest.approx(-0.10, abs=1e-9)
    assert slots[0].buy_eur_kwh == pytest.approx(tariff.buy_price(-0.10), abs=1e-9)

    pv = {
        t0 + timedelta(minutes=15 * i): PvForecastSlot(
            start_utc=t0 + timedelta(minutes=15 * i), raw_w=1200.0
        )
        for i in range(8)
    }
    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv,
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
    )
    # Absorbs PV surplus to avoid paying -€0.08/kWh export fee, and discharges later
    assert sum(s.charge_pv_kwh for s in plan.slots[:8]) > 1.0
    assert any(s.mode == BatteryMode.DISCHARGE for s in plan.slots[8:])


def test_summer_1800_pv_masking_unmasks_to_discharge() -> None:
    """Summer 18:00: PV=600W > base_load=340W, SoC=98%, buy=0.394 vs cheaper night discharge -> DISCHARGE."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=340.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2027, 7, 12, 16, 0, tzinfo=timezone.utc)  # 18:00 CEST

    # 18:00-19:45: high evening peak (buy=0.394, sell=0.241) with 600 W late summer sun
    # 20:00-01:45: lower night prices (buy=0.30 -> 0.25) with 0 W PV where LP schedules DISCHARGE
    slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.221 if i < 8 else (0.145 if i < 16 else 0.105),
            buy_eur_kwh=0.394 if i < 8 else (0.302 if i < 16 else 0.254),
            sell_eur_kwh=0.241 if i < 8 else (0.165 if i < 16 else 0.125),
        )
        for i in range(32)
    ]
    pv = {
        t0 + timedelta(minutes=15 * i): PvForecastSlot(
            start_utc=t0 + timedelta(minutes=15 * i), raw_w=600.0 if i < 8 else 0.0
        )
        for i in range(32)
    }

    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv,
        current_soc_pct=98.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
    )
    # Even though pv_pred (600 W) >= base_load (340 W) gives net_load=0 in LP,
    # 18:00 buy=0.394 >= min_discharge_price (and SoC=98% >= 95%) -> MUST be DISCHARGE!
    assert plan.slots[0].mode == BatteryMode.DISCHARGE
    assert all(s.mode == BatteryMode.DISCHARGE for s in plan.slots[:8])

    # Midday cheaper solar (buy=0.250 vs evening 0.350 -> not cheap enough to grid-charge,
    # and cheaper than evening discharge at SoC=60% < 95%) must stay HOLD (protected for evening!)
    cheap_midday_slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.102 if i < 8 else 0.185,
            buy_eur_kwh=0.250 if i < 8 else 0.350,
            sell_eur_kwh=0.122 if i < 8 else 0.205,
        )
        for i in range(24)
    ]
    plan_midday = build_plan(
        price_slots=cheap_midday_slots,
        pv_forecast=pv,
        current_soc_pct=60.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
    )
    assert plan_midday.slots[0].mode == BatteryMode.HOLD


def test_soft_balance_short_horizon_never_infeasible() -> None:
    """Item 1: Soft-balance uses slack `s >= 0` so a short 4h horizon from 12% SoC never fails."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    # 4 hours = 16 quarters (max gain = 16 * 0.16 = 2.56 kWh < 4.70 kWh needed for 100%)
    slots = _make_slots([0.15] * 16)
    plan = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        balancing_soft=True,
    )
    assert plan.balancing_active is True
    assert len(plan.slots) == 16
    assert any(s.mode == BatteryMode.CHARGE for s in plan.slots)
    assert plan.slots[-1].expected_soc_pct > 50.0

    # At SoC=99.5% during soft balance (off-peak, no PV surplus), hold CHARGE to finish 10m taper
    plan_taper = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=99.5,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        balancing_soft=True,
    )
    assert plan_taper.slots[0].mode == BatteryMode.CHARGE
    assert plan_taper.slots[0].target_soc_pct == 100.0


def test_extreme_negative_buy_price_forbids_simultaneous_discharge() -> None:
    """Item 2: At p_buy = -0.45 EUR/kWh (below -0.349 threshold), d_t == 0 and SoC stays pure."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=600.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2027, 5, 1, 11, 0, tzinfo=timezone.utc)
    # First 8 slots at extreme negative buy = -0.45 EUR/kWh, followed by peak 0.35
    slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=-0.476 if i < 8 else 0.185,
            buy_eur_kwh=-0.45 if i < 8 else 0.35,
            sell_eur_kwh=-0.456 if i < 8 else 0.205,
        )
        for i in range(16)
    ]
    plan = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
    )
    # Simultaneous discharge MUST be zero on all extreme-negative slots!
    assert all(s.discharge_kwh == pytest.approx(0.0, abs=1e-9) for s in plan.slots[:8])
    assert plan.slots[0].mode == BatteryMode.CHARGE
    assert plan.slots[0].expected_soc_pct > 50.0
    assert 50.0 < plan.slots[0].target_soc_pct <= 100.0


def test_pv_unmasking_when_net_load_below_threshold_and_pv_positive() -> None:
    """Item 3: base_load=400W, pv_pred=350W (net=50W < 100W threshold), SoC=80%, buy=0.39 -> DISCHARGE."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2027, 7, 12, 16, 0, tzinfo=timezone.utc)

    slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.218 if i < 8 else 0.120,
            buy_eur_kwh=0.390 if i < 8 else 0.272,
            sell_eur_kwh=0.238 if i < 8 else 0.140,
        )
        for i in range(24)
    ]
    pv = {
        t0 + timedelta(minutes=15 * i): PvForecastSlot(
            start_utc=t0 + timedelta(minutes=15 * i), raw_w=350.0 if i < 8 else 0.0
        )
        for i in range(24)
    }

    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv,
        current_soc_pct=80.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
    )
    assert plan.slots[0].mode == BatteryMode.DISCHARGE
    assert all(s.mode == BatteryMode.DISCHARGE for s in plan.slots[:8])


def test_full_day_v_end_has_zero_intraday_drift_and_no_end_of_horizon_phantom_charge() -> None:
    """Audit 2.1a & 2.1b: Full-day anchored conservative v_end prevents intraday drift and phantom charging."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    tariff = TariffConfig()

    # 1. Full 96-slot winter day (cheap night 0.08, expensive evening 0.30)
    t_day = datetime(2027, 1, 12, 23, 0, tzinfo=timezone.utc)  # 00:00 CET on 2027-01-13
    day_spots = [0.08] * 32 + [0.16] * 32 + [0.30] * 20 + [0.12] * 12
    full_day = _make_slots(day_spots, start=t_day)

    v_00 = build_plan(
        price_slots=full_day[0:],
        day_reference_slots=full_day,
        pv_forecast={},
        current_soc_pct=40.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        tariff_cfg=tariff,
        tomorrow_available=False,
    ).terminal_value_eur_kwh
    v_13 = build_plan(
        price_slots=full_day[52:],  # 13:00 CET (remaining 44 slots)
        day_reference_slots=full_day,
        pv_forecast={},
        current_soc_pct=40.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        tariff_cfg=tariff,
        tomorrow_available=False,
    ).terminal_value_eur_kwh
    v_22 = build_plan(
        price_slots=full_day[88:],  # 22:00 CET (remaining 8 slots)
        day_reference_slots=full_day,
        pv_forecast={},
        current_soc_pct=40.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        tariff_cfg=tariff,
        tomorrow_available=False,
    ).terminal_value_eur_kwh
    assert v_00 == pytest.approx(v_13, abs=1e-9)
    assert v_00 == pytest.approx(v_22, abs=1e-9)

    # 2. End-of-horizon phantom grid charging check (2.1b):
    # 28h expensive (buy=0.45) followed by 6h cheap (buy=0.18 > fixed_buy_floor 0.1265) with NO peak after!
    t0 = datetime(2027, 1, 12, 14, 0, tzinfo=timezone.utc)
    eoh_slots = []
    for k in range(34 * 4):
        buy = 0.45 if k < 28 * 4 else 0.18
        spot = (buy - 0.1265) / 1.21
        eoh_slots.append(
            PriceSlot(
                start_utc=t0 + timedelta(minutes=15 * k),
                end_utc=t0 + timedelta(minutes=15 * (k + 1)),
                spot_eur_kwh=spot,
                buy_eur_kwh=buy,
                sell_eur_kwh=spot + 0.02,
            )
        )
    plan_eoh = build_plan(
        price_slots=eoh_slots,
        day_reference_slots=eoh_slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        tariff_cfg=tariff,
        tomorrow_available=True,
    )
    assert all(s.mode != BatteryMode.CHARGE for s in plan_eoh.slots[-24:])

    # 3. Negative spot at end of horizon (< fixed_buy_floor 0.1265) STILL charges and v_end does NOT collapse to 0!
    storm_slots = _make_slots([-0.10] * 96, start=t_day)
    plan_storm = build_plan(
        price_slots=storm_slots,
        day_reference_slots=storm_slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        tariff_cfg=tariff,
    )
    assert plan_storm.terminal_value_eur_kwh >= 0.0
    # Negative buy price 0.0055 < fixed_buy_floor 0.1265 -> charging allowed even on negative day
    storm_mixed = _make_slots([0.15] * 72 + [-0.08] * 24, start=t_day)
    plan_storm_mixed = build_plan(
        price_slots=storm_mixed,
        day_reference_slots=storm_mixed,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        tariff_cfg=tariff,
    )
    assert plan_storm_mixed.terminal_value_eur_kwh > 0.15
    assert any(s.mode == BatteryMode.CHARGE for s in plan_storm_mixed.slots[-24:])


def test_short_evening_horizon_uses_full_day_peak_reference() -> None:
    """Audit 2.2b: 20:00-00:00 horizon with full-day ref does not falsely mark cheap 20:00 as peak."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    t_day = datetime(2027, 1, 12, 23, 0, tzinfo=timezone.utc)  # 00:00 CET
    # High daytime/evening peak (0.40 at 17:00-19:45), cheap late evening (0.10 at 20:00-20:45, 0.08 at 21:00-23:45)
    spots = [0.15] * 68 + [0.40] * 12 + [0.10] * 4 + [0.08] * 12
    full_day = _make_slots(spots, start=t_day)

    # At 20:00 CET (remaining 16 slots = 4h), 20:00 (0.10) is cheap vs full day (mean ~0.17, P75 ~0.15)
    plan = build_plan(
        price_slots=full_day[80:],
        day_reference_slots=full_day,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        balancing_hard=True,
        tomorrow_available=False,
    )
    # Must NOT pause hard balance at 20:00!
    assert plan.slots[0].mode == BatteryMode.CHARGE


def test_min_charge_block_quarters_suppresses_isolated_noise_spike_only() -> None:
    """Audit 1.1a: Isolated 1-quarter CHARGE noise dip is suppressed unless continuing CHARGE or negative spot."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    # Single 1-quarter dip (0.01) surrounded by 0.06, followed by peak 0.35 -> LP wants 1q at t=0
    spots = [0.01] + [0.06] * 15 + [0.35] * 4
    slots = _make_slots(spots)

    # Starting fresh from HOLD -> isolated 1-quarter CHARGE suppressed to HOLD!
    plan_fresh = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=85.0,  # Only ~1 quarter needed to cover small peak
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_charge_block_quarters=2, single_quarter_charge_min_spread_eur=0.50),
        prev_mode=BatteryMode.HOLD,
    )
    assert plan_fresh.slots[0].mode == BatteryMode.HOLD

    # Continuing an existing CHARGE block (prev_mode=CHARGE) -> allowed!
    plan_cont = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_charge_block_quarters=2),
        prev_mode=BatteryMode.CHARGE,
    )
    assert plan_cont.slots[0].mode == BatteryMode.CHARGE

    # Genuinely negative spot (spot=-0.05 -> buy=0.066 < fixed_buy_floor 0.1265) -> 1q CHARGE allowed!
    neg_spots = [-0.05] + [0.06] * 15 + [0.35] * 4
    plan_neg = build_plan(
        price_slots=_make_slots(neg_spots),
        pv_forecast={},
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_charge_block_quarters=2, single_quarter_charge_min_spread_eur=0.50),
        prev_mode=BatteryMode.HOLD,
    )
    assert plan_neg.slots[0].mode == BatteryMode.CHARGE


def test_mode_hysteresis_holds_hold_discharge_without_overriding_safety() -> None:
    """Audit 2.4: Cutoff hysteresis prevents HOLD<->DISCHARGE chatter but never overrides EV/min_soc."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    t0 = datetime(2027, 1, 12, 12, 0, tzinfo=timezone.utc)
    # Slot 0 is barely above cutoff (~0.270), followed by mix of HOLD (0.260) and DISCHARGE (0.280)
    buys = [0.272] + [0.260] * 12 + [0.280] * 12
    slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=(b - 0.1265) / 1.21,
            buy_eur_kwh=b,
            sell_eur_kwh=(b - 0.1265) / 1.21 + 0.02,
        )
        for i, b in enumerate(buys)
    ]

    # Without hysteresis: LP wants DISCHARGE on slot 0 (0.272 > 0.260, enough charge for 13 slots)
    plan_no_hyst = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=45.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.0),
        prev_mode=BatteryMode.HOLD,
    )
    assert plan_no_hyst.slots[0].mode == BatteryMode.DISCHARGE

    # With 0.015 hysteresis and prev_mode=HOLD: |0.272 - 0.270| = 0.002 < 0.015 -> stays HOLD!
    plan_hyst = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=45.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.015),
        prev_mode=BatteryMode.HOLD,
    )
    assert plan_hyst.slots[0].mode == BatteryMode.HOLD
    assert "hysteresis" in plan_hyst.slots[0].reason.lower()

    # Never overrides min_soc (12% stays HOLD even if prev_mode=DISCHARGE) or EV_PAUSE
    plan_empty = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.015),
        prev_mode=BatteryMode.DISCHARGE,
    )
    assert plan_empty.slots[0].mode == BatteryMode.HOLD

    plan_ev = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=45.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.015),
        prev_mode=BatteryMode.DISCHARGE,
        ev_charging=True,
    )
    assert plan_ev.slots[0].mode == BatteryMode.EV_PAUSE


def test_pv_unmasked_reason_distinguishes_surplus_charging_from_deficit() -> None:
    """Audit 1.2b: Summer 16:00 with PV surplus says 'PV charging + standby', not misleading discharge text."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=340.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2027, 7, 12, 14, 0, tzinfo=timezone.utc)
    slots = _make_slots([0.22] * 4 + [0.15] * 20, start=t0)
    pv = {
        t0 + timedelta(minutes=15 * i): PvForecastSlot(
            start_utc=t0 + timedelta(minutes=15 * i), raw_w=800.0 if i < 2 else (300.0 if i < 4 else 0.0)
        )
        for i in range(24)
    }
    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv,
        current_soc_pct=96.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
    )
    # Slot 0: PV 800 W > 340 W (surplus charging)
    assert plan.slots[0].mode == BatteryMode.DISCHARGE
    assert "pv charging + standby" in plan.slots[0].reason.lower()
    # Slot 2: PV 300 W < 340 W (small net deficit < 100 W threshold)
    assert plan.slots[2].mode == BatteryMode.DISCHARGE
    assert "covering peak demand with solar" in plan.slots[2].reason.lower()


def test_planner_per_slot_load_profile_charges_more_for_evening_peak_and_afternoon_ac() -> None:
    """5-block load profile uses higher L_t in evening_peak & afternoon (AC) and charges more when spread pays."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Amsterdam")
    batt = BatteryConfig()
    # Full winter day (00:00..23:45 CET): cheap midday 12:00-17:00 (spot=0.02), expensive evening 17:00-21:00 (spot=0.35)
    t0_local = datetime(2027, 1, 15, 0, 0, tzinfo=tz)
    spots = []
    for q in range(96):
        hr = q // 4
        if 12 <= hr < 17:
            spots.append(0.02)
        elif 17 <= hr < 21:
            spots.append(0.35)
        else:
            spots.append(0.08)
    slots = _make_slots(spots, start=t0_local.astimezone(timezone.utc))

    # Compare flat 400 W vs 5-block profile with 800 W evening_peak
    cal_flat = CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80)
    cal_prof = CalibrationSnapshot(
        base_load_w=400.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={
            "night": 400.0,
            "morning": 450.0,
            "afternoon": 450.0,
            "evening_peak": 800.0,
            "late_evening": 450.0,
        },
    )
    plan_flat = build_plan(
        price_slots=slots,
        day_reference_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal_flat,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
    )
    plan_prof = build_plan(
        price_slots=slots,
        day_reference_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal_prof,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
    )
    chg_flat = sum(s.charge_grid_kwh for s in plan_flat.slots)
    chg_prof = sum(s.charge_grid_kwh for s in plan_prof.slots)
    assert chg_prof >= chg_flat + 0.45
    # Verify per-slot base_load_w matches block hours (02:00=400, 14:00=450, 19:00=800)
    assert plan_prof.slots[8].base_load_w == 400.0
    assert plan_prof.slots[56].base_load_w == 450.0
    assert plan_prof.slots[76].base_load_w == 800.0

    # Summer AC scenario: afternoon = 1300 W eats into 1400 W PV -> only 100 W PV surplus left
    # so planner grid-charges during cheap midday dip (spot=0.00) for evening peak (spot=0.35)!
    t_sum = datetime(2027, 7, 15, 12, 0, tzinfo=tz).astimezone(timezone.utc)
    sum_spots = [0.00] * 20 + [0.35] * 16  # 12:00-17:00 cheap, 17:00-21:00 peak
    sum_slots = _make_slots(sum_spots, start=t_sum)
    sum_pv = {
        sum_slots[i].start_utc: PvForecastSlot(start_utc=sum_slots[i].start_utc, raw_w=1400.0 if i < 20 else 0.0)
        for i in range(36)
    }
    cal_no_ac = CalibrationSnapshot(
        base_load_w=350.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={"night": 350.0, "morning": 400.0, "afternoon": 400.0, "evening_peak": 700.0, "late_evening": 400.0},
    )
    cal_ac = CalibrationSnapshot(
        base_load_w=350.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={"night": 350.0, "morning": 400.0, "afternoon": 1300.0, "evening_peak": 700.0, "late_evening": 400.0},
    )
    plan_no_ac = build_plan(
        price_slots=sum_slots, pv_forecast=sum_pv, current_soc_pct=12.0,
        calibration=cal_no_ac, battery_cfg=batt, planner_cfg=PlannerConfig(),
    )
    plan_ac = build_plan(
        price_slots=sum_slots, pv_forecast=sum_pv, current_soc_pct=12.0,
        calibration=cal_ac, battery_cfg=batt, planner_cfg=PlannerConfig(),
    )
    # Without AC: 1000 W PV surplus easily fills battery for free (0 kWh grid charge!)
    assert sum(s.charge_grid_kwh for s in plan_no_ac.slots[:20]) == pytest.approx(0.0, abs=1e-6)
    # With 1300 W AC: only 100 W PV surplus left -> MUST grid-charge in cheap midday dip!
    assert sum(s.charge_grid_kwh for s in plan_ac.slots[:20]) > 2.0
    assert plan_ac.slots[0].base_load_w == 1300.0


def test_pass25_hysteresis_immune_to_empty_battery_and_pv_unmasked_cutoff_inversion() -> None:
    """SIL-4 #1: Empty-battery 0.48 HOLD & PV-unmasked 0.23 DISCHARGE must NOT poison Pass 2.5 cutoff."""
    from venuspilot.core.config import CalibrationConfig

    batt = BatteryConfig()
    ccfg = CalibrationConfig()
    t0 = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    cal = CalibrationSnapshot(
        base_load_w=400.0,
        pv_factor=0.85,
        measured_rte=0.80,
        load_profile_w={b.name: 800.0 for b in ccfg.load_profile_blocks},
    )
    buy_seq = [0.355] + [0.23] * 4 + [0.35] * 4 + [0.48] * 28 + [0.20] * 12
    pv_map = {}
    slots = []
    for i, b in enumerate(buy_seq):
        st = t0 + timedelta(minutes=15 * i)
        spot = (b - 0.1265) / 1.21
        slots.append(PriceSlot(st, st + timedelta(minutes=15), spot, b, spot + 0.02))
        if 1 <= i <= 4:
            pv_map[st] = PvForecastSlot(st, 2500.0)

    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv_map,
        current_soc_pct=98.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.015),
        calibration_cfg=ccfg,
        prev_mode=BatteryMode.HOLD,
        now_utc=t0,
    )
    # Without poisoned cutoff=0.355, slot[0] MUST follow LP choice DISCHARGE (not falsely held in HOLD!)
    assert plan.slots[0].mode == BatteryMode.DISCHARGE


def test_v_end_storm_day_stays_positive_and_uses_cached_full_day_fallback() -> None:
    """SIL-4 #2: Storm day (avg=0.05) stays > 0 via fixed_buy_floor; incomplete day uses cached full-day prices."""
    from venuspilot.core.planner import _compute_terminal_value

    t0 = datetime(2027, 1, 10, 0, 0, tzinfo=timezone.utc)
    storm_slots = [
        PriceSlot(t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * (i + 1)), -0.063, 0.05, -0.043)
        for i in range(96)
    ]
    v_storm = _compute_terminal_value(
        storm_slots,
        reference_slots=storm_slots,
        tz_name="Europe/Amsterdam",
        degradation=0.06,
        min_arbitrage_margin=0.02,
        rte=0.80,
        fixed_buy_floor=0.1265,
    )
    # max(0.05, 0.1265) - 0.06 - 2 * 0.001 = 0.0645 > 0.0!
    assert v_storm == pytest.approx(0.0645, abs=1e-4)

    # Incomplete horizon (16 evening slots at 0.40) uses cached full-day prices (avg 0.25) when provided
    short_evening = [
        PriceSlot(t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * (i + 1)), 0.23, 0.40, 0.25)
        for i in range(16)
    ]
    v_cached = _compute_terminal_value(
        short_evening,
        reference_slots=short_evening,
        cached_full_day_prices=[0.25] * 96,
        tz_name="Europe/Amsterdam",
        degradation=0.06,
        min_arbitrage_margin=0.02,
        rte=0.80,
        fixed_buy_floor=0.1265,
    )
    assert v_cached == pytest.approx(0.188, abs=1e-4)


def test_suppressed_charge_spike_never_flipped_to_discharge_by_pass2_or_pass25() -> None:
    """SIL-4 #3: Suppressed 1-quarter CHARGE at t=0 MUST stay HOLD (never flipped to DISCHARGE)."""
    from venuspilot.core.config import CalibrationConfig

    t0 = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    ccfg = CalibrationConfig()
    buy_l = [0.18] + [0.25] * 4 + [0.50] * 24
    pv_m = {t0: PvForecastSlot(t0, 412.0)}
    slots = [
        PriceSlot(
            t0 + timedelta(minutes=15 * i),
            t0 + timedelta(minutes=15 * (i + 1)),
            (b - 0.1265) / 1.21,
            b,
            (b - 0.1265) / 1.21 + 0.02,
        )
        for i, b in enumerate(buy_l)
    ]
    cal = CalibrationSnapshot(
        base_load_w=400.0,
        pv_factor=0.85,
        measured_rte=0.80,
        load_profile_w={b.name: 400.0 for b in ccfg.load_profile_blocks},
    )
    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv_m,
        current_soc_pct=96.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(min_charge_block_quarters=2, single_quarter_charge_min_spread_eur=0.50),
        calibration_cfg=ccfg,
        prev_mode=BatteryMode.HOLD,
        now_utc=t0,
    )
    # Suppressed 1-quarter CHARGE spike stays HOLD with 0.0 grid charge and no phantom SoC rise!
    assert plan.slots[0].charge_grid_kwh == 0.0
    assert plan.slots[0].expected_soc_pct == pytest.approx(96.0, abs=0.1)
    assert plan.slots[0].mode == BatteryMode.HOLD


def test_epex_gaps_forward_fill_small_truncate_large_and_drop_non_finite() -> None:
    """SIL-4 #4: 1-2q gaps forward-filled (not merged across gap); >=3q gap truncates horizon; NaN dropped."""
    t0 = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    tariff = TariffConfig()

    # Missing slot at +30m (1q gap between +15m and +45m) -> forward-filled to 4 contiguous slots
    small_gap = [
        PriceSlot(t0 + timedelta(minutes=m), t0 + timedelta(minutes=m + 15), 0.10, tariff.buy_price(0.10), tariff.sell_price(0.10))
        for m in (0, 15, 45)
    ]
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    plan_small = build_plan(
        price_slots=small_gap,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        now_utc=t0,
    )
    assert len(plan_small.slots) == 4
    assert plan_small.slots[2].start_utc == t0 + timedelta(minutes=30)

    # Large 90-min gap after +15m -> truncates cleanly at 2 slots before the gap!
    large_gap = [
        PriceSlot(t0 + timedelta(minutes=m), t0 + timedelta(minutes=m + 15), 0.10, tariff.buy_price(0.10), tariff.sell_price(0.10))
        for m in (0, 15, 105, 120)
    ]
    plan_large = build_plan(
        price_slots=large_gap,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        now_utc=t0,
    )
    assert len(plan_large.slots) == 2

    # Non-finite NaN slot dropped cleanly without linprog crash
    nan_slot = PriceSlot(t0, t0 + timedelta(minutes=15), float("nan"), float("nan"), float("nan"))
    plan_nan = build_plan(
        price_slots=[nan_slot] + small_gap[:2],
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        now_utc=t0,
    )
    assert len(plan_nan.slots) == 2


def test_planner_1c_export_fail_closed_soft_balance_negative_pv_skewed_ts_and_input_validation() -> None:
    """Commit 1C: fail-closed export arbitrage, soft-balance sell_price ranking, ±5s snap, ref dedup/NaN, hard-balance peaks."""
    import math

    from venuspilot.core.planner import (
        _compute_terminal_value,
        _identify_peak_slots,
        _normalize_contiguous_slots,
        _pick_soft_balance_slot,
    )

    # 1. Default PlannerConfig enables split d_house/d_export trading and new 0.01/0.02 defaults
    assert PlannerConfig().allow_grid_export_arbitrage is True
    assert PlannerConfig().min_arbitrage_margin_eur == pytest.approx(0.01)
    assert BatteryConfig().degradation_eur_per_kwh == pytest.approx(0.02)

    # 2. _pick_soft_balance_slot: prioritizes solar slots at negative export prices & excludes blocked slots!
    # Slot 0..3 blocked; slot 4..5 have negative spot (-0.10 -> buy=+0.0055, sell=-0.08) WITH solar surplus;
    # slot 6..7 have same negative spot WITHOUT solar surplus -> solar slots MUST rank cheaper (-0.08 < +0.0055)!
    buy = [0.0055] * 8
    sell = [-0.08] * 8
    pv_surp = [0.0, 0.0, 0.0, 0.0, 0.20, 0.20, 0.0, 0.0]
    chosen = _pick_soft_balance_slot(
        buy, sell, pv_surp, e_init=4.40, e_max=4.70, max_chg_kwh=0.20, rte=0.80,
        blocked_grid_charge_slots={0, 1, 2, 3},
    )
    assert chosen == 5  # Picks slots 4 & 5 (solar negative export), skips blocked 0..3!

    # 3. _normalize_contiguous_slots: snaps ±3s timestamps, drops skewed 12:07 timestamps without truncating!
    t0 = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    tariff = TariffConfig()
    mixed = [
        PriceSlot(t0 + timedelta(seconds=2), t0 + timedelta(minutes=15, seconds=2), 0.10, tariff.buy_price(0.10), tariff.sell_price(0.10)),
        PriceSlot(t0 + timedelta(minutes=7), t0 + timedelta(minutes=22), 0.99, tariff.buy_price(0.99), tariff.sell_price(0.99)),  # skewed -> dropped!
        PriceSlot(t0 + timedelta(minutes=15) - timedelta(seconds=3), t0 + timedelta(minutes=30), 0.12, tariff.buy_price(0.12), tariff.sell_price(0.12)),
        PriceSlot(t0 + timedelta(minutes=30), t0 + timedelta(minutes=45), 0.14, tariff.buy_price(0.14), tariff.sell_price(0.14)),
    ]
    norm, gaps = _normalize_contiguous_slots(mixed, max_quarters=144)
    assert [s.start_utc for s in norm] == [t0, t0 + timedelta(minutes=15), t0 + timedelta(minutes=30)]
    assert gaps == set()

    # 4. day_reference_slots dedup/NaN sanitization + single-slot horizon peak detection + NaN cached prices
    day_start = datetime(2027, 1, 10, 0, 0, tzinfo=timezone.utc)
    full_ref = _make_slots([0.10] * 72 + [0.40] * 24, start=day_start)
    # Inject duplicates and NaN rows into reference_slots and cached_full_day_prices
    dirty_ref = full_ref + [full_ref[0]] * 20 + [
        PriceSlot(day_start + timedelta(hours=25), day_start + timedelta(hours=25, minutes=15), float("nan"), float("nan"), float("nan"))
    ]
    single_peak_slot = [full_ref[80]]  # 1-slot horizon at 0.40 EUR peak!
    peaks = _identify_peak_slots(single_peak_slot, reference_slots=dirty_ref)
    assert peaks == {0}
    v_end = _compute_terminal_value(
        single_peak_slot,
        reference_slots=dirty_ref,
        cached_full_day_prices=[float("nan")] * 10 + [0.25] * 96,
        tz_name="Europe/Amsterdam",
        degradation=0.06,
        min_arbitrage_margin=0.02,
        rte=0.80,
        fixed_buy_floor=0.1265,
    )
    assert math.isfinite(v_end) and v_end > 0.0

    # 5. balancing_hard: peaks AFTER completion are NOT discharge-blocked; max_charge_w=0 doesn't pretend done
    # Start near full (96% -> needs 2 non-peak charge slots to hit 100%), then expensive evening peak at slots 4..7
    hb_slots = _make_slots([0.05] * 4 + [0.50] * 8 + [0.10] * 84, start=day_start)
    cal = CalibrationSnapshot(base_load_w=600.0, pv_factor=0.85, measured_rte=0.80)
    plan_hb = build_plan(
        price_slots=hb_slots,
        pv_forecast={},
        current_soc_pct=96.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        day_reference_slots=hb_slots,
        balancing_hard=True,
        now_utc=day_start,
    )
    # Slots 4..11 are expensive peaks AFTER balance completed around slot 1 -> MUST be allowed to DISCHARGE or EXPORT!
    assert any(s.mode in {BatteryMode.DISCHARGE, BatteryMode.EXPORT} for s in plan_hb.slots[4:12])

    # max_charge_w == 0 at 50% SoC during balancing_hard MUST NOT force CHARGE with 0 W!
    plan_zero_chg = build_plan(
        price_slots=hb_slots[:12],
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=BatteryConfig(max_charge_w=0),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        day_reference_slots=hb_slots,
        balancing_hard=True,
        now_utc=day_start,
    )
    assert plan_zero_chg.slots[0].mode == BatteryMode.HOLD

    # 6. build_plan input validation: rejects NaN SoC & invalid RTE (< 0.5), coerces NaN raw_pv -> 0.0
    with pytest.raises(ValueError, match="current_soc_pct"):
        build_plan(
            price_slots=hb_slots[:4],
            pv_forecast={},
            current_soc_pct=float("nan"),
            calibration=cal,
            battery_cfg=BatteryConfig(),
            planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
            now_utc=day_start,
        )
    with pytest.raises(ValueError, match="measured_rte"):
        build_plan(
            price_slots=hb_slots[:4],
            pv_forecast={},
            current_soc_pct=50.0,
            calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.0),
            battery_cfg=BatteryConfig(),
            planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
            now_utc=day_start,
        )
    plan_nan_pv = build_plan(
        price_slots=hb_slots[:4],
        pv_forecast={hb_slots[0].start_utc: PvForecastSlot(start_utc=hb_slots[0].start_utc, raw_w=float("nan"))},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        now_utc=day_start,
    )
    assert plan_nan_pv.slots[0].pv_pred_w == 0.0


def test_soft_balance_does_not_set_42011_to_100pct_on_separate_night_arbitrage_block() -> None:
    """Commit 1 #5: Night arbitrage CHARGE (~40% SoC) keeps target_soc < 50% even when tomorrow PV hits 100% under balancing_soft."""
    t0 = datetime(2027, 6, 15, 0, 0, tzinfo=timezone.utc)
    # 00:00-02:00 cheap night (0.04) -> 06:00-08:00 morning peak (0.38) -> 10:00-17:00 huge free solar filling to 100%
    spots = (
        [0.04] * 8    # 00:00-02:00 cheap night grid charge
        + [0.22] * 16  # 02:00-06:00 neutral
        + [0.38] * 8   # 06:00-08:00 morning peak (only needs ~1.2 kWh = ~25% SoC)
        + [0.15] * 8   # 08:00-10:00
        + [0.08] * 28  # 10:00-17:00 sunny midday (free PV charges 12% -> 100%!)
        + [0.40] * 16  # 17:00-21:00 evening peak
        + [0.20] * 12  # 21:00-24:00
    )
    slots = _make_slots(spots, start=t0)
    pv = {
        slots[i].start_utc: PvForecastSlot(start_utc=slots[i].start_utc, raw_w=2500.0)
        for i in range(40, 68)
    }
    cal = CalibrationSnapshot(base_load_w=500.0, pv_factor=0.90, measured_rte=0.80)
    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv,
        current_soc_pct=15.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        day_reference_slots=slots,
        balancing_soft=True,
        now_utc=t0,
    )
    assert plan.balancing_active is True
    night_charge = [s for s in plan.slots[:8] if s.mode == BatteryMode.CHARGE]
    assert night_charge, "Expected cheap night arbitrage CHARGE block for morning peak"
    # Night block stops well below 100% (solar fills battery to 100% later) -> crash-safety 42011 MUST stay < 65%, NOT 100%!
    assert all(s.target_soc_pct < 65.0 for s in night_charge)
    assert max(s.expected_soc_pct for s in plan.slots[40:68]) >= 99.0


def test_commit2_soft_balance_1q_topup_hard_balance_lp_fallback_and_ev_block_reason(monkeypatch) -> None:
    """Commit 2D: 1q soft-balance top-up not suppressed; hard-balance LP failure forces peak-aware CHARGE/HOLD; EV reason."""
    import venuspilot.core.planner as planner_mod

    t0 = datetime(2027, 1, 15, 0, 0, tzinfo=timezone.utc)
    # 1. Battery at 97.5% SoC during balancing_soft needs only 1 quarter (~0.13 kWh) to reach 100%.
    # With min_charge_block_quarters=2, that single top-up quarter MUST NOT be suppressed!
    spots = [0.05] + [0.20] * 15 + [0.35] * 8 + [0.20] * 72
    slots = _make_slots(spots, start=t0)
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    plan_topup = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=97.5,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(min_charge_block_quarters=2),
        day_reference_slots=slots,
        balancing_soft=True,
        now_utc=t0,
    )
    assert plan_topup.slots[0].mode == BatteryMode.CHARGE
    assert plan_topup.slots[0].target_soc_pct == 100.0

    # 2. EV_PAUSE with ev_block_grid_charging=True on an otherwise CHARGE slot gets refined reason text
    plan_ev_blk = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=97.5,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_block_grid_charging=True),
        day_reference_slots=slots,
        ev_charging=True,
        balancing_hard=True,
        now_utc=t0,
    )
    assert plan_ev_blk.slots[0].mode == BatteryMode.EV_PAUSE
    assert plan_ev_blk.slots[0].reason == "EV charging — charging and discharging paused"

    # 3. If constrained hard-balance LP raises RuntimeError, Pass 1 MUST force CHARGE / HOLD (NEVER DISCHARGE!)
    orig_solve = planner_mod._solve_lp
    calls = {"n": 0}

    def _fail_second_lp(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("Simulated hard-balance solver failure")
        return orig_solve(*args, **kwargs)

    monkeypatch.setattr(planner_mod, "_solve_lp", _fail_second_lp)
    # High prices at slots 1..4 so base LP wants DISCHARGE; hard balance fallback MUST force HOLD on peaks & CHARGE on cheap!
    hb_spots = [0.05] + [0.55] * 4 + [0.05] * 20 + [0.25] * 71
    hb_slots = _make_slots(hb_spots, start=t0)
    plan_fb = build_plan(
        price_slots=hb_slots,
        pv_forecast={},
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=False),
        day_reference_slots=hb_slots,
        balancing_hard=True,
        now_utc=t0,
    )
    assert calls["n"] == 2
    assert plan_fb.slots[0].mode == BatteryMode.CHARGE
    # Peak slots 1..4 during hard balance MUST be HOLD (never DISCHARGE from base LP!)
    assert all(plan_fb.slots[i].mode == BatteryMode.HOLD for i in range(1, 5))
    assert plan_fb.slots[5].mode == BatteryMode.CHARGE


def test_export_arbitrage_only_triggers_when_profitable_respects_ev_and_p75_unmasking() -> None:
    """EXPORT activates only on lucrative export peaks, respects EV_PAUSE & opt-out, and P75 unmasks busy peaks."""
    batt = BatteryConfig()  # Default degradation = 0.02
    cal = CalibrationSnapshot(base_load_w=200.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2027, 1, 15, 16, 0, tzinfo=timezone.utc)

    # 1. Rare lucrative Dunkelflaute peak: cheap charge at spot=0.00 (buy=0.1265), then extreme peak spot=0.45
    # (sell=0.47 >> 0.1365/0.80 + 0.03 = 0.201) -> MUST schedule EXPORT beyond 200 W house load!
    spots = [0.00] * 8 + [0.45] * 8 + [0.05] * 8
    slots = _make_slots(spots, start=t0)
    plan_exp = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=20.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=True),
        now_utc=t0,
    )
    export_slots = [s for s in plan_exp.slots[8:16] if s.mode == BatteryMode.EXPORT]
    assert len(export_slots) >= 4
    assert all(s.export_kwh > 0.0 for s in export_slots)
    assert any(s.target_discharge_w == 800 for s in export_slots)
    assert all(0 < s.target_discharge_w <= 800 for s in export_slots)
    assert all("export" in s.reason.lower() for s in export_slots)

    # 2. Same lucrative prices with allow_grid_export_arbitrage=False -> NEVER chooses EXPORT
    plan_no_exp = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=20.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert all(s.mode != BatteryMode.EXPORT for s in plan_no_exp.slots)
    assert all(s.export_kwh == 0.0 for s in plan_no_exp.slots)

    # 3. Moderate spread (spot=0.10 -> 0.18; buy=0.2475 vs sell=0.20 -> 0.2575/0.80 + 0.03 = 0.352 >> 0.20)
    # -> NOT lucrative for export; stays self-consumption / HOLD (zero EXPORT!)
    mod_slots = _make_slots([0.10] * 8 + [0.18] * 8 + [0.10] * 8, start=t0)
    plan_mod = build_plan(
        price_slots=mod_slots,
        pv_forecast={},
        current_soc_pct=80.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=True),
        now_utc=t0,
    )
    assert all(s.mode != BatteryMode.EXPORT for s in plan_mod.slots)

    # 4. EV_PAUSE overrides EXPORT on slot 0!
    peak_now = _make_slots([0.50] * 8 + [0.00] * 8, start=t0)
    plan_ev = build_plan(
        price_slots=peak_now,
        pv_forecast={},
        current_soc_pct=90.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=True, ev_allow_peak_discharge=False),
        ev_charging=True,
        now_utc=t0,
    )
    assert plan_ev.slots[0].mode == BatteryMode.EV_PAUSE
    assert plan_ev.slots[0].target_discharge_w == 0

    # 5. P75 quantile PV-unmasking: P50/trimean=400W < PV=450W (net_load=0), but P75=900W > PV=450W
    # during an expensive evening peak -> Pass 2 unmasks to DISCHARGE!
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Amsterdam")
    t_eve = datetime(2027, 7, 15, 18, 0, tzinfo=tz).astimezone(timezone.utc)
    eve_slots = _make_slots([0.22] * 4 + [0.12] * 12, start=t_eve)
    pv_eve = {eve_slots[i].start_utc: PvForecastSlot(eve_slots[i].start_utc, 450.0 if i < 4 else 0.0) for i in range(16)}
    cal_q = CalibrationSnapshot(
        base_load_w=350.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={"night": 350.0, "morning": 400.0, "afternoon": 400.0, "evening_peak": 400.0, "late_evening": 400.0},
        load_profile_quantiles={
            "night": {"p25": 300.0, "p50": 350.0, "p75": 400.0},
            "morning": {"p25": 350.0, "p50": 400.0, "p75": 450.0},
            "afternoon": {"p25": 350.0, "p50": 400.0, "p75": 450.0},
            "evening_peak": {"p25": 300.0, "p50": 400.0, "p75": 900.0},
            "late_evening": {"p25": 350.0, "p50": 400.0, "p75": 450.0},
        },
    )
    plan_q = build_plan(
        price_slots=eve_slots,
        pv_forecast=pv_eve,
        current_soc_pct=85.0,
        calibration=cal_q,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t_eve,
    )
    assert plan_q.slots[0].mode == BatteryMode.DISCHARGE


def test_pr3_recalculated_expected_socs_future_peak_reasons_and_fixed_tariff() -> None:
    """PR 3: Suppressed CHARGE has no phantom SoC jump; future empty slots say minimum SoC; fixed tariff discharges today."""
    t0 = datetime(2027, 1, 15, 0, 0, tzinfo=timezone.utc)
    # 1. Fixed tariff (0.30 buy / 0.05 sell): battery at 60% MUST discharge today (not hoard to end of horizon!)
    fixed_tariff = TariffConfig(type="fixed", fixed_buy_eur_kwh=0.30, fixed_sell_eur_kwh=0.05)
    fixed_slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.10,
            buy_eur_kwh=fixed_tariff.buy_price(0.10),
            sell_eur_kwh=fixed_tariff.sell_price(0.10),
        )
        for i in range(96)
    ]
    plan_fixed = build_plan(
        price_slots=fixed_slots,
        pv_forecast={},
        current_soc_pct=60.0,
        calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80),
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        tariff_cfg=fixed_tariff,
        day_reference_slots=fixed_slots,
        now_utc=t0,
    )
    assert any(s.mode == BatteryMode.DISCHARGE for s in plan_fixed.slots[:12])
    # Once battery drains to min_soc (15%), future HOLD slots must say "minimum SoC reached" (not "saving battery")!
    empty_holds = [s for s in plan_fixed.slots[40:] if s.mode == BatteryMode.HOLD and s.expected_soc_pct <= 15.5]
    assert empty_holds
    assert all("minimum SoC reached" in s.reason for s in empty_holds)

    # 2. Suppressed 1-quarter CHARGE spike (min_charge_block_quarters=2) MUST NOT show phantom SoC rise!
    spike_spots = [0.15] * 96
    spike_spots[0] = 0.02   # Isolated 1-quarter cheap spot (positive, so suppressible)
    spike_spots[20:28] = [0.45] * 8
    nl_tariff = TariffConfig()
    spike_slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=spike_spots[i],
            buy_eur_kwh=nl_tariff.buy_price(spike_spots[i]),
            sell_eur_kwh=nl_tariff.sell_price(spike_spots[i]),
        )
        for i in range(96)
    ]
    plan_spike = build_plan(
        price_slots=spike_slots,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80),
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(
            min_charge_block_quarters=2,
            single_quarter_charge_min_spread_eur=0.50,
            allow_grid_export_arbitrage=False,
        ),
        tariff_cfg=nl_tariff,
        day_reference_slots=spike_slots,
        now_utc=t0,
    )
    assert plan_spike.slots[0].mode == BatteryMode.HOLD
    assert plan_spike.slots[0].charge_grid_kwh == 0.0
    assert plan_spike.slots[0].expected_soc_pct == pytest.approx(50.0, abs=0.1)

    # 3. `absorbs_pv_in_hold=False` (FORCE_STANDBY): sunny PV-surplus slot stays DISCHARGE so PV isn't wasted!
    pv_slots = {t0 + timedelta(minutes=15 * i): PvForecastSlot(start_utc=t0 + timedelta(minutes=15 * i), raw_w=2000.0 if 0 <= i < 4 else 0.0) for i in range(16)}
    sunny_slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.05 if i < 8 else 0.35,
            buy_eur_kwh=nl_tariff.buy_price(0.05 if i < 8 else 0.35),
            sell_eur_kwh=nl_tariff.sell_price(0.05 if i < 8 else 0.35),
        )
        for i in range(16)
    ]
    plan_standby = build_plan(
        price_slots=sunny_slots,
        pv_forecast=pv_slots,
        current_soc_pct=40.0,
        calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80),
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        tariff_cfg=nl_tariff,
        day_reference_slots=sunny_slots,
        absorbs_pv_in_hold=False,
        now_utc=t0,
    )
    assert plan_standby.slots[0].mode == BatteryMode.DISCHARGE
    assert plan_standby.slots[0].charge_pv_kwh > 0.0


def test_pv_passthrough_blocks_morning_pv_before_negative_midday_and_fills_early_on_flat_day() -> None:
    """Optimizations 1 & 2: Morning PV passthrough saves headroom for negative midday EPEX; flat day fills early."""
    t0 = datetime(2027, 6, 15, 6, 0, tzinfo=timezone.utc)  # 08:00 CEST
    tariff = TariffConfig()
    # 08:00-12:00 (16q): +€0.10 spot (sell €0.12), sunny 1500W
    # 12:00-16:00 (16q): -€0.08 spot (sell -€0.06), sunny 2200W (enough to fill 4.7 kWh!)
    # 16:00-24:00 (32q): +€0.20 spot (buy €0.37), dark
    spots = [0.10] * 16 + [-0.08] * 16 + [0.20] * 32
    slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=spots[i],
            buy_eur_kwh=tariff.buy_price(spots[i]),
            sell_eur_kwh=tariff.sell_price(spots[i]),
        )
        for i in range(64)
    ]
    pv_map = {
        slots[i].start_utc: PvForecastSlot(
            start_utc=slots[i].start_utc,
            raw_w=1800.0 if i < 16 else (3200.0 if i < 32 else 0.0),
        )
        for i in range(64)
    }
    cal = CalibrationSnapshot(base_load_w=300.0, pv_factor=0.85, measured_rte=0.80)
    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv_map,
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=BatteryConfig(max_charge_w=1500, max_discharge_w=1500),
        planner_cfg=PlannerConfig(allow_pv_passthrough_hold=True, pv_passthrough_min_spread_eur=0.02),
        tariff_cfg=tariff,
        day_reference_slots=slots,
        now_utc=t0,
    )
    # Morning slot 0 (+€0.12 export) MUST be HOLD with block_pv_charge=True (NOT unmasked to DISCHARGE!)
    assert plan.slots[0].mode == BatteryMode.HOLD
    assert plan.slots[0].block_pv_charge is True
    assert plan.slots[0].charge_pv_kwh == 0.0
    assert "PV passthrough" in plan.slots[0].reason
    # Midday negative slot (index 16) absorbs PV normally (block_pv_charge=False)
    assert plan.slots[16].block_pv_charge is False
    assert plan.slots[16].charge_pv_kwh > 0.0

    # Flat sunny day (constant €0.05 export all day): chronological tie-breaker absorbs PV EARLY (no passthrough!)
    fixed_tariff = TariffConfig(type="fixed", fixed_buy_eur_kwh=0.28, fixed_sell_eur_kwh=0.05)
    flat_slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.05,
            buy_eur_kwh=0.28,
            sell_eur_kwh=0.05,
        )
        for i in range(64)
    ]
    plan_flat = build_plan(
        price_slots=flat_slots,
        pv_forecast=pv_map,
        current_soc_pct=20.0,
        calibration=cal,
        battery_cfg=BatteryConfig(max_charge_w=1500, max_discharge_w=1500),
        planner_cfg=PlannerConfig(allow_pv_passthrough_hold=True, allow_grid_export_arbitrage=False),
        tariff_cfg=fixed_tariff,
        day_reference_slots=flat_slots,
        now_utc=t0,
    )
    assert plan_flat.slots[0].block_pv_charge is False
    assert plan_flat.slots[0].charge_pv_kwh > 0.0


def test_single_quarter_high_spread_charge_and_peak_aware_ev_pause() -> None:
    """Optimizations 3 & 4: High-spread 15m dip allowed as CHARGE; EV_PAUSE allows DISCHARGE only on true peaks."""
    t0 = datetime(2027, 1, 15, 0, 0, tzinfo=timezone.utc)
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)

    # 1. Single 15m dip: tiny spread (+€0.015 net) suppressed, large spread (+€0.18 net) allowed
    small_spots = [0.08] + [0.12] * 15 + [0.19] * 4
    small_plan = build_plan(
        price_slots=_make_slots(small_spots, start=t0),
        pv_forecast={},
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(min_charge_block_quarters=2, single_quarter_charge_min_spread_eur=0.05),
        prev_mode=BatteryMode.HOLD,
    )
    assert small_plan.slots[0].mode == BatteryMode.HOLD

    big_spots = [0.02] + [0.12] * 15 + [0.35] * 4
    big_plan = build_plan(
        price_slots=_make_slots(big_spots, start=t0),
        pv_forecast={},
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(min_charge_block_quarters=2, single_quarter_charge_min_spread_eur=0.05),
        prev_mode=BatteryMode.HOLD,
    )
    assert big_plan.slots[0].mode == BatteryMode.CHARGE

    # 2. EV_PAUSE: gray hour (€0.22) blocked -> EV_PAUSE; true peak (€0.48) with cheap refill (€0.15) -> DISCHARGE!
    ev_gray_spots = [0.08] * 4 + [0.08] * 12 + [0.35] * 4
    ev_gray_slots = _make_slots(ev_gray_spots, start=t0)
    plan_ev_gray = build_plan(
        price_slots=ev_gray_slots,
        pv_forecast={},
        current_soc_pct=70.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=True),
        day_reference_slots=ev_gray_slots,
        ev_charging=True,
        now_utc=t0,
    )
    assert plan_ev_gray.slots[0].mode == BatteryMode.EV_PAUSE

    ev_peak_spots = [0.35] * 4 + [0.02] * 16
    ev_peak_slots = _make_slots(ev_peak_spots, start=t0)
    plan_ev_peak = build_plan(
        price_slots=ev_peak_slots,
        pv_forecast={},
        current_soc_pct=70.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=True, allow_grid_export_arbitrage=False),
        day_reference_slots=ev_peak_slots,
        ev_charging=True,
        now_utc=t0,
    )
    assert plan_ev_peak.slots[0].mode == BatteryMode.DISCHARGE


def test_scenario_a_sunny_day_zonnebonus_pv_passthrough_and_export() -> None:
    """Scenario (a): Clear sunny June day with Zonnebonus 2027, PV passthrough (>=1.5x buffer) and evening EXPORT."""
    tariff = TariffConfig()
    batt = BatteryConfig(max_charge_w=1200, max_discharge_w=1200)
    cal = CalibrationSnapshot(base_load_w=350.0, pv_factor=1.0, measured_rte=0.80)
    # 2027-06-21 00:00 CEST = 2027-06-20 22:00 UTC (96 quarters)
    day_start = datetime(2027, 6, 20, 22, 0, tzinfo=timezone.utc)
    slots: list[PriceSlot] = []
    pv_map: dict[datetime, PvForecastSlot] = {}
    for q in range(96):
        ts = day_start + timedelta(minutes=15 * q)
        hr = q / 4.0  # local CEST hour
        if 7.0 <= hr < 11.0:
            spot = 0.11  # Sunny morning: Zonnebonus daylight export = (0.11+0.02)*1.10 = €0.143
        elif 11.0 <= hr < 16.5:
            spot = -0.06  # Negative midday dip: Zonnebonus inactive -> -€0.06
        elif 17.5 <= hr < 21.5:
            spot = 0.24  # Strong evening peak (still daylight until ~22:00 CEST -> Zonnebonus export = €0.286)
        else:
            spot = 0.08
        slots.append(
            PriceSlot(
                start_utc=ts,
                end_utc=ts + timedelta(minutes=15),
                spot_eur_kwh=spot,
                buy_eur_kwh=tariff.buy_price(spot),
                sell_eur_kwh=tariff.sell_price(spot, slot_start_utc=ts),
            )
        )
        # Clear 4 kWp South bell curve: ~25 kWh total PV (~6.5 kWh AC-in at 1200W during negative midday >> 1.5x 4.7/0.8)
        if 6.0 <= hr <= 20.5:
            import math
            raw_w = max(0.0, 3400.0 * math.sin(math.pi * (hr - 6.0) / 14.5))
        else:
            raw_w = 0.0
        pv_map[ts] = PvForecastSlot(start_utc=ts, raw_w=raw_w)

    # Closed-loop rolling-horizon simulation over the sunny day starting at 12% SoC
    soc = 12.0
    prev_mode: BatteryMode | None = None
    pv_pass_quarters = 0
    export_quarters = 0
    max_soc_reached = soc
    for q in range(96):
        plan = build_plan(
            price_slots=slots[q:],
            pv_forecast=pv_map,
            current_soc_pct=soc,
            calibration=cal,
            battery_cfg=batt,
            planner_cfg=PlannerConfig(
                allow_pv_passthrough_hold=True,
                allow_grid_export_arbitrage=True,
            ),
            tariff_cfg=tariff,
            day_reference_slots=slots,
            prev_mode=prev_mode,
            now_utc=slots[q].start_utc,
        )
        s0 = plan.slots[0]
        prev_mode = s0.mode
        if s0.mode == BatteryMode.HOLD and s0.block_pv_charge:
            pv_pass_quarters += 1
        if s0.mode == BatteryMode.EXPORT:
            export_quarters += 1
        soc = s0.expected_soc_pct
        max_soc_reached = max(max_soc_reached, soc)

    # Morning PV passthrough MUST trigger (midday negative surplus >> 1.5x needed AC-in)
    assert pv_pass_quarters >= 6
    # Battery MUST still fill to ~100% during negative midday PV
    assert max_soc_reached >= 99.0
    # Evening daylight Zonnebonus peak MUST trigger profitable EXPORT
    assert export_quarters >= 4


def test_scenario_b_changeable_day_30m_epex_gap_and_late_peak() -> None:
    """Scenario (b): Changeable cloudy day (<1.5x midday buffer keeps morning PV), 30m EPEX gap blocks CHARGE/EXPORT, late peak discharges."""
    tariff = TariffConfig()
    batt = BatteryConfig(max_charge_w=800, max_discharge_w=800)
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80)
    # 2027-04-15 07:00 CEST = 05:00 UTC (64 quarters -> 07:00..23:00 CEST)
    t0 = datetime(2027, 4, 15, 5, 0, tzinfo=timezone.utc)
    all_slots: list[PriceSlot] = []
    pv_map: dict[datetime, PvForecastSlot] = {}
    for q in range(64):
        ts = t0 + timedelta(minutes=15 * q)
        hr = 7.0 + q / 4.0
        if 7.0 <= hr < 11.0:
            spot = 0.09  # Morning
            raw_w = 1000.0  # 600 W surplus -> 0.15 kWh/q
        elif 11.0 <= hr < 14.0:
            spot = -0.02  # Modest midday dip (3h = 12q * 0.20 kWh = 2.4 kWh << 1.5 * 5.875 kWh needed!)
            raw_w = 1200.0  # 800 W surplus -> 0.20 kWh/q
        elif 14.0 <= hr < 15.0:
            spot = -0.15  # Deep dip where 30m EPEX gap will sit at q=29,30 (14:15, 14:30 CEST)
            raw_w = 150.0
        elif 17.0 <= hr < 21.0:
            spot = 0.30  # Steep late afternoon / evening peak (buy = €0.4895)
            raw_w = 0.0
        else:
            spot = 0.10
            raw_w = 100.0
        all_slots.append(
            PriceSlot(
                start_utc=ts,
                end_utc=ts + timedelta(minutes=15),
                spot_eur_kwh=spot,
                buy_eur_kwh=tariff.buy_price(spot),
                sell_eur_kwh=tariff.sell_price(spot, slot_start_utc=ts),
            )
        )
        pv_map[ts] = PvForecastSlot(start_utc=ts, raw_w=raw_w)

    # Remove 2 quarters (30-minute EPEX gap at q=29, q=30: 14:15 & 14:30 CEST) -> forward-filled from q=28 (spot=-0.15!)
    slots_with_gap = [s for idx, s in enumerate(all_slots) if idx not in {29, 30}]

    plan = build_plan(
        price_slots=slots_with_gap,
        pv_forecast=pv_map,
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(
            allow_pv_passthrough_hold=True,
            pv_passthrough_min_surplus_ratio=1.5,
            allow_grid_export_arbitrage=True,
        ),
        tariff_cfg=tariff,
        day_reference_slots=all_slots,
        now_utc=t0,
    )

    # 1. Borderline/changeable solar (<1.5x midday buffer): morning slots MUST NOT block PV absorption!
    assert all(not plan.slots[q].block_pv_charge for q in range(16))
    # 2. 30-minute EPEX gap (indices 29 and 30): CHARGE and EXPORT MUST be blocked on forward-filled prices!
    assert plan.slots[29].mode not in {BatteryMode.CHARGE, BatteryMode.EXPORT}
    assert plan.slots[30].mode not in {BatteryMode.CHARGE, BatteryMode.EXPORT}
    # 3. Late afternoon peak (q=40..55, 17:00..21:00 CEST): discharges cleanly into the peak
    peak_dis_quarters = sum(
        1 for q in range(40, 56) if plan.slots[q].mode in {BatteryMode.DISCHARGE, BatteryMode.EXPORT}
    )
    assert peak_dis_quarters >= 12


def test_soft_balance_targets_end_of_pv_surplus_and_labels_night_charge_tooltip() -> None:
    """Soft balance shifts `soft_full_at_slot` to the end of PV surplus (before evening peak) and annotates pre-target CHARGE tooltips."""
    tariff = TariffConfig(sell_bonus_eur_kwh=0.0, sell_bonus_multiplier=1.10)
    batt = BatteryConfig(max_charge_w=1200, max_discharge_w=1200)
    cal = CalibrationSnapshot(base_load_w=450.0, pv_factor=1.0, measured_rte=0.80)
    # 2026-12-27 00:00 CET = 2026-12-26 23:00 UTC (96 quarters)
    day_start = datetime(2026, 12, 26, 23, 0, tzinfo=timezone.utc)
    slots: list[PriceSlot] = []
    pv_map: dict[datetime, PvForecastSlot] = {}
    for q in range(96):
        ts = day_start + timedelta(minutes=15 * q)
        hr = q / 4.0  # local CET hour
        if 3.0 <= hr < 6.5:
            spot = 0.005  # Cheap night (€0.133 buy)
        elif 9.5 <= hr < 15.25:
            spot = 0.085  # Sunny winter day (€0.094 export, €0.229 buy)
        elif 16.5 <= hr < 21.0:
            spot = 0.125  # Evening peak (€0.278 buy)
        else:
            spot = 0.095
        slots.append(
            PriceSlot(
                start_utc=ts,
                end_utc=ts + timedelta(minutes=15),
                spot_eur_kwh=spot,
                buy_eur_kwh=tariff.buy_price(spot),
                sell_eur_kwh=tariff.sell_price(spot, slot_start_utc=ts),
            )
        )
        # PV peaks at 12:00 CET (1450 W) and tapers to 700 W through 15:00 CET (still 250 W surplus > 100 W!)
        if 9.5 <= hr < 12.75:
            raw_w = 1400.0
        elif 12.75 <= hr < 15.25:
            raw_w = 750.0  # 300 W surplus -> 0.075 kWh/q (> 0.025 kWh threshold)
        else:
            raw_w = 0.0
        pv_map[ts] = PvForecastSlot(start_utc=ts, raw_w=raw_w)

    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv_map,
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=True),
        tariff_cfg=tariff,
        day_reference_slots=slots,
        balancing_soft=True,
        now_utc=day_start,
    )

    assert plan.balancing_active is True
    # Battery should NOT reach 100% prematurely at 12:45 CET (q=50) while afternoon PV (q=51..60) is still available!
    assert plan.slots[50].expected_soc_pct < 99.0
    # Instead, it uses afternoon PV (13:00-15:00 CET, q=52..60) and hits ~100% at the end of PV surplus (q=60 = 15:00 CET)
    assert sum(plan.slots[q].charge_pv_kwh for q in range(52, 61)) > 0.5
    assert plan.slots[60].expected_soc_pct >= 99.0

    # Night CHARGE slots before `soft_full_at_slot` must mention `100% balance` in the tooltip even if target_soc < 99.5%
    night_charges = [s for s in plan.slots[:32] if s.mode == BatteryMode.CHARGE]
    assert night_charges
    assert all("100% balance" in s.reason for s in night_charges)


def test_shadow_prices_sign_economic_meaning_and_why_not_reason() -> None:
    """4.2: LP shadow price `lambda_t` has positive sign (= marginal AC-out value), matches finite perturbation, and drives HOLD reason."""
    tariff = TariffConfig()
    batt = BatteryConfig(max_charge_w=800, max_discharge_w=800)
    cal = CalibrationSnapshot(base_load_w=600.0, pv_factor=0.85, measured_rte=0.80)
    t0 = datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
    # 8 quarters mid-price (€0.19 spot -> €0.3564 buy), then 8 quarters high peak (€0.28 spot -> €0.4653 buy)
    # Break-even to grid-charge is (0.3564 + 0.01)/0.80 + 0.02 = €0.478 > €0.465 -> battery HOLDS!
    spots = [0.19] * 8 + [0.28] * 8
    slots = _make_slots(spots, start=t0)

    # Start with 1.0 kWh usable (~30.7% SoC) so battery holds through mid-price and drains during peak
    plan = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=30.7,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        tariff_cfg=tariff,
        day_reference_slots=slots,
        now_utc=t0,
    )

    s0 = plan.slots[0]
    assert s0.mode == BatteryMode.HOLD
    assert s0.marginal_energy_value_eur_kwh is not None
    assert plan.marginal_energy_value_eur_kwh == s0.marginal_energy_value_eur_kwh
    # Peak buy is €0.4653, deg is €0.02 -> 1 extra kWh AC-out stored at t=0 saves ~€0.445/kWh!
    expected_val = tariff.buy_price(0.28) - batt.degradation_eur_per_kwh
    assert s0.marginal_energy_value_eur_kwh == pytest.approx(expected_val, abs=0.015)
    # "Why not?" HOLD reason must show value, charge threshold (~RTE*val - m_arb), and discharge threshold (~val + deg)
    assert "Hold — value €" in s0.reason
    assert "charge < €" in s0.reason
    assert "dis > €" in s0.reason

    # Verify suppression on short-horizon infeasible soft_balance (slack penalty = €10/kWh -> None, never leaked!)
    short_plan = build_plan(
        price_slots=slots[:4],
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        tariff_cfg=tariff,
        balancing_soft=True,
        now_utc=t0,
    )
    assert short_plan.marginal_energy_value_eur_kwh is None


def test_planner_audit_plan1_to_plan8_regressions() -> None:
    """Regressions for PLAN-1 (no 13:05 soft-balance procrastination), PLAN-2 (hard balance respects gaps),
    PLAN-3 (EV peak discharge models max_dis_kwh across lookahead), PLAN-4 (no orphaned DISCHARGE/EXPORT on empty),
    and PLAN-8 (suppressed EV-lookahead slot stays EV_PAUSE).
    """
    from venuspilot.core.planner import _pick_soft_balance_slot

    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80)
    batt = BatteryConfig(max_charge_w=800, max_discharge_w=800)

    # PLAN-1: Today has PV surplus at slots 0..7 (13:00-14:45 CET), tomorrow has PV at slots 88..100.
    # Starting at 80% SoC (needs ~6 slots), soft balance MUST pick today's last PV slot (7), NOT tomorrow (100)!
    t0 = datetime(2027, 3, 15, 12, 0, tzinfo=timezone.utc)  # 13:00 CET
    n_slots = 120
    local_days = [(t0 + timedelta(minutes=15 * i)).date() for i in range(n_slots)]
    pv_surp = [0.20 if (i <= 7 or 88 <= i <= 100) else 0.0 for i in range(n_slots)]
    bal_idx = _pick_soft_balance_slot(
        buy_prices=[0.25] * n_slots,
        sell_prices=[0.08] * n_slots,
        pv_surpluses_kwh=pv_surp,
        e_init=batt.soc_to_usable_kwh(80.0),
        e_max=batt.usable_capacity_kwh,
        max_chg_kwh=0.20,
        rte=0.80,
        local_days=local_days,
    )
    assert bal_idx == 7

    # PLAN-2: balancing_hard MUST NOT charge on forward-filled EPEX gap slot 1 (missing i == 1)
    gap_slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.05,
            buy_eur_kwh=0.18,
            sell_eur_kwh=0.05,
        )
        for i in range(16)
        if i != 1
    ]
    hard_plan = build_plan(
        price_slots=gap_slots,
        pv_forecast={},
        current_soc_pct=60.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        balancing_hard=True,
        now_utc=t0,
    )
    assert hard_plan.slots[1].mode == BatteryMode.HOLD

    # PLAN-3: ev_allow_peak_discharge models full `max_dis_kwh` (0.20 kWh/15m = 800 W) during EV peak
    ev_spots = [0.35] * 4 + [0.02] * 16
    ev_slots = _make_slots(ev_spots, start=t0)
    ev_plan = build_plan(
        price_slots=ev_slots,
        pv_forecast={},
        current_soc_pct=70.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=True, allow_grid_export_arbitrage=False),
        day_reference_slots=ev_slots,
        ev_charging=True,
        now_utc=t0,
    )
    assert ev_plan.slots[0].mode == BatteryMode.DISCHARGE
    # Physical discharge during EV peak is modeled at full 800 W (0.20 kWh), not ~400 W (0.10 kWh)!
    assert ev_plan.slots[0].discharge_kwh == pytest.approx(0.20, abs=0.01)

    # PLAN-4: Starting at min_soc (12%) with a suppressed 1-quarter charge dip must NEVER leave orphaned DISCHARGE/EXPORT
    orphan_spots = [0.10, 0.07, 0.10, 0.10, 0.10, 0.10, 0.24, 0.24, 0.24, 0.24] + [0.12] * 6
    orphan_plan = build_plan(
        price_slots=_make_slots(orphan_spots, start=t0),
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_charge_block_quarters=2, single_quarter_charge_min_spread_eur=0.30),
        now_utc=t0,
    )
    for sl in orphan_plan.slots:
        if sl.mode in {BatteryMode.DISCHARGE, BatteryMode.EXPORT}:
            assert (sl.discharge_kwh + sl.export_kwh) > 1e-4

    # PLAN-8: Suppressed 1-quarter CHARGE inside EV lookahead (k in 1..7) must become EV_PAUSE, not HOLD
    ev_sup_spots = [0.12, 0.05, 0.12, 0.12, 0.12, 0.12, 0.12, 0.12, 0.22, 0.22, 0.22, 0.22]
    ev_sup_plan = build_plan(
        price_slots=_make_slots(ev_sup_spots, start=t0),
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(
            min_charge_block_quarters=2,
            single_quarter_charge_min_spread_eur=0.30,
            ev_block_grid_charging=False,
            ev_allow_peak_discharge=False,
            ev_lookahead_quarters=8,
        ),
        ev_charging=True,
        now_utc=t0,
    )
    assert all(ev_sup_plan.slots[k].mode == BatteryMode.EV_PAUSE for k in range(8))


def test_planner_audit_plan12_and_plan13_regressions() -> None:
    """Regressions for PLAN-12 (protect soft-balance trajectory from Pass 1.5/2/2.5 sabotage)
    and PLAN-13 (no simultaneous PV-charge + EV-discharge on sunny EV peak; saved EV slots use EV_PAUSE).
    """
    t0 = datetime(2027, 5, 15, 15, 0, tzinfo=timezone.utc)  # 17:00 CEST sunny early evening
    cal = CalibrationSnapshot(base_load_w=450.0, pv_factor=1.0, measured_rte=0.80)
    batt = BatteryConfig(max_charge_w=800, max_discharge_w=800)

    # PLAN-13a: Sunny early evening (PV=1250 W > house=450 W) while EV is charging on a peak ->
    # battery MUST NOT simultaneously report charge_pv_kwh > 0 and discharge_kwh > 0 in the same quarter!
    ev_peak_spots = [0.35] * 4 + [0.02] * 16
    ev_peak_slots = _make_slots(ev_peak_spots, start=t0)
    pv_map = {
        ev_peak_slots[i].start_utc: PvForecastSlot(start_utc=ev_peak_slots[i].start_utc, raw_w=1250.0)
        for i in range(4)
    }
    plan_ev_sun = build_plan(
        price_slots=ev_peak_slots,
        pv_forecast=pv_map,
        current_soc_pct=60.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=True, allow_grid_export_arbitrage=False),
        day_reference_slots=ev_peak_slots,
        ev_charging=True,
        now_utc=t0,
    )
    assert plan_ev_sun.slots[0].mode == BatteryMode.DISCHARGE
    assert plan_ev_sun.slots[0].discharge_kwh == pytest.approx(0.20, abs=0.01)
    assert plan_ev_sun.slots[0].charge_pv_kwh == 0.0
    # SoC must drop by ~0.20 / 4.70 * 88% ≈ 3.74% (from 60.0% to ~56.3%), NOT stay at 59.3%!
    assert plan_ev_sun.slots[0].expected_soc_pct < 57.0

    # PLAN-13b: When LP saves slot 0 (even if in ev_peak_discharge_slots) for a much higher later peak,
    # slot 0 MUST be EV_PAUSE (never HOLD or Pass-2-hijacked DISCHARGE!)
    ev_save_spots = [0.28] * 4 + [0.05] * 4 + [0.65] * 8 + [0.02] * 8
    ev_save_slots = _make_slots(ev_save_spots, start=t0)
    plan_ev_save = build_plan(
        price_slots=ev_save_slots,
        pv_forecast={
            ev_save_slots[i].start_utc: PvForecastSlot(start_utc=ev_save_slots[i].start_utc, raw_w=1250.0)
            for i in range(4)
        },
        current_soc_pct=30.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_allow_peak_discharge=True, allow_grid_export_arbitrage=False),
        day_reference_slots=ev_save_slots,
        ev_charging=True,
        now_utc=t0,
    )
    assert plan_ev_save.slots[0].mode == BatteryMode.EV_PAUSE

    # PLAN-12: Soft-balance with 1-quarter night top-up + midday PV reaching 100% MUST NOT be
    # suppressed by Pass 1.5 or drained by Pass 2 cloud-unmasking before reaching 100%!
    t_night = datetime(2027, 5, 15, 2, 0, tzinfo=timezone.utc)
    sb_spots = [0.12] + [0.15] * 11 + [0.15] * 8 + [0.22] * 4
    sb_slots = _make_slots(sb_spots, start=t_night)
    # 7 slots of 800 W PV surplus (~1.12 kWh AC-out) + 1 night slot (~0.16 kWh) from 77% (~3.47 kWh -> needs 1.23 kWh)
    sb_pv = {
        sb_slots[i].start_utc: PvForecastSlot(start_utc=sb_slots[i].start_utc, raw_w=1250.0)
        for i in range(12, 19)
    }
    # Short cloud at slot 19 (PV=400 W < house 450 W, net_load=12.5 Wh < 25 Wh)
    sb_pv[sb_slots[19].start_utc] = PvForecastSlot(start_utc=sb_slots[19].start_utc, raw_w=400.0)
    plan_sb = build_plan(
        price_slots=sb_slots,
        pv_forecast=sb_pv,
        current_soc_pct=77.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_charge_block_quarters=2, allow_grid_export_arbitrage=False),
        balancing_soft=True,
        prev_mode=BatteryMode.DISCHARGE,
        now_utc=t_night,
    )
    assert plan_sb.balancing_active is True
    assert max(s.expected_soc_pct for s in plan_sb.slots) >= 99.5


def test_rc18_ev_balance_sawtooth_force_standby_and_tooltips(monkeypatch) -> None:
    """Comprehensive rc.18 unit tests:
    1. balancing_soft + EV uses lp_pv_surpluses_kwh (reaches >=99% via real grid charge, no phantom PV-charge during EV).
    2. balancing_hard + EV passes ev_blocked_dis into the 2nd constrained _solve_lp call.
    3. Pass 1.5 sawtooth (±4q window) preserves :00 night dips (03:00, 04:00, 05:00) while still
       suppressing truly isolated 15m dips with clear 'isolated 15m dip suppressed' tooltip.
    4. Pass 3 HOLD tooltip distinguishes EPEX price gaps ('EPEX price gap').
    5. _pick_soft_balance_slot counts non-blocked slots & requires >= 0.25 kWh total PV surplus.
    6. FORCE_STANDBY (absorbs_pv_in_hold=False) at 12% SoC keeps sunny PV in DISCHARGE & Pass 2.5 respects it.
    """
    import venuspilot.core.planner as planner_mod
    from venuspilot.core.planner import _pick_soft_balance_slot

    cal = CalibrationSnapshot(base_load_w=450.0, pv_factor=1.0, measured_rte=0.80)
    batt = BatteryConfig(max_charge_w=800, max_discharge_w=800)

    # 1. balancing_soft + EV on sunny early evening: must NOT report charge_pv_kwh > 0 during EV
    t0 = datetime(2027, 5, 15, 15, 0, tzinfo=timezone.utc)
    ev_sb_slots = _make_slots([0.12] * 8 + [0.25] * 8, start=t0)
    ev_sb_pv = {
        ev_sb_slots[i].start_utc: PvForecastSlot(start_utc=ev_sb_slots[i].start_utc, raw_w=1250.0)
        for i in range(4)
    }
    plan_ev_sb = build_plan(
        price_slots=ev_sb_slots,
        pv_forecast=ev_sb_pv,
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(
            ev_allow_peak_discharge=False,
            ev_block_grid_charging=False,
            ev_lookahead_quarters=4,
            allow_grid_export_arbitrage=False,
        ),
        balancing_soft=True,
        ev_charging=True,
        now_utc=t0,
    )
    assert all(plan_ev_sb.slots[i].charge_pv_kwh == 0.0 for i in range(4))
    assert plan_ev_sb.expected_solar_spill_today_kwh == 0.0
    assert max(s.expected_soc_pct for s in plan_ev_sb.slots) >= 99.0

    # 2. balancing_hard + EV: balance finishes in 2q while EV lookahead is 8q ->
    # 2nd _solve_lp call MUST include ev_blocked_dis (2..7) in blocked_discharge_slots!
    captured_solve_kwargs: list[dict] = []
    real_solve_lp = planner_mod._solve_lp

    def _spy_solve_lp(*args, **kwargs):
        captured_solve_kwargs.append(dict(kwargs))
        return real_solve_lp(*args, **kwargs)

    monkeypatch.setattr(planner_mod, "_solve_lp", _spy_solve_lp)
    hb_slots = _make_slots([0.10] * 2 + [0.40] * 6 + [0.15] * 8, start=t0)
    plan_hb_ev = build_plan(
        price_slots=hb_slots,
        pv_forecast={},
        current_soc_pct=96.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(
            ev_block_grid_charging=False,
            ev_allow_peak_discharge=False,
            ev_lookahead_quarters=8,
            allow_grid_export_arbitrage=False,
        ),
        balancing_hard=True,
        ev_charging=True,
        now_utc=t0,
    )
    monkeypatch.undo()
    assert len(captured_solve_kwargs) == 2
    assert set(range(2, 8)).issubset(captured_solve_kwargs[1]["blocked_discharge_slots"] or set())
    assert all(plan_hb_ev.slots[i].mode == BatteryMode.EV_PAUSE for i in range(2, 8))
    assert all(plan_hb_ev.slots[i].discharge_kwh == 0.0 for i in range(2, 8))

    # 3. Pass 1.5 sawtooth (±4q window): :00 dips at slots 0, 4, 8 (spread < 0.10) MUST be preserved!
    saw_spots = [0.06, 0.14, 0.14, 0.14, 0.06, 0.14, 0.14, 0.14, 0.06, 0.14, 0.14, 0.14] + [0.18] * 8
    plan_saw = build_plan(
        price_slots=_make_slots(saw_spots, start=t0),
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(
            min_charge_block_quarters=2,
            single_quarter_charge_min_spread_eur=0.10,
            allow_grid_export_arbitrage=False,
        ),
        prev_mode=BatteryMode.HOLD,
        now_utc=t0,
    )
    assert plan_saw.slots[0].mode == BatteryMode.CHARGE
    assert plan_saw.slots[4].mode == BatteryMode.CHARGE
    assert plan_saw.slots[8].mode == BatteryMode.CHARGE

    # Truly isolated 15m dip (no other CHARGE within ±4q) IS suppressed with clear tooltip
    iso_spots = [0.06] + [0.14] * 11 + [0.18] * 4
    plan_iso = build_plan(
        price_slots=_make_slots(iso_spots, start=t0),
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(
            min_charge_block_quarters=2,
            single_quarter_charge_min_spread_eur=0.10,
            allow_grid_export_arbitrage=False,
        ),
        prev_mode=BatteryMode.HOLD,
        now_utc=t0,
    )
    assert plan_iso.slots[0].mode == BatteryMode.HOLD
    assert "isolated 15m dip suppressed" in plan_iso.slots[0].reason

    # 4. Pass 3 HOLD tooltip for EPEX price gap
    gap_slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.05 if i < 4 else 0.30,
            buy_eur_kwh=0.18 if i < 4 else 0.49,
            sell_eur_kwh=0.05,
        )
        for i in range(12)
        if i != 1
    ]
    plan_gap = build_plan(
        price_slots=gap_slots,
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert plan_gap.slots[1].mode == BatteryMode.HOLD
    assert "EPEX price gap" in plan_gap.slots[1].reason

    # 5. _pick_soft_balance_slot counts non-blocked slots & requires >= 0.25 kWh total PV surplus
    # e_init = e_max - 0.55 -> min_slots = ceil(0.55 / 0.16) = 4
    local_days = [(t0 + timedelta(minutes=15 * i)).date() for i in range(16)]
    e_init_4 = batt.usable_capacity_kwh - 0.55
    # 5a: Tiny 0.03 kWh PV sliver at slot 6 (< 0.25 kWh) must NOT pin balance to expensive slot 6; picks cheap slots 8..11 -> 11
    idx_tiny = _pick_soft_balance_slot(
        buy_prices=[0.30] * 8 + [0.10] * 8,
        sell_prices=[0.05] * 16,
        pv_surpluses_kwh=[0.03 if i == 6 else 0.0 for i in range(16)],
        e_init=e_init_4,
        e_max=batt.usable_capacity_kwh,
        max_chg_kwh=0.20,
        rte=0.80,
        local_days=local_days,
    )
    assert idx_tiny == 11

    # 5b: PV at slots 4..5 (0.40 kWh >= 0.25 kWh), but slots 0..3 are blocked -> only 2 free slots <= 5 (< min_slots=4), must pick 7
    idx_blocked = _pick_soft_balance_slot(
        buy_prices=[0.20] * 16,
        sell_prices=[0.05] * 16,
        pv_surpluses_kwh=[0.20 if i in (4, 5) else 0.0 for i in range(16)],
        e_init=e_init_4,
        e_max=batt.usable_capacity_kwh,
        max_chg_kwh=0.20,
        rte=0.80,
        blocked_grid_charge_slots={0, 1, 2, 3},
        local_days=local_days,
    )
    assert idx_blocked == 7

    # 6. FORCE_STANDBY (absorbs_pv_in_hold=False) at 12% SoC keeps sunny PV slot in DISCHARGE
    fs_slots = _make_slots([0.10] * 4 + [0.30] * 8, start=t0)
    fs_pv = {
        fs_slots[i].start_utc: PvForecastSlot(start_utc=fs_slots[i].start_utc, raw_w=1250.0)
        for i in range(4)
    }
    plan_fs = build_plan(
        price_slots=fs_slots,
        pv_forecast=fs_pv,
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        absorbs_pv_in_hold=False,
        prev_mode=BatteryMode.HOLD,
        now_utc=t0,
    )
    assert plan_fs.slots[0].mode == BatteryMode.DISCHARGE
    assert plan_fs.slots[0].charge_pv_kwh > 0.0


def test_two_tier_charge_discharge_efficiency_and_astrameter_ini() -> None:
    """2-tier piecewise-linear efficiency tests (charge + discharge + backward compat + AstraMeter INI):
    1. Long flat cheap night -> LP stays in efficient low tier (<= 1500 W).
    2. Short sharp dip -> LP scales up into high tier (2500 W).
    3. Broad expensive peak vs short extreme export peak -> low tier (1500 W) vs high tier (2500 W).
    4. Backward compatibility: penalty=0.0 matches 1-tier LP; 800 W setup cleanly disables high tier.
    5. Low-tier CHARGE slot emits target_charge_w == 1500 W (written to REG_FORCE_CHARGE_W 42020).
    6. config/astrameter/config.ini.example is valid INI with commented anti-trickle keys.
    """
    import configparser
    from pathlib import Path

    t0 = datetime(2027, 1, 15, 0, 0, tzinfo=timezone.utc)
    cal = CalibrationSnapshot(base_load_w=450.0, pv_factor=1.0, measured_rte=0.80)
    batt_2500 = BatteryConfig(
        max_charge_w=2500,
        max_discharge_w=2500,
        charge_low_tier_w=1500,
        charge_high_tier_rte_penalty=0.03,
        discharge_low_tier_w=1500,
        discharge_high_tier_rte_penalty=0.03,
    )

    # 1. Long flat cheap night (20 quarters at €0.04 spot) before expensive evening -> stays in 1500 W low tier
    long_night = _make_slots([0.04] * 20 + [0.30] * 16, start=t0)
    plan_long = build_plan(
        price_slots=long_night,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt_2500,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    chg_long = [s for s in plan_long.slots[:20] if s.mode == BatteryMode.CHARGE]
    assert len(chg_long) >= 6
    assert all(s.target_charge_w == 1500 for s in chg_long)
    assert all(s.charge_grid_kwh <= 0.375 + 1e-4 for s in chg_long)
    assert "@ 1500 W" in chg_long[0].reason

    # 2. Short sharp dip (only 3 super-cheap quarters at €0.00 before €0.35 evening) -> scales up to 2500 W!
    short_dip = _make_slots([0.00] * 3 + [0.16] * 13 + [0.35] * 16, start=t0)
    plan_short = build_plan(
        price_slots=short_dip,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt_2500,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert plan_short.slots[0].mode == BatteryMode.CHARGE
    assert plan_short.slots[0].target_charge_w == 2500
    assert plan_short.slots[0].charge_grid_kwh > 0.50
    assert "@ 2500 W" in plan_short.slots[0].reason

    # 3. Export discharge: broad flat peak (16q at €0.45 spot) stays in 1500 W low tier,
    #    while a short sharp spike (2q at €0.70 spot) scales up to 2500 W high tier!
    broad_exp = _make_slots([0.45] * 16 + [0.05] * 8, start=t0)
    plan_broad_exp = build_plan(
        price_slots=broad_exp,
        pv_forecast={},
        current_soc_pct=100.0,
        calibration=cal,
        battery_cfg=batt_2500,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=True),
        now_utc=t0,
    )
    exp_broad = [s for s in plan_broad_exp.slots[:16] if s.mode == BatteryMode.EXPORT]
    assert len(exp_broad) >= 6
    assert all(s.target_discharge_w == 1500 for s in exp_broad)

    sharp_exp = _make_slots([0.70] * 2 + [0.15] * 14, start=t0)
    plan_sharp_exp = build_plan(
        price_slots=sharp_exp,
        pv_forecast={},
        current_soc_pct=100.0,
        calibration=cal,
        battery_cfg=batt_2500,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=True),
        now_utc=t0,
    )
    assert plan_sharp_exp.slots[0].mode == BatteryMode.EXPORT
    assert plan_sharp_exp.slots[0].target_discharge_w == 2500

    # 4. Backward compatibility: penalty=0.0 uses full 2500 W even on flat night; 800 W setup disables high tier cleanly
    batt_zero_pen = batt_2500.model_copy(
        update={"charge_high_tier_rte_penalty": 0.0, "discharge_high_tier_rte_penalty": 0.0}
    )
    plan_zero_pen = build_plan(
        price_slots=long_night,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt_zero_pen,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert plan_zero_pen.slots[0].mode == BatteryMode.CHARGE
    assert plan_zero_pen.slots[0].target_charge_w == 2500

    batt_800 = BatteryConfig(
        max_charge_w=800,
        max_discharge_w=800,
        charge_low_tier_w=1500,
        charge_high_tier_rte_penalty=0.03,
        discharge_low_tier_w=1500,
        discharge_high_tier_rte_penalty=0.03,
    )
    plan_800 = build_plan(
        price_slots=long_night,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt_800,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert plan_800.slots[0].mode == BatteryMode.CHARGE
    assert plan_800.slots[0].target_charge_w == 800

    # 5. AstraMeter config.ini.example is valid INI with commented anti-trickle keys
    ini_path = Path(__file__).resolve().parents[1] / "config" / "astrameter" / "config.ini.example"
    raw_ini = ini_path.read_text(encoding="utf-8")
    parser = configparser.ConfigParser()
    parser.read_string(raw_ini)
    assert parser.get("GENERAL", "DEVICE_TYPE") == "ct002"
    assert "# MIN_DISCHARGE_POWER" in raw_ini
    assert "# MIN_POWER_HYSTERESIS" in raw_ini
    assert "# MIN_CHARGE_POWER" in raw_ini


def test_pass2_high_soc_unmask_requires_pv_surplus_not_cheap_winter_noon() -> None:
    """Pass 2 high_soc_profitable must NOT flip cheap winter noon (PV=413 W < Load=450 W, zero surplus)
    from HOLD to DISCHARGE when battery is 98% full and an expensive evening peak follows.
    """
    t0 = datetime(2026, 12, 28, 10, 45, tzinfo=timezone.utc)  # 11:45 CET
    cal = CalibrationSnapshot(base_load_w=450.0, pv_factor=1.0, measured_rte=0.80)
    batt = BatteryConfig(max_charge_w=2500, max_discharge_w=1200)
    # 8 cheap noon quarters (€0.03 spot -> €0.163 buy) with PV=413 W (< 450 W load), followed by 16 expensive evening quarters (€0.16 spot -> €0.32 buy)
    slots = _make_slots([0.03] * 8 + [0.16] * 16, start=t0)
    pv_map = {
        slots[i].start_utc: PvForecastSlot(start_utc=slots[i].start_utc, raw_w=413.0)
        for i in range(8)
    }
    plan = build_plan(
        price_slots=slots,
        pv_forecast=pv_map,
        current_soc_pct=98.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert plan.slots[0].mode == BatteryMode.HOLD
    assert plan.slots[0].expected_soc_pct == pytest.approx(98.0, abs=0.1)


def test_planner_review_gaps_multiplane_2tier_validation_and_post_balance(monkeypatch) -> None:
    """Covers review gaps:
    1. Multi-plane PV integration in build_plan() (including NaN / missing DNI fallback).
    2. FORCE_STANDBY (absorbs_pv_in_hold=False) at 50% SoC with prev_mode=HOLD (exercises Pass 2.5 guard).
    3. 2-tier mixed PV+grid charge, 2-tier DISCHARGE (2200 W load), and 2-tier balancing_hard min_slots.
    4. Pass 3 balancing_hard does NOT label a later economic CHARGE block after hard_balance_end_idx as balancing.
    5. Base LP RuntimeError propagation & short-horizon balancing_hard shadow price finiteness.
    6. Finite-perturbation verification of LP shadow price lambda_0.
    7. Input validation (rte > 1, pv_factor < 0/NaN, base_load < 0, NaN quantiles fallback, unsorted non-UTC slots, non-multiple max_charge_w=825).
    """
    import math
    from zoneinfo import ZoneInfo

    import venuspilot.core.planner as planner_mod
    from venuspilot.core.config import CalibrationConfig
    from venuspilot.core.planner import _solve_lp

    t0 = datetime(2027, 6, 15, 10, 0, tzinfo=timezone.utc)
    batt = BatteryConfig(max_charge_w=2500, max_discharge_w=2500)

    # 1. Multi-plane PV integration in build_plan() + NaN DNI fallback
    mp_slots = _make_slots([0.05] * 4 + [0.30] * 4, start=t0)
    mp_cal = CalibrationSnapshot(
        base_load_w=400.0,
        pv_factor=0.85,
        measured_rte=0.80,
        pv_multiplane={
            "status": "active",
            "blend_weight": 1.0,
            "weights_kwp": {"east": 2.0, "south": 0.0, "west": 2.0, "flat": 0.0},
        },
    )
    mp_pv = {
        mp_slots[0].start_utc: PvForecastSlot(start_utc=mp_slots[0].start_utc, raw_w=1000.0, dni_w_m2=700.0, dhi_w_m2=100.0),
        mp_slots[1].start_utc: PvForecastSlot(start_utc=mp_slots[1].start_utc, raw_w=1000.0, dni_w_m2=float("nan"), dhi_w_m2=100.0),
    }
    p_mp = build_plan(
        price_slots=mp_slots,
        pv_forecast=mp_pv,
        current_soc_pct=50.0,
        calibration=mp_cal,
        calibration_cfg=CalibrationConfig(pv_multiplane_enabled=True),
        battery_cfg=batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert p_mp.slots[0].pv_pred_w > 1500.0  # 2 kWp E + 2 kWp W at noon >> 850 W single-factor
    assert p_mp.slots[1].pv_pred_w == pytest.approx(850.0, abs=1.0)  # NaN DNI cleanly falls back to 1000 * 0.85

    # 2. FORCE_STANDBY at 50% SoC (prev_mode=HOLD) -> enters Pass 2.5 and MUST stay DISCHARGE to absorb PV!
    fs_slots = _make_slots([0.10] * 4 + [0.30] * 8, start=t0)
    fs_pv = {fs_slots[i].start_utc: PvForecastSlot(start_utc=fs_slots[i].start_utc, raw_w=1500.0) for i in range(4)}
    p_fs50 = build_plan(
        price_slots=fs_slots,
        pv_forecast=fs_pv,
        current_soc_pct=50.0,
        calibration=CalibrationSnapshot(base_load_w=450.0, pv_factor=1.0, measured_rte=0.80),
        battery_cfg=BatteryConfig(max_charge_w=800, max_discharge_w=800),
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.05, allow_grid_export_arbitrage=False),
        absorbs_pv_in_hold=False,
        prev_mode=BatteryMode.HOLD,
        now_utc=t0,
    )
    assert p_fs50.slots[0].mode == BatteryMode.DISCHARGE
    assert p_fs50.slots[0].charge_pv_kwh > 0.0

    # 3a. 2-tier mixed PV (1000 W) + grid (1000 W) spanning low+high tiers, and 2-tier DISCHARGE (2200 W house load)
    t2_batt = BatteryConfig(
        max_charge_w=2500,
        max_discharge_w=2500,
        charge_low_tier_w=1500,
        charge_high_tier_rte_penalty=0.03,
        discharge_low_tier_w=1500,
        discharge_high_tier_rte_penalty=0.03,
    )
    mix_slots = _make_slots([0.00] * 2 + [0.35] * 4, start=t0)
    mix_pv = {mix_slots[i].start_utc: PvForecastSlot(start_utc=mix_slots[i].start_utc, raw_w=1450.0) for i in range(2)}
    p_mix = build_plan(
        price_slots=mix_slots,
        pv_forecast=mix_pv,
        current_soc_pct=20.0,
        calibration=CalibrationSnapshot(base_load_w=2200.0, pv_factor=1.0, measured_rte=0.80),
        battery_cfg=t2_batt,
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert p_mix.slots[0].mode == BatteryMode.CHARGE
    assert p_mix.slots[2].mode == BatteryMode.DISCHARGE
    assert p_mix.slots[2].discharge_kwh > 0.375  # > 1500 W low tier -> uses 2-tier house discharge!

    # 3b. 2-tier balancing_hard with eta_c_high < rte MUST stay feasible (never None shadow price)
    hb_2t = build_plan(
        price_slots=_make_slots([0.10] * 24, start=t0),
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80),
        battery_cfg=t2_batt.model_copy(update={"charge_low_tier_w": 800, "charge_high_tier_rte_penalty": 0.08}),
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        balancing_hard=True,
        now_utc=t0,
    )
    assert all(s.marginal_energy_value_eur_kwh is not None for s in hb_2t.slots)
    assert max(s.expected_soc_pct for s in hb_2t.slots) >= 99.5

    # 4. Pass 3 balancing_hard after completion: second economic CHARGE block later must NOT be labeled balancing
    hb_post_spots = [0.10] * 2 + [0.40] * 8 + [0.02] * 4 + [0.40] * 6
    p_hb_post = build_plan(
        price_slots=_make_slots(hb_post_spots, start=t0),
        pv_forecast={},
        current_soc_pct=96.0,
        calibration=CalibrationSnapshot(base_load_w=800.0, pv_factor=1.0, measured_rte=0.80),
        battery_cfg=BatteryConfig(nominal_capacity_kwh=2.0, usable_capacity_kwh=1.5, max_charge_w=800, max_discharge_w=800),
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        balancing_hard=True,
        now_utc=t0,
    )
    assert "100% cell balancing active" in p_hb_post.slots[0].reason
    later_chgs = [s for s in p_hb_post.slots[10:14] if s.mode == BatteryMode.CHARGE]
    assert later_chgs and all("100% cell balancing active" not in s.reason for s in later_chgs)

    # 5a. Short-horizon balancing_hard shadow prices stay finite and bounded
    p_hb_short = build_plan(
        price_slots=_make_slots([0.10] * 4, start=t0),
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80),
        battery_cfg=BatteryConfig(max_charge_w=800, max_discharge_w=800),
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        balancing_hard=True,
        now_utc=t0,
    )
    assert all(s.marginal_energy_value_eur_kwh is not None and math.isfinite(s.marginal_energy_value_eur_kwh) for s in p_hb_short.slots)

    # 5b. Base LP failure propagates RuntimeError cleanly
    def _boom(*args, **kwargs):
        raise RuntimeError("forced base LP failure")

    monkeypatch.setattr(planner_mod, "_solve_lp", _boom)
    with pytest.raises(RuntimeError, match="forced base LP failure"):
        build_plan(
            price_slots=_make_slots([0.10] * 4, start=t0),
            pv_forecast={},
            current_soc_pct=50.0,
            calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80),
            battery_cfg=BatteryConfig(),
            planner_cfg=PlannerConfig(),
        )
    monkeypatch.undo()

    # 6. True finite-perturbation verification of LP shadow price lambda_0 (dCost / dE_init == -lambda_0)
    def _lp_obj(e_start: float) -> tuple[float, float]:
        buys = [0.22] * 4 + [0.46] * 4
        sells = [0.05] * 8
        loads = [0.15] * 8
        cg, cpv, dh, de, en, lam = _solve_lp(
            buy_prices=buys,
            sell_prices=sells,
            net_loads_kwh=loads,
            pv_surpluses_kwh=[0.0] * 8,
            e_init=e_start,
            e_max=4.70,
            max_chg_kwh=0.20,
            max_dis_kwh=0.20,
            rte=0.80,
            degradation=0.02,
            min_arbitrage_margin=0.01,
            tie_breaker=0.001,
            terminal_value=0.18,
        )
        cost = sum(
            (buys[k] + 0.01 + 0.001 + 1e-5 * k) * cg[k]
            + (0.02 - buys[k] + 0.001 + 1e-5 * k) * dh[k]
            for k in range(8)
        ) - 0.18 * en[-1]
        return float(cost), float(lam[0])

    c0, lam0 = _lp_obj(0.40)
    c1, _ = _lp_obj(0.41)
    assert (c0 - c1) / 0.01 == pytest.approx(lam0, abs=1e-4)

    # 7. Input validation & edge cases (rte > 1, pv_factor < 0/NaN, base_load < 0, NaN quantiles, unsorted non-UTC, 825 W cap)
    for bad_cal in (
        CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=1.05),
        CalibrationSnapshot(base_load_w=400.0, pv_factor=-0.1, measured_rte=0.80),
        CalibrationSnapshot(base_load_w=400.0, pv_factor=float("nan"), measured_rte=0.80),
        CalibrationSnapshot(base_load_w=-10.0, pv_factor=1.0, measured_rte=0.80),
    ):
        with pytest.raises(ValueError):
            build_plan(
                price_slots=_make_slots([0.10] * 4, start=t0),
                pv_forecast={},
                current_soc_pct=50.0,
                calibration=bad_cal,
                battery_cfg=BatteryConfig(),
                planner_cfg=PlannerConfig(),
            )

    # NaN inside load_profile_quantiles falls back cleanly to load_profile_w
    nan_q_cal = CalibrationSnapshot(
        base_load_w=400.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={"night": 350.0, "morning": 450.0, "afternoon": 500.0, "evening_peak": 650.0, "late_evening": 450.0},
        load_profile_quantiles={"morning": {"p25": float("nan"), "p50": 450.0, "p75": 600.0}},
    )
    # Unsorted non-UTC (Europe/Amsterdam) slots + non-multiple max_charge_w=825
    cet = ZoneInfo("Europe/Amsterdam")
    unsorted_slots = [
        PriceSlot(
            (t0 + timedelta(minutes=15 * i)).astimezone(cet),
            (t0 + timedelta(minutes=15 * (i + 1))).astimezone(cet),
            0.02 if i < 2 else 0.35,
            0.15 if i < 2 else 0.55,
            0.02,
        )
        for i in (3, 1, 0, 2)
    ]
    p_edge = build_plan(
        price_slots=unsorted_slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=nan_q_cal,
        battery_cfg=BatteryConfig(max_charge_w=825, max_discharge_w=825, power_step_w=50),
        planner_cfg=PlannerConfig(allow_grid_export_arbitrage=False),
        now_utc=t0,
    )
    assert p_edge.horizon_quarters == 4
    assert p_edge.slots[0].base_load_w == pytest.approx(500.0, abs=0.1)  # 12:00 CEST = afternoon block
    assert p_edge.slots[0].target_charge_w <= 800 and p_edge.slots[0].target_charge_w % 50 == 0
