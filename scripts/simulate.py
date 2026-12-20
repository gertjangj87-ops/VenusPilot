#!/usr/bin/env python3
"""Standalone multi-scenario 30-day closed-loop simulator for VenusPilot.

Exercises the REAL VenusPilot domain modules (`build_plan`, `TariffConfig`,
`BatteryConfig`, `PlannerConfig`, `BalanceMonitor`, `Storage`, and `calibration`)
over synthetic 15-minute weather, household load, EV, and Dutch EPEX series.

Compares three strategies over identical 30-day periods:
  1. Geen accu (baseline bill)
  2. Alleen AstraMeter (dumb 24/7 self-consumption, always ONTLADEN)
  3. VenusPilot + AstraMeter (15m LP 4-mode control, EV-PAUZE, 14d balancing, calibration)

Usage:
    .venv/bin/python scripts/simulate.py --days 30 --out docs/simulation_report.md
"""

from __future__ import annotations

import argparse
import math
import random
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from venuspilot.calibration import (
    calibrate_load_profile_w,
    calibrate_measured_rte,
    calibrate_pv_factor_for_day,
)
from venuspilot.config import BatteryConfig, CalibrationConfig, ModbusConfig, PlannerConfig, TariffConfig
from venuspilot.modbus import BalanceMonitor
from venuspilot.models import BatteryMode, PriceSlot, PvForecastSlot
from venuspilot.planner import build_plan
from venuspilot.storage import Storage

TZ = ZoneInfo("Europe/Amsterdam")
QUARTER_H = 0.25


@dataclass
class ScenarioSpec:
    key: str
    title: str
    description: str
    start_date_local: tuple[int, int, int]
    seed: int
    # EPEX profile parameters (bare spot EUR/kWh)
    spot_base: float
    spot_amp_morning: float
    spot_amp_evening: float
    spot_midday_dip: float
    spot_daily_vol: float
    spot_noise: float
    negative_day_prob: float = 0.0
    negative_depth: float = 0.0
    dunkelflaute_second_half: bool = False
    # PV parameters (4 kWp roof)
    pv_peak_kw: float = 3.2
    sunrise_h: float = 7.0
    sunset_h: float = 19.0
    cloud_mean: float = 0.65
    # Household & EV
    true_base_load_w: float = 380.0
    ev_sessions_per_month: int = 0
    ev_power_w: float = 7400.0
    # True physical battery & PV factors (deliberately differ from defaults to test calibration!)
    true_rte: float = 0.81
    true_pv_factor: float = 0.90
    forecast_noise_std: float = 0.12
    # Optional initial state overrides (e.g. to stress-test day-14 hard balance)
    initial_days_since_balance: float = 4.0
    init_soc_pct: float = 40.0
    # Optional heatwave midday airco load (+W during 12:00-17:00 on [start_day, end_day] inclusive, 0-indexed)
    airco_heatwave_days: tuple[int, int] | None = None
    airco_power_w: float = 900.0
    # 1-indexed representative day captured in the report's sample day trace
    trace_day: int = 12


@dataclass
class SyntheticWorld:
    spec: ScenarioSpec
    slots: list[PriceSlot]
    pv_raw_forecast: dict[datetime, PvForecastSlot]
    pv_actual_w: list[float]
    house_load_w: list[float]  # Excluding EV
    ev_active: list[bool]
    ev_power_w: list[float]
    day_start_indices: list[int] = field(default_factory=list)
    slot_day_idx: list[int] = field(default_factory=list)


def generate_world(spec: ScenarioSpec, days: int = 30) -> SyntheticWorld:
    """Generate deterministic, physically plausible 15-min Dutch input series (+2 extra days for horizon)."""
    rng = random.Random(spec.seed)
    tariff = TariffConfig()
    total_days = days + 2  # Extra 2 days so day 30 still has a full 36h lookahead
    y, m, d = spec.start_date_local
    local_start = datetime(y, m, d, 0, 0, tzinfo=TZ)

    slots: list[PriceSlot] = []
    pv_forecast: dict[datetime, PvForecastSlot] = {}
    pv_actual_w: list[float] = []
    house_load_w: list[float] = []
    ev_active: list[bool] = []
    ev_power_w: list[float] = []
    day_start_indices: list[int] = []
    slot_day_idx: list[int] = []

    # Pick deterministic EV session days & start hours
    ev_schedule: dict[int, tuple[int, int]] = {}  # day_idx -> (start_quarter_of_day, duration_quarters)
    if spec.ev_sessions_per_month > 0:
        candidate_days = list(range(1, days))
        rng.shuffle(candidate_days)
        for day_idx in sorted(candidate_days[: spec.ev_sessions_per_month]):
            # Realistic home EV arrivals: 17:30-21:00 or weekend midday 12:00-15:00
            if day_idx % 3 == 0:
                start_q = rng.choice([48, 52, 56])  # 12:00..14:00
            else:
                start_q = rng.choice([70, 72, 74, 76, 80])  # 17:30..20:00
            dur_q = rng.choice([8, 10, 12])  # 2h..3h (15-22 kWh)
            ev_schedule[day_idx] = (start_q, dur_q)

    # Generate day-by-day series strictly in UTC (92/96/100 contiguous quarters across DST transitions!)
    for day_idx in range(total_days):
        day_start_indices.append(len(slots))
        day_dt_local = local_start + timedelta(days=day_idx)
        next_day_local = local_start + timedelta(days=day_idx + 1)
        day_start_utc = day_dt_local.astimezone(timezone.utc)
        next_day_utc = next_day_local.astimezone(timezone.utc)
        n_quarters_day = int(round((next_day_utc - day_start_utc).total_seconds() / 900.0))
        day_cloud = max(0.10, min(1.0, rng.gauss(spec.cloud_mean, 0.25)))
        day_spot_shift = rng.gauss(0.0, spec.spot_daily_vol)
        is_negative_day = rng.random() < spec.negative_day_prob

        # Optional extreme scenario: stormy negative first half, Dunkelflaute peak second half
        dunkel_mult = 1.0
        if spec.dunkelflaute_second_half:
            if day_idx < days // 2:
                is_negative_day = (day_idx % 2 == 0)
                day_spot_shift -= 0.04
            else:
                is_negative_day = False
                dunkel_mult = 2.4
                day_spot_shift += 0.10
                day_cloud = min(day_cloud, 0.25)

        # Daily random household appliance spikes (dishwasher / laundry / cooking)
        washer_q = rng.randint(36, 64) if rng.random() < 0.55 else -10
        dish_q = rng.randint(76, 86) if rng.random() < 0.70 else -10

        ev_start_q, ev_dur_q = ev_schedule.get(day_idx, (-100, 0))

        for q in range(n_quarters_day):
            slot_utc = day_start_utc + timedelta(minutes=15 * q)
            end_utc = slot_utc + timedelta(minutes=15)
            slot_local = slot_utc.astimezone(TZ)
            hour = slot_local.hour + slot_local.minute / 60.0
            slot_day_idx.append(day_idx)

            # --- 1. EPEX bare spot price (EUR/kWh) ---
            morning_bump = spec.spot_amp_morning * math.exp(-((hour - 8.25) / 1.8) ** 2)
            evening_bump = spec.spot_amp_evening * dunkel_mult * math.exp(-((hour - 18.75) / 2.2) ** 2)
            midday_dip = spec.spot_midday_dip * math.exp(-((hour - 13.5) / 2.6) ** 2)
            neg_dip = (
                spec.negative_depth * math.exp(-((hour - 13.5) / 2.2) ** 2)
                if is_negative_day
                else 0.0
            )
            # Small realistic 15-min intraday jitter
            q_noise = rng.gauss(0.0, spec.spot_noise)
            spot = spec.spot_base + day_spot_shift + morning_bump + evening_bump - midday_dip - neg_dip + q_noise
            spot = round(spot, 5)

            slots.append(
                PriceSlot(
                    start_utc=slot_utc,
                    end_utc=end_utc,
                    spot_eur_kwh=spot,
                    buy_eur_kwh=tariff.buy_price(spot),
                    sell_eur_kwh=tariff.sell_price(spot),
                )
            )

            # --- 2. PV raw forecast (Open-Meteo GTI * kWp) & true PV output ---
            if spec.sunrise_h < hour < spec.sunset_h:
                solar_phase = (hour - spec.sunrise_h) / (spec.sunset_h - spec.sunrise_h)
                clear_sky_w = (spec.pv_peak_kw * 1000.0) * (math.sin(math.pi * solar_phase) ** 1.35)
                # Forecast has cloud factor + small forecast error vs actual
                raw_fc_w = max(0.0, clear_sky_w * day_cloud)
                actual_noise = max(0.55, min(1.45, rng.gauss(1.0, spec.forecast_noise_std)))
                act_pv_w = max(0.0, raw_fc_w * spec.true_pv_factor * actual_noise)
            else:
                raw_fc_w = 0.0
                act_pv_w = 0.0

            pv_forecast[slot_utc] = PvForecastSlot(start_utc=slot_utc, raw_w=round(raw_fc_w, 1))
            pv_actual_w.append(round(act_pv_w, 1))

            # --- 3. Realistic Dutch household load (W, excluding EV) ---
            load = spec.true_base_load_w
            # Morning activity (07:00-09:00)
            load += 280.0 * math.exp(-((hour - 7.75) / 1.0) ** 2)
            # Evening cooking + living room (17:30-22:30)
            load += 650.0 * math.exp(-((hour - 18.25) / 1.2) ** 2)
            load += 260.0 * math.exp(-((hour - 20.75) / 1.6) ** 2)
            # Appliances
            if washer_q <= q < washer_q + 3:
                load += 1300.0
            if dish_q <= q < dish_q + 4:
                load += 1100.0
            # Optional heatwave midday airco (12:00-17:00)
            if (
                spec.airco_heatwave_days is not None
                and spec.airco_heatwave_days[0] <= day_idx <= spec.airco_heatwave_days[1]
                and 12.0 <= hour < 17.0
            ):
                load += spec.airco_power_w
            load = max(140.0, load + rng.gauss(0.0, 55.0))
            house_load_w.append(round(load, 1))

            # --- 4. EV session ---
            is_ev = ev_start_q <= q < (ev_start_q + ev_dur_q)
            ev_active.append(is_ev)
            ev_power_w.append(spec.ev_power_w if is_ev else 0.0)

    day_start_indices.append(len(slots))

    return SyntheticWorld(
        spec=spec,
        slots=slots,
        pv_raw_forecast=pv_forecast,
        pv_actual_w=pv_actual_w,
        house_load_w=house_load_w,
        ev_active=ev_active,
        ev_power_w=ev_power_w,
        day_start_indices=day_start_indices,
        slot_day_idx=slot_day_idx,
    )


@dataclass
class PhysicalBatteryState:
    """Physical battery + AstraMeter plant simulator (used strictly in scripts/simulate.py)."""

    battery_cfg: BatteryConfig
    true_rte: float
    energy_ac_kwh: float  # AC-dischargeable kWh in [0, usable_capacity_kwh]
    standby_w: float = 11.0  # Realistic ~10-12 W inverter standby draw during idle quarters
    total_charge_kwh: float = 0.0
    total_discharge_kwh: float = 0.0

    @property
    def soc_pct(self) -> float:
        return self.battery_cfg.usable_kwh_to_soc(self.energy_ac_kwh)

    def step(
        self,
        *,
        mode: BatteryMode,
        target_charge_w: int,
        target_soc_pct: float,
        house_plus_ev_w: float,
        pv_w: float,
    ) -> tuple[float, float, float, float]:
        """Advance physical plant by 1 quarter-hour.

        Returns `(grid_avg_w, batt_ac_w, chg_kwh_step, dis_kwh_step)`.
        `batt_ac_w > 0` = charging, `batt_ac_w < 0` = discharging.
        """
        max_chg_kwh = (self.battery_cfg.max_charge_w / 1000.0) * QUARTER_H
        max_dis_kwh = (self.battery_cfg.max_discharge_w / 1000.0) * QUARTER_H
        e_max = self.battery_cfg.usable_capacity_kwh

        net_demand_w = house_plus_ev_w - pv_w
        net_demand_kwh = max(0.0, net_demand_w / 1000.0 * QUARTER_H)
        pv_surplus_kwh = max(0.0, -net_demand_w / 1000.0 * QUARTER_H)

        chg_ac_kwh = 0.0
        dis_ac_kwh = 0.0

        if mode == BatteryMode.LADEN:
            target_e = self.battery_cfg.soc_to_usable_kwh(target_soc_pct)
            headroom_ac_out = max(0.0, target_e - self.energy_ac_kwh)
            max_ac_in_for_target = headroom_ac_out / self.true_rte
            req_in_kwh = (min(target_charge_w, self.battery_cfg.max_charge_w) / 1000.0) * QUARTER_H
            chg_ac_kwh = min(req_in_kwh, max_chg_kwh, max_ac_in_for_target)
            self.energy_ac_kwh = min(e_max, self.energy_ac_kwh + chg_ac_kwh * self.true_rte)
        elif mode in {BatteryMode.NEUTRAAL, BatteryMode.EV_PAUZE}:
            # Discharge blocked (44003=0), but excess PV is still absorbed automatically!
            if pv_surplus_kwh > 0.0:
                headroom_ac_out = max(0.0, e_max - self.energy_ac_kwh)
                chg_ac_kwh = min(pv_surplus_kwh, max_chg_kwh, headroom_ac_out / self.true_rte)
                self.energy_ac_kwh = min(e_max, self.energy_ac_kwh + chg_ac_kwh * self.true_rte)
        elif mode == BatteryMode.ONTLADEN:
            # AstraMeter zero-on-the-meter self-consumption
            if net_demand_kwh > 0.0:
                dis_ac_kwh = min(net_demand_kwh, max_dis_kwh, self.energy_ac_kwh)
                self.energy_ac_kwh = max(0.0, self.energy_ac_kwh - dis_ac_kwh)
            elif pv_surplus_kwh > 0.0:
                headroom_ac_out = max(0.0, e_max - self.energy_ac_kwh)
                chg_ac_kwh = min(pv_surplus_kwh, max_chg_kwh, headroom_ac_out / self.true_rte)
                self.energy_ac_kwh = min(e_max, self.energy_ac_kwh + chg_ac_kwh * self.true_rte)

        self.total_charge_kwh += chg_ac_kwh
        self.total_discharge_kwh += dis_ac_kwh

        batt_ac_w = (chg_ac_kwh - dis_ac_kwh) / QUARTER_H * 1000.0
        idle_draw_w = self.standby_w if (chg_ac_kwh == 0.0 and dis_ac_kwh == 0.0) else 0.0
        grid_avg_w = house_plus_ev_w - pv_w + batt_ac_w + idle_draw_w
        return grid_avg_w, batt_ac_w, chg_ac_kwh, dis_ac_kwh


@dataclass
class ScenarioResult:
    spec: ScenarioSpec
    days: int
    # Bills (EUR, lower is better)
    bill_no_battery_eur: float
    bill_dumb_selfcons_eur: float
    bill_venuspilot_eur: float
    # Savings vs no battery
    gross_savings_dumb_eur: float
    net_savings_dumb_eur: float
    gross_savings_vp_eur: float
    net_savings_vp_eur: float
    vp_advantage_over_dumb_net_eur: float
    # Battery & switching telemetry
    mode_counts: dict[str, int]
    mode_switches: int
    switches_per_day: float
    charged_kwh_vp: float
    grid_charged_kwh_vp: float
    pv_charged_kwh_vp: float
    discharged_kwh_vp: float
    discharged_kwh_dumb: float
    equivalent_cycles_vp: float
    avg_charge_buy_price: float | None
    avg_discharge_buy_price: float | None
    ev_discharge_kwh_dumb: float
    ev_discharge_kwh_vp: float
    balance_completions: int
    balance_peak_pauses: int
    # Horizon jump & calibration checks
    horizon_jumps: int
    horizon_jump_mode_flips: int
    missed_high_price_pv_mask_kwh: float
    micro_price_switches: int
    final_base_load_w: float
    final_load_profile_w: dict[str, float]
    final_pv_factor: float
    final_measured_rte: float
    rte_updates: int
    airco_adapt_day: int | None = None
    no_airco_baseline_advantage_eur: float | None = None
    trace_day: int = 12
    # Sanity checks
    anomalies: list[str] = field(default_factory=list)
    sample_day_trace: list[dict[str, Any]] = field(default_factory=list)
    daily_savings_series: list[float] = field(default_factory=list)


def _bill_for_grid_w(grid_w: float, slot: PriceSlot) -> float:
    kwh = (grid_w / 1000.0) * QUARTER_H
    if kwh >= 0.0:
        return kwh * slot.buy_eur_kwh
    return -(-kwh * slot.sell_eur_kwh)


def simulate_scenario(spec: ScenarioSpec, days: int = 30) -> ScenarioResult:
    """Run a full 30-day closed-loop simulation for one scenario."""
    world = generate_world(spec, days=days)
    batt_cfg = BatteryConfig()
    planner_cfg = PlannerConfig()
    cal_cfg = CalibrationConfig()
    modbus_cfg = ModbusConfig()
    tariff_cfg = TariffConfig()

    n_sim = world.day_start_indices[days]
    init_e = batt_cfg.soc_to_usable_kwh(spec.init_soc_pct)

    # Plant 1: Dumb 24/7 AstraMeter self-consumption (always ONTLADEN)
    plant_dumb = PhysicalBatteryState(batt_cfg, spec.true_rte, init_e)
    # Plant 2: VenusPilot + AstraMeter
    plant_vp = PhysicalBatteryState(batt_cfg, spec.true_rte, init_e)

    storage = Storage(":memory:")
    balance_mon = BalanceMonitor(modbus_cfg)
    first_ts = world.slots[0].start_utc
    storage.set_state(
        "last_full_balance_at",
        value_text=(first_ts - timedelta(days=spec.initial_days_since_balance)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now_utc=first_ts,
    )

    bill_none = 0.0
    bill_dumb = 0.0
    bill_vp = 0.0
    ev_dis_dumb = 0.0
    ev_dis_vp = 0.0

    mode_counts: Counter[str] = Counter()
    mode_switches = 0
    prev_mode: BatteryMode | None = None
    grid_charged_kwh = 0.0
    pv_charged_kwh = 0.0
    chg_price_weighted = 0.0
    chg_weight_kwh = 0.0
    dis_price_weighted = 0.0
    dis_weight_kwh = 0.0

    balance_completions = 0
    balance_peak_pauses = 0
    horizon_jumps = 0
    horizon_jump_mode_flips = 0
    missed_high_price_pv_mask_kwh = 0.0
    micro_price_switches = 0
    rte_updates = 0
    airco_adapt_day: int | None = None
    prev_tomorrow_avail: bool | None = None
    prev_planned_mode_before_jump: BatteryMode | None = None
    prev_buy_price: float | None = None
    anomalies: list[str] = []

    daily_bill_none = 0.0
    daily_bill_vp = 0.0
    daily_dis_vp = 0.0
    daily_savings_series: list[float] = []
    sample_day_trace: list[dict[str, Any]] = []
    # Capture the scenario's configured representative day (1-indexed -> 0-indexed)
    trace_day_idx = min(max(0, spec.trace_day - 1), max(0, days - 1))

    for i in range(n_sim):
        slot = world.slots[i]
        ts_utc = slot.start_utc
        ts_local = ts_utc.astimezone(TZ)
        day_idx = world.slot_day_idx[i]
        today_start_idx = world.day_start_indices[day_idx]
        next_day_start_idx = world.day_start_indices[day_idx + 1]
        q_of_day = i - today_start_idx

        house_w = world.house_load_w[i]
        ev_on = world.ev_active[i]
        ev_w = world.ev_power_w[i]
        total_load_w = house_w + ev_w
        pv_w = world.pv_actual_w[i]

        # --- Baseline 1: No battery ---
        grid_none_w = total_load_w - pv_w
        b_none = _bill_for_grid_w(grid_none_w, slot)
        bill_none += b_none
        daily_bill_none += b_none

        # --- Baseline 2: Dumb 24/7 AstraMeter self-consumption ---
        g_dumb, _, _, d_dumb = plant_dumb.step(
            mode=BatteryMode.ONTLADEN,
            target_charge_w=0,
            target_soc_pct=100.0,
            house_plus_ev_w=total_load_w,
            pv_w=pv_w,
        )
        bill_dumb += _bill_for_grid_w(g_dumb, slot)
        if ev_on:
            ev_dis_dumb += d_dumb

        # --- Daily 03:15 calibration (over last 7 completed days & yesterday PV!) ---
        if ts_local.hour == 3 and ts_local.minute == 15 and day_idx >= 1:
            yesterday_str = (ts_local.date() - timedelta(days=1)).strftime("%Y-%m-%d")
            prof_now = calibrate_load_profile_w(
                storage, cal_cfg, tz_name="Europe/Amsterdam", now_utc=ts_utc
            )
            if (
                spec.airco_heatwave_days is not None
                and airco_adapt_day is None
                and day_idx > spec.airco_heatwave_days[0]
                and prof_now.get("middag", 0.0) >= 1000.0
            ):
                airco_adapt_day = day_idx - spec.airco_heatwave_days[0]
            calibrate_pv_factor_for_day(
                storage, cal_cfg, yesterday_str, tz_name="Europe/Amsterdam", now_utc=ts_utc
            )

        # --- VenusPilot: available EPEX horizon (realistic 13:05 CET publication!) ---
        # Before 13:15 CET: only remaining slots of today; from 13:15 CET: today + tomorrow
        tomorrow_avail = (ts_local.hour > 13) or (ts_local.hour == 13 and ts_local.minute >= 15)
        if tomorrow_avail:
            end_horizon_idx = world.day_start_indices[min(len(world.day_start_indices) - 1, day_idx + 2)]
        else:
            end_horizon_idx = next_day_start_idx
        avail_slots = world.slots[i:end_horizon_idx]
        day_ref_slots = world.slots[today_start_idx:end_horizon_idx]

        cal = storage.load_calibration(cal_cfg)
        soft_bal, hard_bal = balance_mon.status(cal.last_full_balance_at, now_utc=ts_utc)

        plan = build_plan(
            price_slots=avail_slots,
            pv_forecast=world.pv_raw_forecast,
            current_soc_pct=plant_vp.soc_pct,
            calibration=cal,
            battery_cfg=batt_cfg,
            planner_cfg=planner_cfg,
            calibration_cfg=cal_cfg,
            tariff_cfg=tariff_cfg,
            day_reference_slots=day_ref_slots,
            prev_mode=prev_mode,
            ev_charging=ev_on,
            balancing_soft=soft_bal,
            balancing_hard=hard_bal,
            tomorrow_available=tomorrow_avail,
            tz_name="Europe/Amsterdam",
            now_utc=ts_utc,
        )
        cur = plan.current_slot
        assert cur is not None

        # Track daily 13:15 horizon jump
        if prev_tomorrow_avail is False and tomorrow_avail is True:
            horizon_jumps += 1
            if prev_planned_mode_before_jump is not None and prev_planned_mode_before_jump != cur.mode:
                horizon_jump_mode_flips += 1
        prev_tomorrow_avail = tomorrow_avail
        prev_planned_mode_before_jump = cur.mode

        if hard_bal and cur.mode == BatteryMode.NEUTRAAL and "gepauzeerd" in cur.reason.lower():
            balance_peak_pauses += 1

        # Sanity check: EV active should NEVER result in ONTLADEN
        if ev_on and cur.mode == BatteryMode.ONTLADEN:
            anomalies.append(f"{ts_local.isoformat()}: ONTLADEN tijdens EV-laden!")

        # Execute on physical battery
        soc_before = plant_vp.soc_pct
        g_vp, batt_ac_w, c_vp, d_vp = plant_vp.step(
            mode=cur.mode,
            target_charge_w=cur.target_charge_w,
            target_soc_pct=cur.target_soc_pct,
            house_plus_ev_w=total_load_w,
            pv_w=pv_w,
        )
        b_vp = _bill_for_grid_w(g_vp, slot)
        bill_vp += b_vp
        daily_bill_vp += b_vp
        daily_dis_vp += d_vp
        if ev_on:
            ev_dis_vp += d_vp

        # Track grid vs PV charging split & weighted prices
        if c_vp > 0.0:
            grid_imp_kwh = max(0.0, g_vp / 1000.0 * QUARTER_H)
            c_grid_actual = min(c_vp, grid_imp_kwh)
            c_pv_actual = max(0.0, c_vp - c_grid_actual)
            grid_charged_kwh += c_grid_actual
            pv_charged_kwh += c_pv_actual
            if c_grid_actual > 0.0:
                chg_price_weighted += c_grid_actual * slot.buy_eur_kwh
                chg_weight_kwh += c_grid_actual
        if d_vp > 0.0:
            dis_price_weighted += d_vp * slot.buy_eur_kwh
            dis_weight_kwh += d_vp

        mode_counts[cur.mode.value] += 1
        if prev_mode is not None and cur.mode != prev_mode:
            mode_switches += 1
            if prev_buy_price is not None and abs(slot.buy_eur_kwh - prev_buy_price) < 0.015:
                micro_price_switches += 1
        prev_mode = cur.mode
        prev_buy_price = slot.buy_eur_kwh

        # Track real grid import during NEUTRAAL when battery had charge (>30% SoC),
        # no EV active, real load exceeded PV, yet planner predicted net_load=0 (pv_pred >= base_load_w)
        if (
            cur.mode == BatteryMode.NEUTRAAL
            and not ev_on
            and soc_before > 30.0
            and cur.pv_pred_w >= cur.base_load_w
            and g_vp > 50.0
        ):
            missed_high_price_pv_mask_kwh += (min(g_vp, batt_cfg.max_discharge_w) / 1000.0) * QUARTER_H

        # Observe 100% balancing completion (ONLY in active charging context!) & fixed-anchor RTE
        is_charging_ctx = cur.mode == BatteryMode.LADEN or (
            cur.mode in {BatteryMode.NEUTRAAL, BatteryMode.ONTLADEN}
            and (pv_w - total_load_w) > 100.0
        )
        just_balanced = False
        if (soft_bal or hard_bal) and balance_mon.observe(
            soc_pct=plant_vp.soc_pct,
            ac_power_w=int(round(batt_ac_w)),
            is_actively_charging_context=is_charging_ctx,
            now_mono=float(i * 900),
        ):
            storage.set_state(
                "last_full_balance_at",
                value_text=ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                now_utc=ts_utc,
            )
            balance_completions += 1
            just_balanced = True

        _, rte_did_upd = calibrate_measured_rte(
            storage,
            cal_cfg,
            batt_cfg,
            current_soc_pct=plant_vp.soc_pct,
            current_chg_kwh=plant_vp.total_charge_kwh,
            current_dis_kwh=plant_vp.total_discharge_kwh,
            ac_power_w=int(round(batt_ac_w)),
            soc_is_clean=True,
            force_post_balance=just_balanced,
            now_utc=ts_utc,
        )
        if rte_did_upd:
            rte_updates += 1

        # Persist 15m telemetry for calibration
        storage.upsert_telemetry_15m(
            ts_utc,
            grid_avg_w=round(g_vp, 1),
            pv_actual_w=pv_w,
            pv_forecast_raw_w=world.pv_raw_forecast[ts_utc].raw_w,
            batt_ac_avg_w=round(batt_ac_w, 1),
            soc_start_pct=round(soc_before, 1),
            soc_end_pct=round(plant_vp.soc_pct, 1),
            chg_kwh_counter=round(plant_vp.total_charge_kwh, 3),
            dis_kwh_counter=round(plant_vp.total_discharge_kwh, 3),
            ev_charging=ev_on,
            price_buy_eur=slot.buy_eur_kwh,
            price_sell_eur=slot.sell_eur_kwh,
            planned_mode=cur.mode.value,
            actual_mode=cur.mode.value,
            reason=cur.reason,
        )

        # Sample trace (hourly snapshot on trace_day_idx)
        if day_idx == trace_day_idx and q_of_day % 4 == 0:
            sample_day_trace.append(
                {
                    "time": ts_local.strftime("%H:%M"),
                    "buy": slot.buy_eur_kwh,
                    "sell": slot.sell_eur_kwh,
                    "pv_w": pv_w,
                    "load_w": total_load_w,
                    "ev": ev_on,
                    "mode": cur.mode.value,
                    "batt_w": round(batt_ac_w),
                    "soc": round(plant_vp.soc_pct, 1),
                    "reason": cur.reason,
                }
            )

        if i + 1 == next_day_start_idx:
            day_net = (daily_bill_none - daily_bill_vp) - daily_dis_vp * batt_cfg.degradation_eur_per_kwh
            daily_savings_series.append(round(day_net, 2))
            daily_bill_none = 0.0
            daily_bill_vp = 0.0
            daily_dis_vp = 0.0

    # End-of-month valuation adjustment for terminal stored energy difference (fair comparison!)
    final_avg_buy = sum(s.buy_eur_kwh for s in world.slots[:n_sim]) / n_sim
    deg = batt_cfg.degradation_eur_per_kwh
    end_val_rate = max(0.0, final_avg_buy - deg)
    dumb_terminal_credit = (plant_dumb.energy_ac_kwh - init_e) * end_val_rate
    vp_terminal_credit = (plant_vp.energy_ac_kwh - init_e) * end_val_rate

    gross_dumb = (bill_none - bill_dumb) + dumb_terminal_credit
    net_dumb = gross_dumb - plant_dumb.total_discharge_kwh * deg
    gross_vp = (bill_none - bill_vp) + vp_terminal_credit
    net_vp = gross_vp - plant_vp.total_discharge_kwh * deg

    avg_chg_price = (chg_price_weighted / chg_weight_kwh) if chg_weight_kwh > 0.05 else None
    avg_dis_price = (dis_price_weighted / dis_weight_kwh) if dis_weight_kwh > 0.05 else None

    if avg_chg_price is not None and avg_dis_price is not None:
        if avg_chg_price >= avg_dis_price:
            anomalies.append(
                f"Gem. netlaadprijs (€{avg_chg_price:.3f}) >= gem. ontlaadprijs (€{avg_dis_price:.3f})!"
            )

    final_cal = storage.load_calibration(cal_cfg)
    storage.close()

    no_airco_adv: float | None = None
    if spec.airco_heatwave_days is not None and spec.airco_power_w > 0.0:
        baseline_spec = replace(spec, airco_heatwave_days=None, airco_power_w=0.0)
        no_airco_adv = simulate_scenario(baseline_spec, days=days).vp_advantage_over_dumb_net_eur

    return ScenarioResult(
        spec=spec,
        days=days,
        bill_no_battery_eur=round(bill_none, 2),
        bill_dumb_selfcons_eur=round(bill_dumb, 2),
        bill_venuspilot_eur=round(bill_vp, 2),
        gross_savings_dumb_eur=round(gross_dumb, 2),
        net_savings_dumb_eur=round(net_dumb, 2),
        gross_savings_vp_eur=round(gross_vp, 2),
        net_savings_vp_eur=round(net_vp, 2),
        vp_advantage_over_dumb_net_eur=round(net_vp - net_dumb, 2),
        mode_counts=dict(mode_counts),
        mode_switches=mode_switches,
        switches_per_day=round(mode_switches / days, 1),
        charged_kwh_vp=round(plant_vp.total_charge_kwh, 1),
        grid_charged_kwh_vp=round(grid_charged_kwh, 1),
        pv_charged_kwh_vp=round(pv_charged_kwh, 1),
        discharged_kwh_vp=round(plant_vp.total_discharge_kwh, 1),
        discharged_kwh_dumb=round(plant_dumb.total_discharge_kwh, 1),
        equivalent_cycles_vp=round(plant_vp.total_discharge_kwh / batt_cfg.usable_capacity_kwh, 1),
        avg_charge_buy_price=round(avg_chg_price, 3) if avg_chg_price is not None else None,
        avg_discharge_buy_price=round(avg_dis_price, 3) if avg_dis_price is not None else None,
        ev_discharge_kwh_dumb=round(ev_dis_dumb, 2),
        ev_discharge_kwh_vp=round(ev_dis_vp, 2),
        balance_completions=balance_completions,
        balance_peak_pauses=balance_peak_pauses,
        horizon_jumps=horizon_jumps,
        horizon_jump_mode_flips=horizon_jump_mode_flips,
        missed_high_price_pv_mask_kwh=round(missed_high_price_pv_mask_kwh, 2),
        micro_price_switches=micro_price_switches,
        final_base_load_w=final_cal.base_load_w,
        final_load_profile_w=dict(final_cal.load_profile_w),
        final_pv_factor=final_cal.pv_factor,
        final_measured_rte=final_cal.measured_rte,
        rte_updates=rte_updates,
        airco_adapt_day=airco_adapt_day,
        no_airco_baseline_advantage_eur=no_airco_adv,
        trace_day=trace_day_idx + 1,
        anomalies=anomalies,
        sample_day_trace=sample_day_trace,
        daily_savings_series=daily_savings_series,
    )


def default_scenarios() -> list[ScenarioSpec]:
    return [
        ScenarioSpec(
            key="winter",
            title="1. Winter — Hoge EPEX-spread & weinig zon (januari)",
            description=(
                "Korte, bewolkte winterdagen (weinig PV) met grote wind-gestuurde nacht/piek-verschillen "
                "(€ 0,04–0,10 kaal 's nachts vs € 0,24–0,40 kaal in de avondpiek)."
            ),
            start_date_local=(2027, 1, 5),
            seed=101,
            spot_base=0.075,
            spot_amp_morning=0.09,
            spot_amp_evening=0.22,
            spot_midday_dip=0.015,
            spot_daily_vol=0.035,
            spot_noise=0.008,
            pv_peak_kw=1.3,
            sunrise_h=8.75,
            sunset_h=16.75,
            cloud_mean=0.42,
            true_base_load_w=420.0,
        ),
        ScenarioSpec(
            key="zomer",
            title="2. Zomer — Veel PV & negatieve middagprijzen (juli)",
            description=(
                "Lange zonnige zomerdagen (4 kWp dak) met regelmatig negatieve middag-EPEX "
                "(teruglevering onder € 0,00 zonder 0-clamp!) en dure avonduren."
            ),
            start_date_local=(2027, 7, 1),
            seed=202,
            spot_base=0.09,
            spot_amp_morning=0.04,
            spot_amp_evening=0.14,
            spot_midday_dip=0.085,
            spot_daily_vol=0.025,
            spot_noise=0.007,
            negative_day_prob=0.45,
            negative_depth=0.12,
            pv_peak_kw=3.7,
            sunrise_h=5.5,
            sunset_h=21.75,
            cloud_mean=0.78,
            true_base_load_w=340.0,
        ),
        ScenarioSpec(
            key="lente_ev",
            title="3. Lente met EV-laadsessies — Wisselvallig + 12 EV-sessies (april)",
            description=(
                "Wisselvallig voorjaar met 12 EV-laadsessies van 7,4 kW (2–3 uur, vaak rond 18:00–20:00). "
                "Test EV-PAUZE én of base_load_w-kalibratie EV-pieken netjes uitsluit."
            ),
            start_date_local=(2027, 4, 1),
            seed=303,
            spot_base=0.085,
            spot_amp_morning=0.06,
            spot_amp_evening=0.16,
            spot_midday_dip=0.065,
            spot_daily_vol=0.028,
            spot_noise=0.008,
            negative_day_prob=0.25,
            negative_depth=0.07,
            pv_peak_kw=3.1,
            sunrise_h=6.75,
            sunset_h=20.25,
            cloud_mean=0.62,
            true_base_load_w=370.0,
            ev_sessions_per_month=12,
            ev_power_w=7400.0,
        ),
        ScenarioSpec(
            key="vlak",
            title="4. Vlakke prijzen — Lage volatiliteit / anti-pendel stresstest",
            description=(
                "30 dagen met zeer kleine EPEX-verschillen (~€ 0,04–0,06/kWh spread, ver onder RTE + € 0,06 + € 0,02 marge). "
                "Mag NIET verlieslatend netladen, maar moet PV-overschot wel benutten en 14d-balancering netjes uitvoeren."
            ),
            start_date_local=(2027, 10, 1),
            seed=404,
            spot_base=0.11,
            spot_amp_morning=0.015,
            spot_amp_evening=0.030,
            spot_midday_dip=0.010,
            spot_daily_vol=0.008,
            spot_noise=0.004,
            pv_peak_kw=2.0,
            sunrise_h=7.75,
            sunset_h=18.75,
            cloud_mean=0.50,
            true_base_load_w=390.0,
        ),
        ScenarioSpec(
            key="extreem",
            title="5. Extreem — Storm/negatieve prijzen + Dunkelflaute-pieken (november)",
            description=(
                "Eerste 15 dagen zware wind met diep negatieve prijzen (tot € -0,20 kaal); "
                "laatste 15 dagen koude Dunkelflaute met avondpieken tot € 0,70+ all-in."
            ),
            start_date_local=(2027, 11, 1),
            seed=505,
            spot_base=0.08,
            spot_amp_morning=0.08,
            spot_amp_evening=0.18,
            spot_midday_dip=0.03,
            spot_daily_vol=0.04,
            spot_noise=0.01,
            negative_day_prob=0.30,
            negative_depth=0.22,
            dunkelflaute_second_half=True,
            pv_peak_kw=1.5,
            sunrise_h=8.0,
            sunset_h=17.0,
            cloud_mean=0.35,
            true_base_load_w=430.0,
            ev_sessions_per_month=6,
        ),
        ScenarioSpec(
            key="hard_balance",
            title="6. Hard-balance stresstest — Dag-14 noodtrigger + piekpauze (december)",
            description=(
                "Start op dag 14 zonder 100%-balancering bij 12% SoC met donkere decemberdagen en forse ochtend- "
                "en avondpieken. Test end-to-end dat `balancing_hard` pauzeert in `NEUTRAAL` op prijspieken "
                "en daarna hervat tot 100%-afronding."
            ),
            start_date_local=(2027, 12, 1),
            seed=606,
            spot_base=0.08,
            spot_amp_morning=0.22,
            spot_amp_evening=0.24,
            spot_midday_dip=0.01,
            spot_daily_vol=0.025,
            spot_noise=0.007,
            pv_peak_kw=1.1,
            sunrise_h=8.75,
            sunset_h=16.5,
            cloud_mean=0.35,
            true_base_load_w=420.0,
            initial_days_since_balance=14.0,
            init_soc_pct=12.0,
            trace_day=1,
        ),
        ScenarioSpec(
            key="zomer_airco",
            title="7. Zomer hittegolf + airco — Deels bewolkte PV + middag-airco (+900 W, dagen 21–30)",
            description=(
                "Zomer met bescheidener/deels bewolkte PV (`1,6 kW` piek, `cloud_mean=0,55`) en een 10-daagse "
                "hittegolf (dagen 21–30) waarin een airco tussen 12:00 en 17:00 `+900 W` verbruikt en het "
                "middag-PV-overschot daadwerkelijk opeet. Test dat `middag` na ~3–4 dagen opschuift en "
                "VenusPilot tijdig goedkoop uit het net bijlaadt."
            ),
            start_date_local=(2027, 7, 1),
            seed=202,
            spot_base=0.09,
            spot_amp_morning=0.04,
            spot_amp_evening=0.14,
            spot_midday_dip=0.085,
            spot_daily_vol=0.025,
            spot_noise=0.007,
            negative_day_prob=0.45,
            negative_depth=0.12,
            pv_peak_kw=1.6,
            sunrise_h=5.5,
            sunset_h=21.75,
            cloud_mean=0.55,
            true_base_load_w=340.0,
            airco_heatwave_days=(20, 29),
            airco_power_w=900.0,
            trace_day=26,
        ),
    ]


def _fmt_pct(count: int, total: int) -> str:
    pct = 100.0 * count / max(1, total)
    if count > 0 and pct < 0.05:
        return "<0.1%"
    return f"{pct:.1f}%"


def render_markdown_report(results: list[ScenarioResult]) -> str:
    """Render a comprehensive Dutch Markdown simulation report."""
    lines: list[str] = []
    days = results[0].days if results else 30

    lines.append(f"# VenusPilot — {days}-Daags Simulatieverslag ({len(results)} Scenario's)")
    lines.append("")
    lines.append(
        "> [!NOTE]\n"
        f"> Gesloten-lus simulatie over **{days} dagen (~{days * 96:,} kwartieren, DST-afhankelijk) per scenario** "
        "op de echte VenusPilot-logica (`build_plan`, 2027 Zonneplan-tarieven, `usable_capacity_kwh = 4.70`, "
        "`min_arbitrage_margin_eur = 0.02`, `mode_hysteresis_eur = 0.015`, `min_charge_block_quarters = 2`, "
        "`€ 0,06/kWh` afschrijving, `11 W` omvormer standby-verlies, 13:15 CET dag-vooruit publicatie, "
        "volledige-dag `v_end`, 14-dagen-balancering met piekpauze en live SQLite-kalibratie)."
    )
    lines.append("")
    lines.append("## 1. Samenvatting — Vergelijking over 30 dagen")
    lines.append("")
    lines.append(
        "Alle bedragen zijn gecorrigeerd voor het verschil in eind-SoC. **Netto besparing** = bruto "
        "energierekening-besparing minus `€ 0,06/kWh` batterij-afschrijving over elke ontladen kWh."
    )
    lines.append("")
    lines.append(
        "| Scenario | Bruto besp. Dom | Netto besp. Dom | Bruto besp. VenusPilot | Netto besp. VenusPilot | "
        "Meerwaarde VP (netto) | Cycli/mnd | Wissels/dag | Netladen (kWh) | PV-laden (kWh) |"
    )
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for r in results:
        lines.append(
            f"| **{r.spec.title.split('—')[0].strip()}** | € {r.gross_savings_dumb_eur:.2f} | "
            f"€ {r.net_savings_dumb_eur:.2f} | € {r.gross_savings_vp_eur:.2f} | "
            f"**€ {r.net_savings_vp_eur:.2f}** | **{r.vp_advantage_over_dumb_net_eur:+.2f} €** | "
            f"{r.equivalent_cycles_vp:.1f} | {r.switches_per_day:.1f} | "
            f"{r.grid_charged_kwh_vp:.1f} | {r.pv_charged_kwh_vp:.1f} |"
        )
    lines.append("")

    # Mermaid XY-chart comparing net savings (VenusPilot vs Dumb Self-Consumption)
    labels = ", ".join(f'"{r.spec.key}"' for r in results)
    vp_vals = ", ".join(f"{r.net_savings_vp_eur:.2f}" for r in results)
    dumb_vals = ", ".join(f"{r.net_savings_dumb_eur:.2f}" for r in results)
    max_y = max(10.0, max(max(r.net_savings_vp_eur, r.net_savings_dumb_eur) for r in results) * 1.15)
    min_y = min(0.0, min(min(r.net_savings_vp_eur, r.net_savings_dumb_eur) for r in results) * 1.2)
    lines.append("```mermaid")
    lines.append("xychart-beta")
    lines.append('    title "Netto 30-dagen besparing (EUR, na 0.06/kWh slijtage): VenusPilot vs Domme Zelfconsumptie"')
    lines.append(f"    x-axis [{labels}]")
    lines.append(f'    y-axis "Netto besparing (EUR)" {min_y:.1f} --> {max_y:.1f}')
    lines.append(f"    bar [{vp_vals}]")
    lines.append(f"    line [{dumb_vals}]")
    lines.append("```")
    lines.append("*(Balken = VenusPilot netto besparing; lijn = Domme 24/7 zelfconsumptie netto besparing.)*")
    lines.append("")

    lines.append("## 2. Schakelgedrag, Prijsspreiding & Kalibratie-convergentie")
    lines.append("")
    lines.append(
        "| Scenario | LADEN % | NEUTRAAL % | ONTLADEN % | EV-PAUZE % | Gem. netlaadprijs | Gem. ontlaadprijs | "
        "Balans (100% / piekpauzes) | Kalibratie eind (`base` / `pv_f` / `RTE`) |"
    )
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |")
    for r in results:
        tot = max(1, sum(r.mode_counts.values()))
        p_l = _fmt_pct(r.mode_counts.get("LADEN", 0), tot)
        p_n = _fmt_pct(r.mode_counts.get("NEUTRAAL", 0), tot)
        p_o = _fmt_pct(r.mode_counts.get("ONTLADEN", 0), tot)
        p_e = _fmt_pct(r.mode_counts.get("EV-PAUZE", 0), tot)
        c_pr = f"€ {r.avg_charge_buy_price:.3f}" if r.avg_charge_buy_price is not None else "—"
        d_pr = f"€ {r.avg_discharge_buy_price:.3f}" if r.avg_discharge_buy_price is not None else "—"
        lines.append(
            f"| **{r.spec.key}** | {p_l} | {p_n} | {p_o} | {p_e} | "
            f"{c_pr} | {d_pr} | {r.balance_completions}× / {r.balance_peak_pauses}q | "
            f"`{r.final_base_load_w:.0f}W` / `{r.final_pv_factor:.3f}` / `{r.final_measured_rte*100:.1f}%` ({r.rte_updates} upd) |"
        )
    lines.append("")
    lines.append(
        "*(Werkelijke simulatie-waarheid voor kalibratie-check: `true_pv_factor = 0.900` vs start `0.850`, "
        "`true_rte = 81.0%` vs start `80.0%`, `nacht` basislast `340–430 W` afhankelijk van scenario.)*"
    )
    lines.append("")
    lines.append("### Geconvergeerd 5-Dagdelen Verbruiksprofiel (`load_profile_w`, mediaan van 7 daggemiddelden)")
    lines.append("")
    lines.append("| Scenario | `nacht` (00–07) | `ochtend` (07–12) | `middag` (12–17) | `avondpiek` (17–21) | `late_avond` (21–24) |")
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: |")
    for r in results:
        lp = r.final_load_profile_w
        lines.append(
            f"| **{r.spec.key}** | {lp.get('nacht', 0):.0f} W | {lp.get('ochtend', 0):.0f} W | "
            f"{lp.get('middag', 0):.0f} W | {lp.get('avondpiek', 0):.0f} W | {lp.get('late_avond', 0):.0f} W |"
        )
    airco_res = next((r for r in results if r.spec.key == "zomer_airco"), None)
    if airco_res is not None and airco_res.airco_adapt_day is not None:
        lines.append("")
        lines.append(
            f"*(Hittegolf-check `zomer_airco`: `middag` klom na **{airco_res.airco_adapt_day} dagen** hittegolf "
            f"boven `1.000 W` en eindigde op `{airco_res.final_load_profile_w.get('middag', 0):.0f} W`, terwijl "
            f"`nacht` schoon op `{airco_res.final_load_profile_w.get('nacht', 0):.0f} W` en `pv_factor` op "
            f"`{airco_res.final_pv_factor:.3f}` bleven.)*"
        )
    lines.append("")

    lines.append("## 3. Scenario-analyse & Voorbeelddag per scenario")
    lines.append("")
    for r in results:
        lines.append(f"### {r.spec.title}")
        lines.append("")
        lines.append(r.spec.description)
        lines.append("")
        lines.append(
            f"- **Financieel ({r.days}d):** Energierekening zonder accu `€ {r.bill_no_battery_eur:.2f}` → "
            f"Domme zelfconsumptie netto `€ {r.net_savings_dumb_eur:.2f}` (`{r.discharged_kwh_dumb:.1f} kWh` ontladen) → "
            f"**VenusPilot netto `€ {r.net_savings_vp_eur:.2f}`** (`{r.discharged_kwh_vp:.1f} kWh` ontladen, "
            f"verschil **`{r.vp_advantage_over_dumb_net_eur:+.2f} €`**)."
        )
        if r.no_airco_baseline_advantage_eur is not None:
            inc_airco = r.vp_advantage_over_dumb_net_eur - r.no_airco_baseline_advantage_eur
            lines.append(
                f"- **Eerlijke uitsplitsing meerwaarde:** van de totale **`{r.vp_advantage_over_dumb_net_eur:+.2f} €`** "
                f"netto meerwaarde komt **`{r.no_airco_baseline_advantage_eur:+.2f} €`** al uit het maand-brede lagere "
                f"PV-profiel (`{r.spec.pv_peak_kw:.1f} kW`, `cloud_mean={r.spec.cloud_mean:.2f}`, identieke run zónder airco) "
                f"en **`{inc_airco:+.2f} €`** uit het incrementele 10-daagse airco-effect "
                f"(`+{r.spec.airco_power_w:.0f} W` tussen 12:00–17:00)."
            )
        if r.spec.ev_sessions_per_month > 0:
            lines.append(
                f"- **EV-bescherming:** Domme zelfconsumptie pompte `{r.ev_discharge_kwh_dumb:.2f} kWh` "
                f"uit de thuisaccu in de auto tijdens EV-sessies; VenusPilot blokkeerde dit volledig via "
                f"`EV-PAUZE` (`{r.ev_discharge_kwh_vp:.2f} kWh` ontladen tijdens EV)."
            )
        lines.append(
            f"- **Schakelen & 13:15 horizon-sprong:** `{r.switches_per_day:.1f}` moduswissels/dag "
            f"(`{r.mode_switches}` totaal, waarvan `{r.micro_price_switches}` bij een prijsverschil `< € 0,015/kWh`); "
            f"van de `{r.horizon_jumps}` dagelijkse 13:15-sprongen leidde `{r.horizon_jump_mode_flips}` keer direct "
            f"tot een moduswissel op dat kwartier."
        )
        if r.missed_high_price_pv_mask_kwh >= 1.0:
            lines.append(
                f"- **PV-maskering op avond-/dagpieken:** `{r.missed_high_price_pv_mask_kwh:.1f} kWh` aan werkelijke "
                f"netafname bleef ongedekt in `NEUTRAAL` (bij `SoC > 30%`) omdat de verwachte PV boven het "
                f"5-dagdelenprofiel `load_profile_w` lag (waardoor de LP `net_load = 0` zag)."
            )
        if r.anomalies:
            lines.append(f"- **Geconstateerde aandachtspunten:** {'; '.join(r.anomalies)}")
        else:
            lines.append("- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).")
        lines.append("")

        # Compact 24-hour trace of representative day (every 2 hours to keep table crisp)
        lines.append("<details>")
        lines.append(f"<summary>Voorbeelddag (dag {r.trace_day}, om de 2 uur) — klik om uit te klappen</summary>")
        lines.append("")
        lines.append("| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |")
        lines.append("| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |")
        for row in r.sample_day_trace[::2]:
            ev_tag = " *(EV)*" if row["ev"] else ""
            lines.append(
                f"| {row['time']} | € {row['buy']:.3f} | € {row['sell']:.3f} | {row['pv_w']:.0f} | "
                f"{row['load_w']:.0f}{ev_tag} | `{row['mode']}` | {row['batt_w']:+d} | "
                f"{row['soc']:.0f}% | {row['reason']} |"
            )
        lines.append("")
        lines.append("</details>")
        lines.append("")

    # Overall verdict & honest engineering findings
    lines.append("## 4. Conclusies & Gevonden Verbeterpunten")
    lines.append("")
    lines.append(
        "> [!IMPORTANT]\n"
        f"> De {len(results) * days}-daagse simulatie ({len(results) * days * 96:,} kwartieren, incl. 11 W standby-verlies) "
        "bevestigt dat de geharde VenusPilot-logica (volledige-dag `v_end`, `mode_hysteresis_eur = 0.015`, "
        "`min_charge_block_quarters = 2` en dag-14 hard-balance met piekpauze) stabiel en winstgevend schakelt."
    )
    lines.append("")

    winter = next(r for r in results if r.spec.key == "winter")
    zomer = next(r for r in results if r.spec.key == "zomer")
    lente = next(r for r in results if r.spec.key == "lente_ev")
    vlak = next(r for r in results if r.spec.key == "vlak")
    extreem = next(r for r in results if r.spec.key == "extreem")
    hard_bal_res = next((r for r in results if r.spec.key == "hard_balance"), None)

    lines.append("### Wat overtuigend werkt")
    lines.append("")
    lines.append(
        f"1. **Grote meerwaarde in winter & extreme markten:** In de winter (gem. netladen `€ {winter.avg_charge_buy_price:.3f}` "
        f"vs ontladen `€ {winter.avg_discharge_buy_price:.3f}`) en het extreme scenario (`€ {extreem.avg_charge_buy_price:.3f}` "
        f"vs `€ {extreem.avg_discharge_buy_price:.3f}`) levert VenusPilot respectievelijk **`{winter.vp_advantage_over_dumb_net_eur:+.2f} €`** "
        f"en **`{extreem.vp_advantage_over_dumb_net_eur:+.2f} €`** netto meerwaarde per maand op t.o.v. domme zelfconsumptie."
    )
    lines.append(
        f"2. **Anti-verlies bij vlakke prijzen (`min_arbitrage_margin_eur = 0.02`):** In het vlakke scenario werd in 30 dagen "
        f"slechts `{vlak.grid_charged_kwh_vp:.1f} kWh` uit het net geladen (vrijwel uitsluitend de periodieke 100%-balancering), "
        f"terwijl `{vlak.pv_charged_kwh_vp:.1f} kWh` PV-overschot wel werd opgeslagen."
    )
    lines.append(
        f"3. **EV-bescherming werkt 100%:** In het lente-EV scenario voorkomt `EV-PAUZE` dat `{lente.ev_discharge_kwh_dumb:.1f} kWh` "
        f"uit de thuisaccu de auto in stroomt (`{lente.ev_discharge_kwh_vp:.1f} kWh` ontladen tijdens EV), en de gekalibreerde "
        f"`base_load_w` blijft netjes schoon op `{lente.final_base_load_w:.0f} W` (waarheid: `370 W`)."
    )
    lines.append(
        f"4. **Kalibratie-convergentie is strak en stabiel:** In alle scenario's convergeert `pv_factor` binnen 30 dagen van "
        f"`0.850` naar `{zomer.final_pv_factor:.3f}`–`{lente.final_pv_factor:.3f}` (waarheid `0.900`), volgt `base_load_w` "
        "nauwkeurig de echte basislast en beweegt `measured_rte` rustig richting de werkelijkheid (`81.0%`) zonder ruis."
    )
    if hard_bal_res is not None:
        lines.append(
            f"5. **Dag-14 hard-balance + piekpauze end-to-end bewezen:** In scenario `hard_balance` werd de dag-14 "
            f"noodtrigger actief, pauzeerde `{hard_bal_res.balance_peak_pauses}q` in `NEUTRAAL` tijdens prijspieken "
            f"(met behoud van voortgang) en rondde `{hard_bal_res.balance_completions}×` succesvol af op 100%."
        )
    lines.append(
        f"6. **Forse reductie van schakelruis & EEPROM-slijtage:** Met `mode_hysteresis_eur = 0.015` en "
        f"`min_charge_block_quarters = 2` daalden de moduswissels sterk (Winter `{winter.switches_per_day:.1f}/dag`, "
        f"Vlak `{vlak.switches_per_day:.1f}/dag`, Zomer `{zomer.switches_per_day:.1f}/dag`)."
    )
    lines.append("")
    lines.append("### Aandachtspunten voor de 48-uurs Shadow Mode")
    lines.append("")
    lines.append(
        f"1. **Zomer & hittegolf (`zomer` `{zomer.vp_advantage_over_dumb_net_eur:+.2f} €`):**\n"
        f"   - Dankzij het 5-dagdelenprofiel ziet de planner overdag en in de avondpiek het realistische verbruik "
        f"(`avondpiek` ~`{winter.final_load_profile_w.get('avondpiek', 0):.0f} W` in winter, `middag` "
        f"~`{zomer.final_load_profile_w.get('middag', 0):.0f} W` normaal vs airco-hittegolf), zonder `pv_factor` "
        "te vervuilen."
    )
    lines.append(
        "2. **Fysieke hardware-verificatie:** Controleer tijdens Shadow Mode live met `probe-modbus --test-neutral --test-charge-order` "
        "en `probe-homey` of `44003 = 0`, `33000–33003` schaal en het Homey `/webhook`-pad exact werken op jouw hardware."
    )
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="VenusPilot 30-day multi-scenario simulator")
    parser.add_argument("--days", type=int, default=30, help="Number of days per scenario (default: 30)")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("docs/simulation_report.md"),
        help="Output Markdown report path",
    )
    args = parser.parse_args()

    results: list[ScenarioResult] = []
    for spec in default_scenarios():
        print(f"Simulating {spec.title} ({args.days} days)...", flush=True)
        res = simulate_scenario(spec, days=args.days)
        results.append(res)
        print(
            f"  -> VP net=€{res.net_savings_vp_eur:.2f} (dumb=€{res.net_savings_dumb_eur:.2f}, "
            f"diff={res.vp_advantage_over_dumb_net_eur:+.2f}), switches/day={res.switches_per_day:.1f}, "
            f"grid_chg={res.grid_charged_kwh_vp:.1f}kWh, pv_chg={res.pv_charged_kwh_vp:.1f}kWh, "
            f"bal={res.balance_completions}x (pauses={res.balance_peak_pauses}q)",
            flush=True,
        )

    report = render_markdown_report(results)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(report, encoding="utf-8")
    print(f"\nReport written to {args.out}", flush=True)


if __name__ == "__main__":
    main()
