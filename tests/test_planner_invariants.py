"""Property-based deterministic invariant fuzzer for `core/planner.py`."""

from __future__ import annotations

import logging
import math
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from venuspilot.core.config import BatteryConfig, PlannerConfig, TariffConfig
from venuspilot.core.models import BatteryMode, CalibrationSnapshot, PriceSlot, PvForecastSlot
from venuspilot.core.planner import _identify_peak_slots, _normalize_contiguous_slots, build_plan

TZ_NL = ZoneInfo("Europe/Amsterdam")


def _assert_plan_invariants(
    *,
    case_label: str,
    raw_slots: list[PriceSlot],
    cur_soc: float,
    cal: CalibrationSnapshot,
    batt: BatteryConfig,
    p_cfg: PlannerConfig,
    ev_chg: bool,
    bal_soft: bool,
    bal_hard: bool,
    home_state: str,
    absorbs_pv: bool,
    supports_pv_blk: bool,
    cal_cfg=None,
    day_reference_slots=None,
    plan,
) -> None:
    norm_slots, gap_indices = _normalize_contiguous_slots(raw_slots, max_quarters=p_cfg.horizon_quarters)
    n = len(plan.slots)
    assert n == plan.horizon_quarters == len(norm_slots) <= p_cfg.horizon_quarters, case_label
    assert math.isfinite(plan.terminal_value_eur_kwh) and plan.terminal_value_eur_kwh >= 0.0, case_label
    assert math.isfinite(plan.expected_solar_spill_today_kwh) and plan.expected_solar_spill_today_kwh >= 0.0, case_label
    if n == 0:
        return

    e_max = batt.usable_capacity_kwh
    e_cur = batt.soc_to_usable_kwh(cur_soc)
    rte = cal.measured_rte
    max_chg_kwh = (batt.round_power_w(batt.max_charge_w, batt.max_charge_w) / 1000.0) * 0.25
    max_dis_kwh = (batt.round_power_w(batt.max_discharge_w, batt.max_discharge_w) / 1000.0) * 0.25

    chg_low_kwh = min(max_chg_kwh, (batt.charge_low_tier_w / 1000.0) * 0.25)
    two_tier_chg = (max_chg_kwh - chg_low_kwh) > 1e-9 and batt.charge_high_tier_rte_penalty > 0.0
    eta_c_low = rte
    eta_c_high = max(0.50, rte - batt.charge_high_tier_rte_penalty) if two_tier_chg else rte
    p_chg_low = chg_low_kwh if two_tier_chg else max_chg_kwh

    dis_low_kwh = min(max_dis_kwh, (batt.discharge_low_tier_w / 1000.0) * 0.25)
    two_tier_dis = (max_dis_kwh - dis_low_kwh) > 1e-9 and batt.discharge_high_tier_rte_penalty > 0.0
    dis_high_factor = (1.0 / max(0.50, 1.0 - batt.discharge_high_tier_rte_penalty)) if two_tier_dis else 1.0
    p_dis_low = dis_low_kwh if two_tier_dis else max_dis_kwh

    ev_hlen = (
        0
        if not ev_chg
        else (1 if p_cfg.ev_lookahead_quarters == 0 else min(n, p_cfg.ev_lookahead_quarters))
    )
    shadow_cap = max(max((s.price_buy_eur for s in plan.slots), default=0.5), plan.terminal_value_eur_kwh) + 0.5001

    for t, sl in enumerate(plan.slots):
        ctx = f"{case_label} [slot={t}, mode={sl.mode.value}]"

        # A1: Strict 15-minute contiguity
        assert (sl.end_utc - sl.start_utc) == timedelta(minutes=15), ctx
        if t > 0:
            assert (sl.start_utc - plan.slots[t - 1].start_utc) == timedelta(minutes=15), ctx

        # A2 & B4: Finite values, SoC bounds, shadow price sanitization & LP feasibility
        for val in (
            sl.expected_soc_pct,
            sl.target_soc_pct,
            sl.charge_grid_kwh,
            sl.charge_pv_kwh,
            sl.discharge_kwh,
            sl.export_kwh,
            sl.pv_pred_w,
            sl.base_load_w,
            sl.price_spot_eur,
            sl.price_buy_eur,
            sl.price_sell_eur,
        ):
            assert math.isfinite(val), ctx
        assert sl.charge_grid_kwh >= 0.0 and sl.charge_pv_kwh >= 0.0, ctx
        assert sl.discharge_kwh >= 0.0 and sl.export_kwh >= 0.0, ctx
        assert batt.min_soc_pct - 1e-4 <= sl.expected_soc_pct <= batt.max_soc_pct + 1e-4, ctx
        assert batt.min_soc_pct - 1e-4 <= sl.target_soc_pct <= batt.max_soc_pct + 1e-4, ctx

        if not bal_soft:
            assert sl.marginal_energy_value_eur_kwh is not None, f"{ctx}: LP solver fell back (infeasible)"
        if sl.marginal_energy_value_eur_kwh is not None:
            assert 0.0 <= sl.marginal_energy_value_eur_kwh <= shadow_cap, ctx
            if bal_soft:
                assert sl.marginal_energy_value_eur_kwh < 9.0, f"{ctx}: soft-balance slack penalty leaked"

        # A3: Exact 2-tier 1st-Law energy conservation
        soc_before = cur_soc if t == 0 else plan.slots[t - 1].expected_soc_pct
        c_tot = sl.charge_grid_kwh + sl.charge_pv_kwh
        c_lo = min(c_tot, p_chg_low)
        c_hi = max(0.0, c_tot - c_lo)
        d_tot = sl.discharge_kwh + sl.export_kwh
        d_lo = min(d_tot, p_dis_low)
        d_hi = max(0.0, d_tot - d_lo)
        e_after = max(
            0.0,
            min(e_max, e_cur + eta_c_low * c_lo + eta_c_high * c_hi - d_lo - dis_high_factor * d_hi),
        )
        assert batt.usable_kwh_to_soc(e_after) == pytest.approx(sl.expected_soc_pct, abs=1e-4), ctx
        e_cur = e_after

        # A4 & A5: Inverter power caps, step rounding & mutual exclusivity
        assert c_tot <= max_chg_kwh + 1e-6, ctx
        assert d_tot <= max_dis_kwh + 1e-6, ctx
        assert 0 <= sl.target_charge_w <= batt.max_charge_w and sl.target_charge_w % batt.power_step_w == 0, ctx
        assert 0 <= sl.target_discharge_w <= batt.max_discharge_w and sl.target_discharge_w % batt.power_step_w == 0, ctx
        assert not (c_tot > 1e-6 and d_tot > 1e-6), f"{ctx}: simultaneous charge ({c_tot}) and discharge ({d_tot})"

        # B1 & B2: Mode <-> flow/setpoint/passthrough contracts
        if sl.mode == BatteryMode.CHARGE:
            assert d_tot == 0.0 and sl.target_discharge_w == 0 and not sl.block_pv_charge, ctx
            if batt.max_charge_w >= batt.power_step_w:
                assert sl.target_charge_w >= batt.power_step_w, ctx
            assert sl.charge_grid_kwh <= (sl.target_charge_w / 1000.0) * 0.25 + 1e-6, ctx
        elif sl.mode == BatteryMode.EXPORT:
            assert p_cfg.allow_grid_export_arbitrage and sl.price_sell_eur > 0.0, ctx
            assert c_tot == 0.0 and sl.target_charge_w == 0 and not sl.block_pv_charge, ctx
            if batt.max_discharge_w >= batt.power_step_w:
                assert sl.target_discharge_w >= batt.power_step_w, ctx
            assert d_tot > 1e-4, f"{ctx}: orphaned EXPORT on empty battery"
        elif sl.mode == BatteryMode.DISCHARGE:
            assert sl.charge_grid_kwh == 0.0 and sl.export_kwh == 0.0, ctx
            assert sl.target_charge_w == 0 and sl.target_discharge_w == 0 and not sl.block_pv_charge, ctx
            pv_keep = (not absorbs_pv) and sl.charge_pv_kwh >= 1e-4
            if soc_before <= batt.min_soc_pct + 0.2 and not pv_keep:
                assert d_tot >= 1e-4, f"{ctx}: orphaned DISCHARGE on empty battery (soc_before={soc_before:.2f}%)"
        else:
            assert sl.mode in {BatteryMode.HOLD, BatteryMode.EV_PAUSE}, ctx
            assert sl.charge_grid_kwh == 0.0 and d_tot == 0.0, ctx
            assert sl.target_charge_w == 0 and sl.target_discharge_w == 0, ctx
            assert sl.target_soc_pct == pytest.approx(batt.max_soc_pct), ctx
            if not absorbs_pv or sl.block_pv_charge:
                assert sl.charge_pv_kwh == 0.0, ctx

        if sl.block_pv_charge:
            assert sl.mode == BatteryMode.HOLD, ctx
            assert p_cfg.allow_pv_passthrough_hold and supports_pv_blk, ctx
            assert not bal_hard and not bal_soft, ctx

        # C1: EPEX forward-filled gap safety
        if t in gap_indices:
            assert sl.mode not in {BatteryMode.CHARGE, BatteryMode.EXPORT}, ctx
            assert sl.charge_grid_kwh == 0.0 and sl.export_kwh == 0.0, ctx

        # D3: When home_state == "away" with multi-block load_profile_w, base_load_w must equal night block
        if home_state == "away" and cal.load_profile_w:
            night_name = cal_cfg.night_block.name if cal_cfg is not None else "night"
            expected_night_w = cal.load_profile_w.get(night_name)
            if expected_night_w is not None:
                assert sl.base_load_w == pytest.approx(expected_night_w, abs=0.1), ctx

        # C2: EV fuse & drain guard inside lookahead horizon
        if ev_chg and t < ev_hlen:
            assert sl.mode not in {BatteryMode.HOLD, BatteryMode.EXPORT}, ctx
            if p_cfg.ev_block_grid_charging:
                assert sl.mode != BatteryMode.CHARGE and sl.charge_grid_kwh == 0.0, ctx
            if not p_cfg.ev_allow_peak_discharge or batt.max_discharge_w == 0:
                assert sl.mode != BatteryMode.DISCHARGE and sl.discharge_kwh == 0.0, ctx
            assert sl.charge_pv_kwh == 0.0, ctx

    # B3: Uniform target_soc_pct across contiguous EXPORT blocks (and non-hard-boundary CHARGE blocks)
    idx_b = 0
    while idx_b < n:
        m_b = plan.slots[idx_b].mode
        if m_b in {BatteryMode.CHARGE, BatteryMode.EXPORT}:
            end_b = idx_b
            while end_b + 1 < n and plan.slots[end_b + 1].mode == m_b:
                end_b += 1
            if m_b == BatteryMode.EXPORT or not bal_hard:
                tsocs = {plan.slots[k].target_soc_pct for k in range(idx_b, end_b + 1)}
                assert len(tsocs) == 1, f"{case_label}: non-uniform target_soc_pct {tsocs} in {m_b.value} block {idx_b}..{end_b}"
            idx_b = end_b + 1
        else:
            idx_b += 1

    # C3: expected_solar_spill_today_kwh matches effective post-EV unabsorbed solar
    today_loc = plan.slots[0].start_utc.astimezone(TZ_NL).date()
    eff_spill = 0.0
    for t, sl in enumerate(plan.slots):
        if sl.start_utc.astimezone(TZ_NL).date() == today_loc:
            eff_surp = 0.0 if (ev_chg and t < ev_hlen) else max(0.0, (sl.pv_pred_w - sl.base_load_w) / 1000.0 * 0.25)
            eff_spill += max(0.0, eff_surp - sl.charge_pv_kwh)
    assert plan.expected_solar_spill_today_kwh == pytest.approx(round(eff_spill, 2), abs=0.02), case_label

    # D1: Hard-balance completion & slot-0 enforcement
    if bal_hard and batt.max_charge_w >= batt.power_step_w:
        ref_for_peaks = day_reference_slots if day_reference_slots else norm_slots
        peaks = _identify_peak_slots(norm_slots, reference_slots=ref_for_peaks)
        ev_blk_chg = set(range(ev_hlen)) if (ev_chg and p_cfg.ev_block_grid_charging) else set()
        hard_blk = peaks | ev_blk_chg | gap_indices
        if 0 not in hard_blk and not (ev_chg and p_cfg.ev_block_grid_charging):
            assert plan.slots[0].mode == BatteryMode.CHARGE, case_label
            assert plan.slots[0].target_soc_pct == pytest.approx(batt.max_soc_pct), case_label
        max_gain = eta_c_low * p_chg_low + eta_c_high * max(0.0, max_chg_kwh - p_chg_low)
        needed_ac = max(0.0, e_max - batt.soc_to_usable_kwh(cur_soc))
        min_req = 1 if needed_ac <= 0.01 else math.ceil((needed_ac + 1e-6) / max_gain)
        non_peak = [i for i in range(n) if i not in hard_blk]
        if len(non_peak) >= min_req:
            hb_end = non_peak[min_req - 1]
            for k in range(hb_end + 1):
                assert plan.slots[k].discharge_kwh == 0.0 and plan.slots[k].export_kwh == 0.0, case_label
            assert max(s.expected_soc_pct for s in plan.slots) >= batt.max_soc_pct - 0.8, case_label


def test_planner_randomized_physical_and_safety_invariants(caplog: pytest.LogCaptureFixture) -> None:
    """Fuzz `build_plan()` across 350 randomized multi-dimensional scenarios."""
    caplog.set_level(logging.ERROR)
    rng = random.Random(20271228)

    for case_idx in range(350):
        # Include exact spring (2027-03-28, 92q) & autumn (2027-10-31, 100q) DST transition days
        dst_roll = rng.random()
        if dst_roll < 0.05:
            base_dt = datetime(2027, 3, 27, 23, 0, tzinfo=timezone.utc)
        elif dst_roll < 0.10:
            base_dt = datetime(2027, 10, 30, 22, 0, tzinfo=timezone.utc)
        else:
            base_dt = datetime(
                2027,
                rng.choice([1, 3, 4, 6, 10, 12]),
                rng.randint(1, 28),
                rng.randint(0, 23),
                rng.choice([0, 15, 30, 45]),
                tzinfo=timezone.utc,
            )
        n_raw = rng.choice([1, 6, 24, 45, 96, 144])
        t_kind = rng.choice(["nl_dynamic_2027", "nl_dynamic_2027", "passthrough", "fixed"])
        if t_kind == "fixed":
            tariff = TariffConfig(type="fixed", fixed_buy_eur_kwh=0.28, fixed_sell_eur_kwh=0.07)
        elif t_kind == "passthrough":
            tariff = TariffConfig(type="passthrough")
        else:
            tariff = TariffConfig()

        profile = rng.choice(["normal_diurnal", "negative_midday", "flat", "spiky", "extreme_neg", "sawtooth"])
        gap_drop: set[int] = set()
        if rng.random() < 0.30 and n_raw >= 12:
            g_pos = rng.randint(1, min(10, n_raw - 3))
            gap_drop.add(g_pos)
            if rng.random() < 0.40 and g_pos + 1 < n_raw - 1:
                gap_drop.add(g_pos + 1)

        pv_scale = rng.choice([0.0, 400.0, 1200.0, 2800.0, 4500.0])
        raw_slots: list[PriceSlot] = []
        pv_fc: dict[datetime, PvForecastSlot] = {}
        for i in range(n_raw):
            if i in gap_drop:
                continue
            st = base_dt + timedelta(minutes=15 * i)
            loc_hr = st.astimezone(TZ_NL).hour
            if profile == "flat":
                spot = 0.10
            elif profile == "negative_midday":
                spot = (
                    rng.uniform(-0.25, -0.01)
                    if 11 <= loc_hr <= 15
                    else (rng.uniform(0.18, 0.35) if 17 <= loc_hr <= 21 else rng.uniform(0.05, 0.12))
                )
            elif profile == "extreme_neg":
                spot = rng.uniform(-0.80, -0.40) if 12 <= loc_hr <= 14 else rng.uniform(0.05, 0.30)
            elif profile == "sawtooth":
                spot = 0.01 if (i % 4 == 0 and loc_hr < 7) else (0.24 if 17 <= loc_hr <= 21 else 0.09)
            elif profile == "spiky":
                spot = rng.choice([0.01, 0.08, 0.09, 0.25, 0.60]) + rng.uniform(-0.01, 0.01)
            else:
                spot = (
                    0.22 + rng.uniform(-0.03, 0.08)
                    if 17 <= loc_hr <= 21
                    else (0.16 + rng.uniform(-0.02, 0.04) if 7 <= loc_hr <= 9 else rng.uniform(0.02, 0.11))
                )
            raw_slots.append(
                PriceSlot(
                    st,
                    st + timedelta(minutes=15),
                    spot,
                    tariff.buy_price(spot),
                    tariff.sell_price(spot, slot_start_utc=st),
                )
            )
            if pv_scale > 0.0 and 7 <= loc_hr <= 19:
                bell = math.sin(math.pi * (loc_hr - 6.5) / 13.5)
                cloud = rng.choice([1.0, 1.0, 0.35, 0.15])
                pv_fc[st] = PvForecastSlot(start_utc=st, raw_w=max(0.0, pv_scale * bell * cloud))

        min_soc = rng.choice([10.0, 12.0, 15.0])
        max_soc = rng.choice([90.0, 100.0])
        usable_kwh = rng.choice([2.5, 4.70, 9.40])
        batt = BatteryConfig(
            nominal_capacity_kwh=max(5.12, usable_kwh * 1.1),
            usable_capacity_kwh=usable_kwh,
            min_soc_pct=min_soc,
            max_soc_pct=max_soc,
            max_charge_w=rng.choice([800, 825, 1200, 2500]) if rng.random() < 0.93 else 0,
            max_discharge_w=rng.choice([800, 1200, 1225, 2500]) if rng.random() < 0.96 else 0,
            charge_low_tier_w=rng.choice([800, 1500, 2500]),
            charge_high_tier_rte_penalty=rng.choice([0.0, 0.03, 0.09]),
            discharge_low_tier_w=rng.choice([800, 1500, 2500]),
            discharge_high_tier_rte_penalty=rng.choice([0.0, 0.03, 0.09]),
            degradation_eur_per_kwh=rng.choice([0.0, 0.02, 0.04]),
            power_step_w=50,
        )
        use_quantiles = rng.random() < 0.50
        cal = CalibrationSnapshot(
            base_load_w=rng.uniform(250.0, 700.0),
            pv_factor=rng.uniform(0.70, 1.15),
            measured_rte=rng.uniform(0.74, 0.92),
            load_profile_w=(
                {"night": 350.0, "morning": 450.0, "afternoon": 450.0, "evening_peak": 650.0, "late_evening": 450.0}
                if use_quantiles
                else {}
            ),
            load_profile_quantiles=(
                {
                    "afternoon": {"p25": 280.0, "p50": 400.0, "p75": 850.0},
                    "evening_peak": {"p25": 400.0, "p50": 600.0, "p75": 1100.0},
                }
                if use_quantiles
                else None
            ),
        )
        p_cfg = PlannerConfig(
            min_charge_block_quarters=rng.choice([1, 2, 3]),
            mode_hysteresis_eur=rng.choice([0.0, 0.010, 0.020]),
            allow_pv_passthrough_hold=rng.choice([True, False]),
            ev_lookahead_quarters=rng.choice([0, 4, 8]),
            ev_block_grid_charging=rng.choice([True, False]),
            ev_allow_peak_discharge=rng.choice([True, False]),
            allow_grid_export_arbitrage=rng.choice([True, False]),
        )
        cur_soc = (
            rng.choice([5.0, min_soc, min_soc + 0.15, min_soc + 1.2, 50.0, 95.5, max_soc - 0.4, max_soc])
            if rng.random() < 0.50
            else rng.uniform(min_soc, max_soc)
        )
        prev_mode = rng.choice(
            [None, BatteryMode.HOLD, BatteryMode.DISCHARGE, BatteryMode.CHARGE, BatteryMode.EXPORT, BatteryMode.EV_PAUSE]
        )
        ev_chg = rng.random() < 0.30
        bal_choice = rng.choice(["none", "none", "soft", "hard_only", "hard_and_soft"])
        bal_soft = bal_choice in ("soft", "hard_and_soft")
        bal_hard = bal_choice in ("hard_only", "hard_and_soft")
        tomorrow_avail = rng.choice([True, False])
        day_ref = raw_slots if rng.random() < 0.50 else None
        cached_prices = [s.buy_eur_kwh for s in raw_slots[:96]] if (rng.random() < 0.30 and len(raw_slots) >= 4) else None
        home_state = rng.choice(["home", "away"])
        absorbs_pv = rng.choice([True, True, False])
        supports_pv_blk = rng.choice([True, False]) if absorbs_pv else False

        plan = build_plan(
            price_slots=raw_slots,
            pv_forecast=pv_fc,
            current_soc_pct=cur_soc,
            calibration=cal,
            battery_cfg=batt,
            planner_cfg=p_cfg,
            tariff_cfg=tariff,
            day_reference_slots=day_ref,
            cached_full_day_prices=cached_prices,
            prev_mode=prev_mode,
            ev_charging=ev_chg,
            home_state=home_state,
            balancing_soft=bal_soft,
            balancing_hard=bal_hard,
            tomorrow_available=tomorrow_avail,
            absorbs_pv_in_hold=absorbs_pv,
            supports_pv_block_in_hold=supports_pv_blk,
            now_utc=base_dt,
        )
        label = (
            f"case={case_idx} profile={profile} tariff={t_kind} soc={cur_soc:.1f} "
            f"ev={ev_chg} bal={bal_choice} chg_w={batt.max_charge_w} dis_w={batt.max_discharge_w}"
        )
        _assert_plan_invariants(
            case_label=label,
            raw_slots=raw_slots,
            cur_soc=cur_soc,
            cal=cal,
            batt=batt,
            p_cfg=p_cfg,
            ev_chg=ev_chg,
            bal_soft=bal_soft,
            bal_hard=bal_hard,
            home_state=home_state,
            absorbs_pv=absorbs_pv,
            supports_pv_blk=supports_pv_blk,
            day_reference_slots=day_ref,
            plan=plan,
        )
    assert not caplog.records, f"Unexpected ERROR logs during fuzzing: {[r.message for r in caplog.records]}"


def test_planner_soft_balance_1305_horizon_jump_stability(caplog: pytest.LogCaptureFixture) -> None:
    """D2: Arrival of sunny tomorrow prices/PV at 13:05 CET must not abort feasible today soft-balancing."""
    caplog.set_level(logging.ERROR)
    rng = random.Random(20271305)
    tariff = TariffConfig()
    batt = BatteryConfig()

    triggered = 0
    for trial in range(50):
        t_1245 = datetime(
            2027, rng.choice([3, 4, 5, 9, 10]), rng.randint(1, 25), 12, 45, tzinfo=TZ_NL
        ).astimezone(timezone.utc)
        cal = CalibrationSnapshot(base_load_w=rng.uniform(350.0, 520.0), pv_factor=1.0, measured_rte=0.80)
        today_pv_w = rng.uniform(750.0, 1400.0)
        tmrw_pv_w = rng.uniform(1600.0, 3200.0)
        slots_36h: list[PriceSlot] = []
        pv_36h: dict[datetime, PvForecastSlot] = {}

        for i in range(140):
            st = t_1245 + timedelta(minutes=15 * i)
            loc_hr = st.astimezone(TZ_NL).hour
            spot = rng.uniform(0.18, 0.28) if 17 <= loc_hr <= 21 else rng.uniform(0.04, 0.10)
            slots_36h.append(
                PriceSlot(
                    st,
                    st + timedelta(minutes=15),
                    spot,
                    tariff.buy_price(spot),
                    tariff.sell_price(spot, slot_start_utc=st),
                )
            )
            if 8 <= loc_hr <= 16:
                is_today = st.astimezone(TZ_NL).date() == slots_36h[0].start_utc.astimezone(TZ_NL).date()
                pv_36h[st] = PvForecastSlot(start_utc=st, raw_w=today_pv_w if is_today else tmrw_pv_w)

        today_len = sum(
            1
            for s in slots_36h
            if s.start_utc.astimezone(TZ_NL).date() == slots_36h[0].start_utc.astimezone(TZ_NL).date()
        )
        cur_soc = rng.uniform(58.0, 88.0)

        p_before = build_plan(
            price_slots=slots_36h[:today_len],
            pv_forecast=pv_36h,
            current_soc_pct=cur_soc,
            calibration=cal,
            battery_cfg=batt,
            planner_cfg=PlannerConfig(),
            tariff_cfg=tariff,
            balancing_soft=True,
            tomorrow_available=False,
            now_utc=t_1245,
        )
        p_after = build_plan(
            price_slots=slots_36h,
            pv_forecast=pv_36h,
            current_soc_pct=cur_soc,
            calibration=cal,
            battery_cfg=batt,
            planner_cfg=PlannerConfig(),
            tariff_cfg=tariff,
            balancing_soft=True,
            tomorrow_available=True,
            now_utc=t_1245,
        )

        max_today_before = max(s.expected_soc_pct for s in p_before.slots)
        max_today_after = max(s.expected_soc_pct for s in p_after.slots[:today_len])
        if max_today_before >= 99.0:
            triggered += 1
            assert max_today_after >= 98.5, (
                f"trial={trial}: 13:05 horizon jump aborted today's soft balance "
                f"({max_today_before:.2f}% -> {max_today_after:.2f}%, cur_soc={cur_soc:.1f}%)"
            )
    assert triggered >= 20, f"Expected >=20 triggered 13:05 soft-balance trials, got {triggered}"
    assert not caplog.records, f"Unexpected ERROR logs: {[r.message for r in caplog.records]}"


def test_planner_malformed_inputs_and_large_gap_truncation(caplog: pytest.LogCaptureFixture) -> None:
    """C1, D3 & D4: NaN/skewed slots, >=60m gap truncation, away-mode monotonicity, and invalid param guards."""
    caplog.set_level(logging.ERROR)
    tariff = TariffConfig()
    batt = BatteryConfig()
    cal = CalibrationSnapshot(
        base_load_w=500.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={"night": 300.0, "morning": 500.0, "afternoon": 550.0, "evening_peak": 750.0, "late_evening": 450.0},
    )
    t0 = datetime(2027, 5, 10, 8, 0, tzinfo=timezone.utc)

    # Build dirty stream: valid 0..3, skewed +20s, NaN buy, 60-min gap at i=4..6 (jumps from i=3 to i=7)
    dirty_slots = [
        PriceSlot(t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * (i + 1)), 0.08, tariff.buy_price(0.08), 0.08)
        for i in (0, 1, 2, 3, 7, 8, 9)
    ]
    dirty_slots.append(PriceSlot(t0 + timedelta(seconds=25), t0 + timedelta(minutes=15, seconds=25), 0.05, 0.18, 0.05))
    dirty_slots.append(PriceSlot(t0 + timedelta(minutes=15), t0 + timedelta(minutes=30), float("nan"), float("nan"), 0.05))
    pv_dirty = {t0: PvForecastSlot(start_utc=t0, raw_w=float("nan"))}

    p_home = build_plan(
        price_slots=dirty_slots,
        pv_forecast=pv_dirty,
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
        home_state="home",
        now_utc=t0,
    )
    p_away = build_plan(
        price_slots=dirty_slots,
        pv_forecast=pv_dirty,
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
        home_state="away",
        now_utc=t0,
    )
    # Truncated cleanly before the 60-min gap -> exactly 4 contiguous slots (0, 1, 2, 3)
    assert p_home.horizon_quarters == 4
    assert all(sa.base_load_w <= sh.base_load_w for sa, sh in zip(p_away.slots, p_home.slots, strict=True))

    # Empty after filtering non-finite slots -> graceful 0-slot PlanResult
    empty_res = build_plan(
        price_slots=[PriceSlot(t0, t0 + timedelta(minutes=15), float("inf"), float("inf"), 0.0)],
        pv_forecast={},
        current_soc_pct=50.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(),
        now_utc=t0,
    )
    assert empty_res.horizon_quarters == 0 and empty_res.slots == []

    # Invalid scalar inputs must raise ValueError deterministically
    with pytest.raises(ValueError):
        build_plan(
            price_slots=dirty_slots[:2],
            pv_forecast={},
            current_soc_pct=float("nan"),
            calibration=cal,
            battery_cfg=batt,
            planner_cfg=PlannerConfig(),
        )
    with pytest.raises(ValueError):
        build_plan(
            price_slots=dirty_slots[:2],
            pv_forecast={},
            current_soc_pct=50.0,
            calibration=CalibrationSnapshot(base_load_w=400.0, pv_factor=1.0, measured_rte=0.40),
            battery_cfg=batt,
            planner_cfg=PlannerConfig(),
        )
    assert not caplog.records, f"Unexpected ERROR logs: {[r.message for r in caplog.records]}"


def test_planner_dst_spring_92q_and_autumn_100q_transitions(caplog: pytest.LogCaptureFixture) -> None:
    """Explicit DST tests for 2027-03-28 (92 quarters) and 2027-10-31 (100 quarters):
    verifies UTC contiguity, >=92q terminal value anchor, and local-hour load_profile_blocks mapping.
    """
    caplog.set_level(logging.ERROR)
    tariff = TariffConfig()
    batt = BatteryConfig()
    cal = CalibrationSnapshot(
        base_load_w=350.0,
        pv_factor=1.0,
        measured_rte=0.80,
        load_profile_w={"night": 300.0, "morning": 450.0, "afternoon": 500.0, "evening_peak": 700.0, "late_evening": 400.0},
    )

    for start_utc, expected_q in (
        (datetime(2027, 3, 27, 23, 0, tzinfo=timezone.utc), 92),   # 2027-03-28 00:00 CET -> 23h day
        (datetime(2027, 10, 30, 22, 0, tzinfo=timezone.utc), 100),  # 2027-10-31 00:00 CEST -> 25h day
    ):
        slots = []
        for i in range(expected_q):
            st = start_utc + timedelta(minutes=15 * i)
            hr = st.astimezone(TZ_NL).hour
            spot = 0.25 if 17 <= hr <= 20 else 0.06
            slots.append(
                PriceSlot(st, st + timedelta(minutes=15), spot, tariff.buy_price(spot), tariff.sell_price(spot, slot_start_utc=st))
            )
        plan = build_plan(
            price_slots=slots,
            pv_forecast={},
            current_soc_pct=50.0,
            calibration=cal,
            battery_cfg=batt,
            planner_cfg=PlannerConfig(),
            tariff_cfg=tariff,
            day_reference_slots=slots,
            now_utc=start_utc,
        )
        assert plan.horizon_quarters == expected_q
        assert plan.terminal_value_eur_kwh > 0.0
        _assert_plan_invariants(
            case_label=f"DST-{expected_q}q",
            raw_slots=slots,
            cur_soc=50.0,
            cal=cal,
            batt=batt,
            p_cfg=PlannerConfig(),
            ev_chg=False,
            bal_soft=False,
            bal_hard=False,
            home_state="home",
            absorbs_pv=True,
            supports_pv_blk=True,
            day_reference_slots=slots,
            plan=plan,
        )
    assert not caplog.records, f"Unexpected ERROR logs: {[r.message for r in caplog.records]}"
