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

    # Cheap first (6 cheap quarters = 0.96 kWh < 1.50 kWh peak demand, so all 6 are genuinely needed)
    # -> LADEN stays LADEN when ev_block_grid_charging=False (default), and switches to EV-PAUZE when True!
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
    assert plan_cheap_ev.slots[0].mode == BatteryMode.LADEN

    plan_cheap_ev_blocked = build_plan(
        price_slots=cheap_first,
        pv_forecast={},
        current_soc_pct=15.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(ev_block_grid_charging=True),
        ev_charging=True,
    )
    assert plan_cheap_ev_blocked.slots[0].mode == BatteryMode.EV_PAUZE
    assert plan_cheap_ev_blocked.slots[0].target_charge_w == 0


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


def test_min_arbitrage_margin_blocks_marginal_grid_charge_but_allows_pv_storage() -> None:
    """`min_arbitrage_margin_eur` (0.02) applies ONLY to grid charging (`c_grid`), NOT PV storage."""
    batt = BatteryConfig()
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
    assert all(s.mode != BatteryMode.LADEN for s in plan_grid_blocked.slots)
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
    assert any(s.mode == BatteryMode.LADEN for s in plan_grid_zero_margin.slots[:8])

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
    assert any(s.mode == BatteryMode.ONTLADEN for s in plan_pv.slots[8:])


def test_hard_balance_pauses_in_neutraal_during_peak_and_resumes_laden() -> None:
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
        planner_cfg=PlannerConfig(),
        balancing_hard=True,
    )
    assert plan1.balancing_active is True
    # Must pause in NEUTRAAL during peak (preserving 60% SoC, no discharging!)
    assert all(s.mode == BatteryMode.NEUTRAAL for s in plan1.slots[:8])
    assert plan1.slots[7].expected_soc_pct == pytest.approx(60.0, abs=0.2)
    assert "gepauzeerd" in plan1.slots[0].reason.lower()
    # Must resume LADEN right after peak and finish to 100%
    assert plan1.slots[8].mode == BatteryMode.LADEN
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
        planner_cfg=PlannerConfig(),
        balancing_hard=True,
    )
    assert all(s.mode == BatteryMode.LADEN for s in plan2.slots[:6])
    soc_before_peak = plan2.slots[5].expected_soc_pct
    assert soc_before_peak > 65.0
    assert all(s.mode == BatteryMode.NEUTRAAL for s in plan2.slots[6:14])
    assert plan2.slots[13].expected_soc_pct == pytest.approx(soc_before_peak, abs=0.2)
    assert plan2.slots[14].mode == BatteryMode.LADEN
    assert max(s.expected_soc_pct for s in plan2.slots[14:]) >= 99.5


def test_negative_epex_without_sell_clamp_incentivizes_pv_absorption() -> None:
    """Negative EPEX keeps sell_eur_kwh < 0 (no max(0, ...)) so battery avoids export penalty."""
    tariff = TariffConfig()
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)

    # Spot = -0.10 -> sell = -0.08 (< 0!), buy = +0.0055.
    # Later evening spot = +0.02 -> buy = +0.1507 (net discharge value = 0.0907 > storm-day v_end 0.0665).
    slots = _make_slots([-0.10] * 8 + [0.02] * 16, start=t0)
    assert slots[0].sell_eur_kwh == pytest.approx(-0.08, abs=1e-9)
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
        planner_cfg=PlannerConfig(),
    )
    # Absorbs PV surplus to avoid paying -€0.08/kWh export fee, and discharges later
    assert sum(s.charge_pv_kwh for s in plan.slots[:8]) > 1.0
    assert any(s.mode == BatteryMode.ONTLADEN for s in plan.slots[8:])


def test_summer_1800_pv_masking_unmasks_to_ontladen() -> None:
    """Summer 18:00: PV=600W > base_load=340W, SoC=98%, buy=0.394 vs cheaper night discharge -> ONTLADEN."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=340.0, pv_factor=1.0, measured_rte=0.80)
    t0 = datetime(2027, 7, 12, 16, 0, tzinfo=timezone.utc)  # 18:00 CEST

    # 18:00-19:45: high evening peak (buy=0.394, sell=0.241) with 600 W late summer sun
    # 20:00-01:45: lower night prices (buy=0.30 -> 0.25) with 0 W PV where LP schedules ONTLADEN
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
        planner_cfg=PlannerConfig(),
    )
    # Even though pv_pred (600 W) >= base_load (340 W) gives net_load=0 in LP,
    # 18:00 buy=0.394 >= min_discharge_price (and SoC=98% >= 95%) -> MUST be ONTLADEN!
    assert plan.slots[0].mode == BatteryMode.ONTLADEN
    assert all(s.mode == BatteryMode.ONTLADEN for s in plan.slots[:8])

    # Midday cheaper solar (buy=0.250 vs evening 0.350 -> not cheap enough to grid-charge,
    # and cheaper than evening discharge at SoC=60% < 95%) must stay NEUTRAAL (protected for evening!)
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
        planner_cfg=PlannerConfig(),
    )
    assert plan_midday.slots[0].mode == BatteryMode.NEUTRAAL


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
        planner_cfg=PlannerConfig(),
        balancing_soft=True,
    )
    assert plan.balancing_active is True
    assert len(plan.slots) == 16
    assert any(s.mode == BatteryMode.LADEN for s in plan.slots)
    assert plan.slots[-1].expected_soc_pct > 50.0

    # At SoC=99.5% during soft balance (off-peak, no PV surplus), hold LADEN to finish 10m taper
    plan_taper = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=99.5,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
        balancing_soft=True,
    )
    assert plan_taper.slots[0].mode == BatteryMode.LADEN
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
        planner_cfg=PlannerConfig(),
    )
    # Simultaneous discharge MUST be zero on all extreme-negative slots!
    assert all(s.discharge_kwh == pytest.approx(0.0, abs=1e-9) for s in plan.slots[:8])
    assert plan.slots[0].mode == BatteryMode.LADEN
    assert plan.slots[0].expected_soc_pct > 50.0
    assert 50.0 < plan.slots[0].target_soc_pct <= 100.0


def test_pv_unmasking_when_net_load_below_threshold_and_pv_positive() -> None:
    """Item 3: base_load=400W, pv_pred=350W (net=50W < 100W threshold), SoC=80%, buy=0.39 -> ONTLADEN."""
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
        planner_cfg=PlannerConfig(),
    )
    assert plan.slots[0].mode == BatteryMode.ONTLADEN
    assert all(s.mode == BatteryMode.ONTLADEN for s in plan.slots[:8])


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
        planner_cfg=PlannerConfig(),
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
        planner_cfg=PlannerConfig(),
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
        planner_cfg=PlannerConfig(),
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
        planner_cfg=PlannerConfig(),
        tariff_cfg=tariff,
        tomorrow_available=True,
    )
    assert all(s.mode != BatteryMode.LADEN for s in plan_eoh.slots[-24:])

    # 3. Negative spot at end of horizon (< fixed_buy_floor 0.1265) STILL charges and v_end does NOT collapse to 0!
    storm_slots = _make_slots([-0.10] * 96, start=t_day)
    plan_storm = build_plan(
        price_slots=storm_slots,
        day_reference_slots=storm_slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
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
        planner_cfg=PlannerConfig(),
        tariff_cfg=tariff,
    )
    assert plan_storm_mixed.terminal_value_eur_kwh > 0.15
    assert any(s.mode == BatteryMode.LADEN for s in plan_storm_mixed.slots[-24:])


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
        planner_cfg=PlannerConfig(),
        balancing_hard=True,
        tomorrow_available=False,
    )
    # Must NOT pause hard balance at 20:00!
    assert plan.slots[0].mode == BatteryMode.LADEN


def test_min_charge_block_quarters_suppresses_isolated_noise_spike_only() -> None:
    """Audit 1.1a: Isolated 1-quarter LADEN noise dip is suppressed unless continuing LADEN or negative spot."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    # Single 1-quarter dip (0.01) surrounded by 0.06, followed by peak 0.35 -> LP wants 1q at t=0
    spots = [0.01] + [0.06] * 15 + [0.35] * 4
    slots = _make_slots(spots)

    # Starting fresh from NEUTRAAL -> isolated 1-quarter LADEN suppressed to NEUTRAAL!
    plan_fresh = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=85.0,  # Only ~1 quarter needed to cover small peak
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_charge_block_quarters=2),
        prev_mode=BatteryMode.NEUTRAAL,
    )
    assert plan_fresh.slots[0].mode == BatteryMode.NEUTRAAL

    # Continuing an existing LADEN block (prev_mode=LADEN) -> allowed!
    plan_cont = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_charge_block_quarters=2),
        prev_mode=BatteryMode.LADEN,
    )
    assert plan_cont.slots[0].mode == BatteryMode.LADEN

    # Genuinely negative spot (spot=-0.05 -> buy=0.066 < fixed_buy_floor 0.1265) -> 1q LADEN allowed!
    neg_spots = [-0.05] + [0.06] * 15 + [0.35] * 4
    plan_neg = build_plan(
        price_slots=_make_slots(neg_spots),
        pv_forecast={},
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(min_charge_block_quarters=2),
        prev_mode=BatteryMode.NEUTRAAL,
    )
    assert plan_neg.slots[0].mode == BatteryMode.LADEN


def test_mode_hysteresis_holds_neutraal_ontladen_without_overriding_safety() -> None:
    """Audit 2.4: Cutoff hysteresis prevents NEUTRAAL<->ONTLADEN chatter but never overrides EV/min_soc."""
    batt = BatteryConfig()
    cal = CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.80)
    t0 = datetime(2027, 1, 12, 12, 0, tzinfo=timezone.utc)
    # Slot 0 is barely above cutoff (~0.270), followed by mix of NEUTRAAL (0.260) and ONTLADEN (0.280)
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

    # Without hysteresis: LP wants ONTLADEN on slot 0 (0.272 > 0.260, enough charge for 13 slots)
    plan_no_hyst = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=45.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.0),
        prev_mode=BatteryMode.NEUTRAAL,
    )
    assert plan_no_hyst.slots[0].mode == BatteryMode.ONTLADEN

    # With 0.015 hysteresis and prev_mode=NEUTRAAL: |0.272 - 0.270| = 0.002 < 0.015 -> stays NEUTRAAL!
    plan_hyst = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=45.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.015),
        prev_mode=BatteryMode.NEUTRAAL,
    )
    assert plan_hyst.slots[0].mode == BatteryMode.NEUTRAAL
    assert "hysterese" in plan_hyst.slots[0].reason.lower()

    # Never overrides min_soc (12% stays NEUTRAAL even if prev_mode=ONTLADEN) or EV-PAUZE
    plan_empty = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.015),
        prev_mode=BatteryMode.ONTLADEN,
    )
    assert plan_empty.slots[0].mode == BatteryMode.NEUTRAAL

    plan_ev = build_plan(
        price_slots=slots,
        pv_forecast={},
        current_soc_pct=45.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(mode_hysteresis_eur=0.015),
        prev_mode=BatteryMode.ONTLADEN,
        ev_charging=True,
    )
    assert plan_ev.slots[0].mode == BatteryMode.EV_PAUZE


def test_pv_unmasked_reason_distinguishes_surplus_charging_from_deficit() -> None:
    """Audit 1.2b: Summer 16:00 with PV surplus says 'PV laden + stand-by', not misleading discharge text."""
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
        planner_cfg=PlannerConfig(),
    )
    # Slot 0: PV 800 W > 340 W (surplus charging)
    assert plan.slots[0].mode == BatteryMode.ONTLADEN
    assert "pv laden + stand-by" in plan.slots[0].reason.lower()
    # Slot 2: PV 300 W < 340 W (small net deficit < 100 W threshold)
    assert plan.slots[2].mode == BatteryMode.ONTLADEN
    assert "piekvraag dekken bij zon" in plan.slots[2].reason.lower()


def test_planner_per_slot_load_profile_charges_more_for_avondpiek_and_middag_airco() -> None:
    """5-block load profile uses higher L_t in avondpiek & middag (airco) and charges more when spread pays."""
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

    # Compare flat 400 W vs 5-block profile with 800 W avondpiek
    cal_flat = CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.80)
    cal_prof = CalibrationSnapshot(
        base_load_w=400.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={
            "nacht": 400.0,
            "ochtend": 450.0,
            "middag": 450.0,
            "avondpiek": 800.0,
            "late_avond": 450.0,
        },
    )
    plan_flat = build_plan(
        price_slots=slots,
        day_reference_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal_flat,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
    )
    plan_prof = build_plan(
        price_slots=slots,
        day_reference_slots=slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal_prof,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
    )
    chg_flat = sum(s.charge_grid_kwh for s in plan_flat.slots)
    chg_prof = sum(s.charge_grid_kwh for s in plan_prof.slots)
    assert chg_prof > chg_flat + 1.0
    # Verify per-slot base_load_w matches block hours (02:00=400, 14:00=450, 19:00=800)
    assert plan_prof.slots[8].base_load_w == 400.0
    assert plan_prof.slots[56].base_load_w == 450.0
    assert plan_prof.slots[76].base_load_w == 800.0

    # Summer airco scenario: middag = 1300 W eats into 1400 W PV -> only 100 W PV surplus left
    # so planner grid-charges during cheap midday dip (spot=0.00) for evening peak (spot=0.35)!
    t_sum = datetime(2027, 7, 15, 12, 0, tzinfo=tz).astimezone(timezone.utc)
    sum_spots = [0.00] * 20 + [0.35] * 16  # 12:00-17:00 cheap, 17:00-21:00 peak
    sum_slots = _make_slots(sum_spots, start=t_sum)
    sum_pv = {
        sum_slots[i].start_utc: PvForecastSlot(start_utc=sum_slots[i].start_utc, raw_w=1400.0 if i < 20 else 0.0)
        for i in range(36)
    }
    cal_no_airco = CalibrationSnapshot(
        base_load_w=350.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={"nacht": 350.0, "ochtend": 400.0, "middag": 400.0, "avondpiek": 700.0, "late_avond": 400.0},
    )
    cal_airco = CalibrationSnapshot(
        base_load_w=350.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={"nacht": 350.0, "ochtend": 400.0, "middag": 1300.0, "avondpiek": 700.0, "late_avond": 400.0},
    )
    plan_no_airco = build_plan(
        price_slots=sum_slots, pv_forecast=sum_pv, current_soc_pct=12.0,
        calibration=cal_no_airco, battery_cfg=batt, planner_cfg=PlannerConfig(),
    )
    plan_airco = build_plan(
        price_slots=sum_slots, pv_forecast=sum_pv, current_soc_pct=12.0,
        calibration=cal_airco, battery_cfg=batt, planner_cfg=PlannerConfig(),
    )
    # Without airco: 1000 W PV surplus easily fills battery for free (0 kWh grid charge!)
    assert sum(s.charge_grid_kwh for s in plan_no_airco.slots[:20]) == pytest.approx(0.0, abs=1e-6)
    # With 1300 W airco: only 100 W PV surplus left -> MUST grid-charge in cheap midday dip!
    assert sum(s.charge_grid_kwh for s in plan_airco.slots[:20]) > 2.0
    assert plan_airco.slots[0].base_load_w == 1300.0


def test_pass25_hysteresis_immune_to_empty_battery_and_pv_unmasked_cutoff_inversion() -> None:
    """SIL-4 #1: Empty-battery 0.48 NEUTRAAL & PV-unmasked 0.23 ONTLADEN must NOT poison Pass 2.5 cutoff."""
    from venuspilot.config import CalibrationConfig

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
        prev_mode=BatteryMode.NEUTRAAL,
        now_utc=t0,
    )
    # Without poisoned cutoff=0.355, slot[0] MUST follow LP choice ONTLADEN (not falsely held in NEUTRAAL!)
    assert plan.slots[0].mode == BatteryMode.ONTLADEN


def test_v_end_storm_day_stays_positive_and_uses_cached_full_day_fallback() -> None:
    """SIL-4 #2: Storm day (avg=0.05) stays > 0 via fixed_buy_floor; incomplete day uses cached full-day prices."""
    from venuspilot.planner import _compute_terminal_value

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
    # max(0.05, 0.1265) - 0.06 = 0.0665 > 0.0!
    assert v_storm == pytest.approx(0.0665, abs=1e-4)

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
    assert v_cached == pytest.approx(0.19, abs=1e-4)


def test_suppressed_laden_spike_never_flipped_to_ontladen_by_pass2_or_pass25() -> None:
    """SIL-4 #3: Suppressed 1-quarter LADEN at t=0 MUST stay NEUTRAAL (never flipped to ONTLADEN)."""
    from venuspilot.config import CalibrationConfig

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
        planner_cfg=PlannerConfig(min_charge_block_quarters=2),
        calibration_cfg=ccfg,
        prev_mode=BatteryMode.NEUTRAAL,
        now_utc=t0,
    )
    assert plan.slots[0].charge_grid_kwh > 0.05
    assert plan.slots[0].mode == BatteryMode.NEUTRAAL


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
        planner_cfg=PlannerConfig(),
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
        planner_cfg=PlannerConfig(),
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
        planner_cfg=PlannerConfig(),
        now_utc=t0,
    )
    assert len(plan_nan.slots) == 2


def test_planner_1c_export_fail_closed_soft_balance_negative_pv_skewed_ts_and_input_validation() -> None:
    """Commit 1C: fail-closed export arbitrage, soft-balance sell_price ranking, ±5s snap, ref dedup/NaN, hard-balance peaks."""
    import math

    from pydantic import ValidationError

    from venuspilot.planner import (
        _compute_terminal_value,
        _identify_peak_slots,
        _normalize_contiguous_slots,
        _pick_soft_balance_slot,
    )

    # 1. allow_grid_export_arbitrage=True MUST fail closed in PlannerConfig!
    with pytest.raises(ValidationError, match="Export arbitrage is not yet implemented"):
        PlannerConfig(allow_grid_export_arbitrage=True)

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
        planner_cfg=PlannerConfig(),
        day_reference_slots=hb_slots,
        balancing_hard=True,
        now_utc=day_start,
    )
    # Slots 4..11 are expensive peaks AFTER balance completed around slot 1 -> MUST be allowed to ONTLADEN!
    assert any(s.mode == BatteryMode.ONTLADEN for s in plan_hb.slots[4:12])

    # max_charge_w == 0 at 50% SoC during balancing_hard MUST NOT force LADEN with 0 W!
    plan_zero_chg = build_plan(
        price_slots=hb_slots[:12],
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=BatteryConfig(max_charge_w=0),
        planner_cfg=PlannerConfig(),
        day_reference_slots=hb_slots,
        balancing_hard=True,
        now_utc=day_start,
    )
    assert plan_zero_chg.slots[0].mode == BatteryMode.NEUTRAAL

    # 6. build_plan input validation: rejects NaN SoC & invalid RTE (< 0.5), coerces NaN raw_pv -> 0.0
    with pytest.raises(ValueError, match="current_soc_pct"):
        build_plan(
            price_slots=hb_slots[:4],
            pv_forecast={},
            current_soc_pct=float("nan"),
            calibration=cal,
            battery_cfg=BatteryConfig(),
            planner_cfg=PlannerConfig(),
            now_utc=day_start,
        )
    with pytest.raises(ValueError, match="measured_rte"):
        build_plan(
            price_slots=hb_slots[:4],
            pv_forecast={},
            current_soc_pct=50.0,
            calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=0.85, measured_rte=0.0),
            battery_cfg=BatteryConfig(),
            planner_cfg=PlannerConfig(),
            now_utc=day_start,
        )
    plan_nan_pv = build_plan(
        price_slots=hb_slots[:4],
        pv_forecast={hb_slots[0].start_utc: PvForecastSlot(start_utc=hb_slots[0].start_utc, raw_w=float("nan"))},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(),
        now_utc=day_start,
    )
    assert plan_nan_pv.slots[0].pv_pred_w == 0.0


def test_soft_balance_does_not_set_42011_to_100pct_on_separate_night_arbitrage_block() -> None:
    """Commit 1 #5: Night arbitrage LADEN (~40% SoC) keeps target_soc < 50% even when tomorrow PV hits 100% under balancing_soft."""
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
        planner_cfg=PlannerConfig(),
        day_reference_slots=slots,
        balancing_soft=True,
        now_utc=t0,
    )
    assert plan.balancing_active is True
    night_laden = [s for s in plan.slots[:8] if s.mode == BatteryMode.LADEN]
    assert night_laden, "Expected cheap night arbitrage LADEN block for morning peak"
    # Night block stops well below 100% (solar fills battery to 100% later) -> crash-safety 42011 MUST stay < 65%, NOT 100%!
    assert all(s.target_soc_pct < 65.0 for s in night_laden)
    assert max(s.expected_soc_pct for s in plan.slots[40:68]) >= 99.0


def test_commit2_soft_balance_1q_topup_hard_balance_lp_fallback_and_ev_block_reason(monkeypatch) -> None:
    """Commit 2D: 1q soft-balance top-up not suppressed; hard-balance LP failure forces peak-aware LADEN/NEUTRAAL; EV reason."""
    import venuspilot.planner as planner_mod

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
    assert plan_topup.slots[0].mode == BatteryMode.LADEN
    assert plan_topup.slots[0].target_soc_pct == 100.0

    # 2. EV-PAUZE with ev_block_grid_charging=True on an otherwise LADEN slot gets refined reason text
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
    assert plan_ev_blk.slots[0].mode == BatteryMode.EV_PAUZE
    assert plan_ev_blk.slots[0].reason == "EV laadt — laden en ontladen gepauzeerd"

    # 3. If constrained hard-balance LP raises RuntimeError, Pass 1 MUST force LADEN / NEUTRAAL (NEVER ONTLADEN!)
    orig_solve = planner_mod._solve_lp
    calls = {"n": 0}

    def _fail_second_lp(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("Simulated hard-balance solver failure")
        return orig_solve(*args, **kwargs)

    monkeypatch.setattr(planner_mod, "_solve_lp", _fail_second_lp)
    # High prices at slots 1..4 so base LP wants ONTLADEN; hard balance fallback MUST force NEUTRAAL on peaks & LADEN on cheap!
    hb_spots = [0.05] + [0.55] * 4 + [0.05] * 20 + [0.25] * 71
    hb_slots = _make_slots(hb_spots, start=t0)
    plan_fb = build_plan(
        price_slots=hb_slots,
        pv_forecast={},
        current_soc_pct=85.0,
        calibration=cal,
        battery_cfg=BatteryConfig(),
        planner_cfg=PlannerConfig(),
        day_reference_slots=hb_slots,
        balancing_hard=True,
        now_utc=t0,
    )
    assert calls["n"] == 2
    assert plan_fb.slots[0].mode == BatteryMode.LADEN
    # Peak slots 1..4 during hard balance MUST be NEUTRAAL (never ONTLADEN from base LP!)
    assert all(plan_fb.slots[i].mode == BatteryMode.NEUTRAAL for i in range(1, 5))
    assert plan_fb.slots[5].mode == BatteryMode.LADEN
