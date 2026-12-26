#!/usr/bin/env python3
"""Comprehensive multi-scenario closed-loop simulator for VenusPilot.

Exercises the REAL VenusPilot domain modules (`build_plan`, `TariffConfig`,
`BatteryConfig`, `PlannerConfig`, `BalanceMonitor`, `Storage`, and `calibration`)
over realistic 15-minute Dutch weather, household load, EV, heat-pump, and EPEX
spot series calibrated against official Dutch benchmarks:
  - Household electricity demand: Nibud / Milieu Centraal (2025–2026)
  - Monthly solar PV yield: PVGIS Netherlands (~950 kWh/kWp/yr, South 35°)
  - Wholesale electricity prices: EPEX SPOT NL (2024–2025, 15-min MTU)
  - Battery specifications & street pricing: Marstek Venus E 3.0 (2025–2026)
  - Retail dynamic tariff: Zonneplan 2027 (post-net-metering)

Runs three complementary suites in parallel across CPU cores:
  - Suite A: Core Annualized Matrix — Households (1p, 2p, 4p) × Batteries
             (1×800W, 1×2.5kW, 2×800W, 2×5kW, 3×800W, 3×7.5kW) × PV (None vs 4 kWp)
  - Suite B: Parameter Sensitivity — Degradation, Arbitrage Margin, PV size & East-West,
             Smart/Evening EV, Heat Pump, Summer AC, Homelab, EPEX Volatility, Fixed 2027
             Contract, RTE (75%–85%), and Standby Draw (8 W vs 18 W)
  - Suite C: 30-Day Deep Stress Tests & Cold-Start Calibration Verification

Outputs:
  - `docs/simulation_report.md` (comprehensive report with parameter assumptions)
  - `docs/charts/01..06_*.svg` (6 pure-Python publication-grade vector charts)

Usage:
    PYTHONPATH=src .venv/bin/python scripts/simulate.py
    PYTHONPATH=src .venv/bin/python scripts/simulate.py --season-days 21 --stress-days 30
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import logging
import math
import os
from pathlib import Path
import random
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REPO_SRC = _REPO_ROOT / "src"
_SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(_REPO_SRC), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import sim_charts  # noqa: E402
from venuspilot.calibration import (  # noqa: E402
    calibrate_load_profile_w,
    calibrate_measured_rte,
    calibrate_pv_factor_for_day,
)
from venuspilot.config import (  # noqa: E402
    BatteryConfig,
    CalibrationConfig,
    LoadProfileBlockConfig,
    ModbusConfig,
    PlannerConfig,
    TariffConfig,
)
from venuspilot.modbus import BalanceMonitor  # noqa: E402
from venuspilot.models import BatteryMode, PriceSlot, PvForecastSlot  # noqa: E402
from venuspilot.planner import build_plan  # noqa: E402
from venuspilot.storage import Storage  # noqa: E402

TZ = ZoneInfo("Europe/Amsterdam")
QUARTER_H = 0.25


# ===========================================================================
# 1. Realistic Dutch Domain Profiles (Households, Batteries, PV, Seasons)
# ===========================================================================
@dataclass(frozen=True)
class HouseholdProfile:
    key: str
    label: str
    target_annual_kwh: int
    standby_w: float
    morning_w: float
    afternoon_w: float
    evening_cook_w: float
    late_evening_w: float
    washer_prob: float
    washer_w: float
    dryer_prob: float
    dryer_w: float
    dish_prob: float
    dish_w: float
    weekend_day_add_w: float
    min_load_w: float
    cal_min_w: float = 150.0
    cal_max_w: float = 1800.0


HOUSEHOLDS: dict[str, HouseholdProfile] = {
    "1p": HouseholdProfile(
        key="1p",
        label="1-Person (~1,750 kWh/yr)",
        target_annual_kwh=1750,
        standby_w=110.0,
        morning_w=140.0,
        afternoon_w=25.0,
        evening_cook_w=360.0,
        late_evening_w=120.0,
        washer_prob=0.28,
        washer_w=1200.0,
        dryer_prob=0.05,
        dryer_w=1400.0,
        dish_prob=0.40,
        dish_w=1000.0,
        weekend_day_add_w=55.0,
        min_load_w=65.0,
        cal_min_w=60.0,
        cal_max_w=1200.0,
    ),
    "2p": HouseholdProfile(
        key="2p",
        label="2-Person (~2,650 kWh/yr)",
        target_annual_kwh=2650,
        standby_w=168.0,
        morning_w=195.0,
        afternoon_w=40.0,
        evening_cook_w=500.0,
        late_evening_w=175.0,
        washer_prob=0.46,
        washer_w=1250.0,
        dryer_prob=0.14,
        dryer_w=1450.0,
        dish_prob=0.62,
        dish_w=1050.0,
        weekend_day_add_w=85.0,
        min_load_w=95.0,
        cal_min_w=100.0,
        cal_max_w=1600.0,
    ),
    "4p": HouseholdProfile(
        key="4p",
        label="4-Person Family (~3,900 kWh/yr)",
        target_annual_kwh=3900,
        standby_w=235.0,
        morning_w=305.0,
        afternoon_w=145.0,
        evening_cook_w=750.0,
        late_evening_w=255.0,
        washer_prob=0.70,
        washer_w=1350.0,
        dryer_prob=0.35,
        dryer_w=1500.0,
        dish_prob=0.85,
        dish_w=1100.0,
        weekend_day_add_w=130.0,
        min_load_w=140.0,
        cal_min_w=150.0,
        cal_max_w=2200.0,
    ),
}


@dataclass(frozen=True)
class BatterySetup:
    key: str
    label: str
    units: int
    unrestricted: bool
    nominal_kwh: float
    usable_kwh: float
    max_charge_w: int
    max_discharge_w: int
    true_rte: float
    standby_w: float
    capex_eur: float


BATTERY_SETUPS: dict[str, BatterySetup] = {
    "1x_800w": BatterySetup(
        key="1x_800w",
        label="1× Venus E (800 W plug-in)",
        units=1,
        unrestricted=False,
        nominal_kwh=5.12,
        usable_kwh=4.70,
        max_charge_w=800,
        max_discharge_w=800,
        true_rte=0.810,
        standby_w=8.0,
        capex_eur=1050.0,
    ),
    "1x_2500w": BatterySetup(
        key="1x_2500w",
        label="1× Venus E (2,500 W unrestricted)",
        units=1,
        unrestricted=True,
        nominal_kwh=5.12,
        usable_kwh=4.45,
        max_charge_w=2500,
        max_discharge_w=2500,
        true_rte=0.795,
        standby_w=8.0,
        capex_eur=1450.0,  # Unit (€1,050) + dedicated 16 A group/electrician (~€400)
    ),
    "2x_800w": BatterySetup(
        key="2x_800w",
        label="2× Venus E (1,600 W capped)",
        units=2,
        unrestricted=False,
        nominal_kwh=10.24,
        usable_kwh=9.40,
        max_charge_w=1600,
        max_discharge_w=1600,
        true_rte=0.810,
        standby_w=16.0,
        capex_eur=2100.0,
    ),
    "2x_2500w": BatterySetup(
        key="2x_2500w",
        label="2× Venus E (5,000 W unrestricted)",
        units=2,
        unrestricted=True,
        nominal_kwh=10.24,
        usable_kwh=8.90,
        max_charge_w=5000,
        max_discharge_w=5000,
        true_rte=0.795,
        standby_w=16.0,
        capex_eur=2700.0,  # 2× units (€2,100) + dedicated circuits (~€600)
    ),
    "3x_800w": BatterySetup(
        key="3x_800w",
        label="3× Venus E (2,400 W capped)",
        units=3,
        unrestricted=False,
        nominal_kwh=15.36,
        usable_kwh=14.10,
        max_charge_w=2400,
        max_discharge_w=2400,
        true_rte=0.810,
        standby_w=24.0,
        capex_eur=3150.0,
    ),
    "3x_2500w": BatterySetup(
        key="3x_2500w",
        label="3× Venus E (7,500 W unrestricted)",
        units=3,
        unrestricted=True,
        nominal_kwh=15.36,
        usable_kwh=13.35,
        max_charge_w=7500,
        max_discharge_w=7500,
        true_rte=0.795,
        standby_w=24.0,
        capex_eur=3900.0,  # 3× units (€3,150) + 3-phase circuits/SmartBox (~€750)
    ),
}


@dataclass(frozen=True)
class PvSetup:
    key: str
    label: str
    kwp: float
    orientation: str  # "none", "south", "ew"


PV_SETUPS: dict[str, PvSetup] = {
    "no_pv": PvSetup(key="no_pv", label="No Solar PV (0 kWp)", kwp=0.0, orientation="none"),
    "pv_4kwp_s": PvSetup(key="pv_4kwp_s", label="4 kWp South (35°)", kwp=4.0, orientation="south"),
    "pv_4kwp_ew": PvSetup(key="pv_4kwp_ew", label="4 kWp East-West (15°)", kwp=4.0, orientation="ew"),
    "pv_6kwp_s": PvSetup(key="pv_6kwp_s", label="6 kWp South (35°)", kwp=6.0, orientation="south"),
    "pv_8kwp_s": PvSetup(key="pv_8kwp_s", label="8 kWp South (35°)", kwp=8.0, orientation="south"),
}


@dataclass(frozen=True)
class SeasonClimate:
    key: str
    label: str
    start_date_local: tuple[int, int, int]
    seed: int
    # EPEX bare spot parameters calibrated to NL 2024–2025
    spot_base: float
    spot_amp_morning: float
    spot_amp_evening: float
    spot_midday_dip: float
    spot_daily_vol: float
    spot_noise: float
    neg_prob_weekday: float
    neg_prob_weekend: float
    neg_depth: float
    # PVGIS NL solar envelope (for 1 kWp South 35° clear-sky factor)
    pv_peak_ratio: float
    sunrise_h: float
    sunset_h: float
    cloud_mean: float
    # Seasonal household & heat-pump demand factors
    load_seasonal_mult: float
    hp_avg_w: float
    ac_hot_prob: float
    # Special stress flags
    dunkelflaute_second_half: bool = False
    winter_day_mix: bool = False


SEASONS: dict[str, SeasonClimate] = {
    "winter": SeasonClimate(
        key="winter",
        label="Winter (Jan)",
        start_date_local=(2027, 1, 4),  # Starts Monday
        seed=1101,
        spot_base=0.088,
        spot_amp_morning=0.055,
        spot_amp_evening=0.095,
        spot_midday_dip=0.014,
        spot_daily_vol=0.026,
        spot_noise=0.006,
        neg_prob_weekday=0.06,
        neg_prob_weekend=0.14,
        neg_depth=0.045,
        pv_peak_ratio=0.50,
        sunrise_h=8.75,
        sunset_h=16.75,
        cloud_mean=0.45,
        load_seasonal_mult=1.12,
        hp_avg_w=720.0,
        ac_hot_prob=0.0,
        winter_day_mix=True,
    ),
    "spring": SeasonClimate(
        key="spring",
        label="Spring (Apr)",
        start_date_local=(2027, 4, 5),  # Starts Monday
        seed=1202,
        spot_base=0.068,
        spot_amp_morning=0.036,
        spot_amp_evening=0.084,
        spot_midday_dip=0.062,
        spot_daily_vol=0.022,
        spot_noise=0.005,
        neg_prob_weekday=0.44,
        neg_prob_weekend=0.78,
        neg_depth=0.078,
        pv_peak_ratio=0.73,
        sunrise_h=6.75,
        sunset_h=20.25,
        cloud_mean=0.62,
        load_seasonal_mult=0.98,
        hp_avg_w=240.0,
        ac_hot_prob=0.10,
    ),
    "summer": SeasonClimate(
        key="summer",
        label="Summer (Jul)",
        start_date_local=(2027, 7, 5),  # Starts Monday
        seed=1303,
        spot_base=0.066,
        spot_amp_morning=0.028,
        spot_amp_evening=0.082,
        spot_midday_dip=0.065,
        spot_daily_vol=0.020,
        spot_noise=0.005,
        neg_prob_weekday=0.48,
        neg_prob_weekend=0.82,
        neg_depth=0.080,
        pv_peak_ratio=0.85,
        sunrise_h=5.5,
        sunset_h=21.75,
        cloud_mean=0.59,
        load_seasonal_mult=0.88,
        hp_avg_w=45.0,
        ac_hot_prob=0.40,
    ),
    "autumn": SeasonClimate(
        key="autumn",
        label="Autumn (Oct)",
        start_date_local=(2027, 10, 11),  # Includes Oct 31 DST 25h transition when >=21d!
        seed=1404,
        spot_base=0.082,
        spot_amp_morning=0.048,
        spot_amp_evening=0.105,
        spot_midday_dip=0.032,
        spot_daily_vol=0.026,
        spot_noise=0.006,
        neg_prob_weekday=0.10,
        neg_prob_weekend=0.24,
        neg_depth=0.060,
        pv_peak_ratio=0.68,
        sunrise_h=7.75,
        sunset_h=18.50,
        cloud_mean=0.54,
        load_seasonal_mult=1.02,
        hp_avg_w=300.0,
        ac_hot_prob=0.0,
    ),
}

FOUR_SEASONS = ("winter", "spring", "summer", "autumn")


# ===========================================================================
# 2. Scenario Specification & Synthetic World Generator
# ===========================================================================
@dataclass(frozen=True)
class RunConfig:
    """Complete parameter specification for either a single-period or 4-season annualized run."""

    key: str
    title: str
    description: str
    household_key: str = "2p"
    battery_key: str = "1x_800w"
    pv_key: str = "pv_4kwp_s"
    # Tariff & economic overrides
    degradation_eur_kwh: float = 0.02
    min_arbitrage_margin_eur: float = 0.01
    allow_grid_export_arbitrage: bool = True
    fixed_tariff_2027: bool = False  # True = €0.28 flat buy / €0.05 flat net export
    epex_vol_mult: float = 1.0
    # Electrification add-ons
    ev_mode: str = "none"  # "none", "smart", "evening"
    ev_sessions_per_30d: int = 10
    ev_power_w: float = 7400.0
    ev_block_grid_charging: bool = False
    heat_pump: bool = False
    summer_ac: bool = False
    ac_power_w: float = 850.0
    homelab_w: float = 0.0
    # Hardware physics overrides (None = use BatterySetup defaults)
    true_rte_override: float | None = None
    standby_w_override: float | None = None
    true_pv_factor: float = 0.90
    forecast_noise_std: float = 0.12
    # Warm-start vs cold-start calibration
    warm_start_calibration: bool = True
    # Single-period overrides (used for Suite C 30-day stress tests)
    climate_override: SeasonClimate | None = None
    initial_days_since_balance: float = 4.0
    init_soc_pct: float = 40.0
    forced_airco_days: tuple[int, int] | None = None  # 0-indexed inclusive day range
    trace_day: int = 12


@dataclass
class SyntheticWorld:
    climate: SeasonClimate
    cfg: RunConfig
    slots: list[PriceSlot]
    pv_raw_forecast: dict[datetime, PvForecastSlot]
    pv_actual_w: list[float]
    house_load_w: list[float]  # Excluding EV
    ev_active: list[bool]
    ev_power_w: list[float]
    day_start_indices: list[int]
    slot_day_idx: list[int]


def _make_tariff(cfg: RunConfig) -> TariffConfig:
    if cfg.fixed_tariff_2027:
        # Flat € 0.28 buy all-in, € 0.05 net export credit (typical post-saldering 2027 fixed contract)
        return TariffConfig(
            vat_rate=0.0,
            buy_markup_eur_kwh=0.28,
            energy_tax_eur_kwh=0.0,
            sell_bonus_eur_kwh=0.05,
        )
    return TariffConfig()


def generate_world(cfg: RunConfig, climate: SeasonClimate, days: int) -> SyntheticWorld:
    """Generate realistic, deterministic 15-min Dutch series (+2 extra days for 36h horizon)."""
    rng = random.Random(climate.seed)
    hh = HOUSEHOLDS[cfg.household_key]
    pv_setup = PV_SETUPS[cfg.pv_key]
    tariff = _make_tariff(cfg)

    total_days = days + 2
    y, m, d = climate.start_date_local
    local_start = datetime(y, m, d, 0, 0, tzinfo=TZ)

    slots: list[PriceSlot] = []
    pv_forecast: dict[datetime, PvForecastSlot] = {}
    pv_actual_w: list[float] = []
    house_load_w: list[float] = []
    ev_active: list[bool] = []
    ev_power_w: list[float] = []
    day_start_indices: list[int] = []
    slot_day_idx: list[int] = []

    # Deterministic EV session selection
    ev_days: set[int] = set()
    if cfg.ev_mode != "none" and cfg.ev_sessions_per_30d > 0:
        n_sessions = max(1, round(cfg.ev_sessions_per_30d * days / 30.0))
        candidates = list(range(1, days))
        rng.shuffle(candidates)
        ev_days = set(sorted(candidates[:n_sessions]))

    # Autocorrelated cloud & spot noise state
    cloud_ar = climate.cloud_mean
    spot_ar = 0.0

    for day_idx in range(total_days):
        day_start_indices.append(len(slots))
        day_dt_local = local_start + timedelta(days=day_idx)
        next_day_local = local_start + timedelta(days=day_idx + 1)
        day_start_utc = day_dt_local.astimezone(timezone.utc)
        next_day_utc = next_day_local.astimezone(timezone.utc)
        n_q = int(round((next_day_utc - day_start_utc).total_seconds() / 900.0))

        is_weekend = day_dt_local.weekday() >= 5
        day_cloud = max(0.12, min(0.98, rng.gauss(climate.cloud_mean, 0.22)))
        day_spot_shift = rng.gauss(0.0, climate.spot_daily_vol * cfg.epex_vol_mult)

        # Realistic winter day-type mix (windy calm vs normal vs cold peak)
        day_amp_mult = cfg.epex_vol_mult
        if climate.winter_day_mix:
            u = rng.random()
            if u < 0.35:
                day_amp_mult *= 0.55  # Windy low-spread day
                day_spot_shift -= 0.025
            elif u > 0.85:
                day_amp_mult *= 1.85  # Cold low-wind peak day
                day_spot_shift += 0.030

        neg_prob = climate.neg_prob_weekend if is_weekend else climate.neg_prob_weekday
        is_neg_day = rng.random() < neg_prob

        # Optional extreme stress test: stormy negative first half, Dunkelflaute second half
        dunkel_mult = 1.0
        if climate.dunkelflaute_second_half:
            if day_idx < days // 2:
                is_neg_day = (day_idx % 2 == 0)
                day_spot_shift -= 0.04
            else:
                is_neg_day = False
                dunkel_mult = 2.3
                day_spot_shift += 0.095
                day_cloud = min(day_cloud, 0.25)

        # Hot afternoon AC trigger (either explicit heatwave range or sunny summer probability)
        is_hot_ac_day = False
        if cfg.forced_airco_days is not None:
            is_hot_ac_day = cfg.forced_airco_days[0] <= day_idx <= cfg.forced_airco_days[1]
        elif cfg.summer_ac and climate.ac_hot_prob > 0.0:
            is_hot_ac_day = (day_cloud >= 0.58) and (rng.random() < climate.ac_hot_prob / 0.55)

        # Daily stochastic appliances
        washer_q = rng.randint(36, 62) if rng.random() < hh.washer_prob else -10
        dryer_q = (washer_q + 4) if (washer_q > 0 and rng.random() < hh.dryer_prob / max(hh.washer_prob, 0.01)) else -10
        dish_q = rng.randint(76, 86) if rng.random() < hh.dish_prob else -10

        # EV start & duration (2.0h..3.0h at 7.4 kW = 14.8..22.2 kWh)
        ev_start_q, ev_dur_q = -100, 0
        if day_idx in ev_days:
            ev_dur_q = rng.choice([8, 10, 12])
            if cfg.ev_mode == "smart":
                # Dynamic smart EV charging: sunny weekend/midday dip or cheap night hours
                if is_neg_day or (is_weekend and climate.key in {"spring", "summer"}):
                    ev_start_q = rng.choice([44, 46, 48, 50])  # 11:00..12:30
                else:
                    ev_start_q = rng.choice([2, 4, 6, 8])  # 00:30..02:00
            else:
                # Evening plug-in immediately upon arriving home
                ev_start_q = rng.choice([70, 72, 74, 76, 78])  # 17:30..19:30

        # Weekend shifts morning peak later & reduces morning EPEX demand
        epex_morning_mult = 0.55 if is_weekend else 1.0
        epex_midday_mult = 1.30 if is_weekend else 1.0
        hh_morning_center = 9.25 if is_weekend else 7.75

        for q in range(n_q):
            slot_utc = day_start_utc + timedelta(minutes=15 * q)
            end_utc = slot_utc + timedelta(minutes=15)
            slot_local = slot_utc.astimezone(TZ)
            hour = slot_local.hour + slot_local.minute / 60.0
            slot_day_idx.append(day_idx)

            # --- 1. EPEX 15-min bare spot price (EUR/kWh) ---
            morning_bump = (
                climate.spot_amp_morning
                * day_amp_mult
                * epex_morning_mult
                * math.exp(-((hour - 8.25) / 1.7) ** 2)
            )
            evening_bump = (
                climate.spot_amp_evening
                * day_amp_mult
                * dunkel_mult
                * math.exp(-((hour - 18.75) / 2.1) ** 2)
            )
            midday_dip = (
                climate.spot_midday_dip
                * day_amp_mult
                * epex_midday_mult
                * math.exp(-((hour - 13.5) / 2.5) ** 2)
            )
            neg_dip = (
                climate.neg_depth
                * cfg.epex_vol_mult
                * math.exp(-((hour - 13.5) / 2.2) ** 2)
                if is_neg_day
                else 0.0
            )
            spot_ar = 0.55 * spot_ar + rng.gauss(0.0, climate.spot_noise * cfg.epex_vol_mult)
            spot = round(
                climate.spot_base + day_spot_shift + morning_bump + evening_bump - midday_dip - neg_dip + spot_ar,
                5,
            )

            if cfg.fixed_tariff_2027:
                buy_eur = 0.280
                sell_eur = 0.050
            else:
                buy_eur = tariff.buy_price(spot)
                sell_eur = tariff.sell_price(spot)

            slots.append(
                PriceSlot(
                    start_utc=slot_utc,
                    end_utc=end_utc,
                    spot_eur_kwh=spot,
                    buy_eur_kwh=buy_eur,
                    sell_eur_kwh=sell_eur,
                )
            )

            # --- 2. PV raw forecast & actual PV with AR(1) passing clouds ---
            cloud_ar = max(0.08, min(1.05, 0.78 * cloud_ar + 0.22 * rng.gauss(day_cloud, 0.16)))
            if pv_setup.kwp > 0.0 and climate.sunrise_h < hour < climate.sunset_h:
                phase = (hour - climate.sunrise_h) / (climate.sunset_h - climate.sunrise_h)
                if pv_setup.orientation == "ew":
                    # Broader twin-shoulder East-West profile (~88% of South annual yield, lower noon spike)
                    shape = 0.72 * (math.sin(math.pi * phase) ** 0.70) * (
                        1.0 - 0.12 * math.exp(-((phase - 0.50) / 0.16) ** 2)
                    )
                else:
                    shape = math.sin(math.pi * phase) ** 1.35
                clear_sky_w = pv_setup.kwp * 1000.0 * climate.pv_peak_ratio * shape
                raw_fc_w = max(0.0, clear_sky_w * day_cloud)
                # Actual output follows passing clouds + small forecast error around true_pv_factor
                cloud_ratio = cloud_ar / max(day_cloud, 0.10)
                fc_err = max(0.70, min(1.30, rng.gauss(1.0, cfg.forecast_noise_std * 0.6)))
                act_pv_w = max(0.0, raw_fc_w * cfg.true_pv_factor * (0.55 + 0.45 * cloud_ratio) * fc_err)
            else:
                raw_fc_w = 0.0
                act_pv_w = 0.0

            pv_forecast[slot_utc] = PvForecastSlot(start_utc=slot_utc, raw_w=round(raw_fc_w, 1))
            pv_actual_w.append(round(act_pv_w, 1))

            # --- 3. Realistic Dutch household load (W, excluding EV) ---
            load = hh.standby_w
            load += hh.morning_w * math.exp(-((hour - hh_morning_center) / 0.95) ** 2)
            load += hh.afternoon_w * math.exp(-((hour - 15.5) / 1.4) ** 2)
            load += hh.evening_cook_w * math.exp(-((hour - 18.25) / 1.05) ** 2)
            load += hh.late_evening_w * math.exp(-((hour - 20.8) / 1.5) ** 2)
            if is_weekend and 10.0 <= hour < 17.5:
                load += hh.weekend_day_add_w
            load *= climate.load_seasonal_mult

            # Appliances (not scaled seasonally)
            if washer_q <= q < washer_q + 3:
                load += hh.washer_w
            if dryer_q <= q < dryer_q + 3:
                load += hh.dryer_w
            if dish_q <= q < dish_q + 4:
                load += hh.dish_w

            # Optional electrification add-ons
            if cfg.heat_pump and climate.hp_avg_w > 0.0:
                # Higher heating load during cold night/morning (00:00-09:00) & evening
                hp_diurnal = 1.25 if (hour < 9.0 or hour >= 18.0) else 0.72
                load += climate.hp_avg_w * hp_diurnal
            if is_hot_ac_day and 12.0 <= hour < 17.5:
                load += cfg.ac_power_w
            if cfg.homelab_w > 0.0:
                load += cfg.homelab_w

            noise_std = max(25.0, hh.standby_w * 0.22)
            load = max(hh.min_load_w + cfg.homelab_w, load + rng.gauss(0.0, noise_std))
            house_load_w.append(round(load, 1))

            # --- 4. EV session ---
            is_ev = ev_start_q <= q < (ev_start_q + ev_dur_q)
            ev_active.append(is_ev)
            ev_power_w.append(cfg.ev_power_w if is_ev else 0.0)

    day_start_indices.append(len(slots))
    return SyntheticWorld(
        climate=climate,
        cfg=cfg,
        slots=slots,
        pv_raw_forecast=pv_forecast,
        pv_actual_w=pv_actual_w,
        house_load_w=house_load_w,
        ev_active=ev_active,
        ev_power_w=ev_power_w,
        day_start_indices=day_start_indices,
        slot_day_idx=slot_day_idx,
    )


# ===========================================================================
# 3. Physical Battery Plant & Single-Period Closed-Loop Runner
# ===========================================================================
@dataclass
class PhysicalBatteryState:
    battery_cfg: BatteryConfig
    true_rte: float
    energy_ac_kwh: float
    standby_w: float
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
        target_discharge_w: int = 0,
        block_pv_charge: bool = False,
    ) -> tuple[float, float, float, float]:
        max_chg_kwh = (self.battery_cfg.max_charge_w / 1000.0) * QUARTER_H
        max_dis_kwh = (self.battery_cfg.max_discharge_w / 1000.0) * QUARTER_H
        e_max = self.battery_cfg.usable_capacity_kwh

        net_demand_w = house_plus_ev_w - pv_w
        net_demand_kwh = max(0.0, net_demand_w / 1000.0 * QUARTER_H)
        pv_surplus_kwh = max(0.0, -net_demand_w / 1000.0 * QUARTER_H)

        chg_ac_kwh = 0.0
        dis_ac_kwh = 0.0

        if mode == BatteryMode.CHARGE:
            target_e = self.battery_cfg.soc_to_usable_kwh(target_soc_pct)
            headroom_ac_out = max(0.0, target_e - self.energy_ac_kwh)
            max_ac_in_for_target = headroom_ac_out / self.true_rte
            req_in_kwh = (min(target_charge_w, self.battery_cfg.max_charge_w) / 1000.0) * QUARTER_H
            chg_ac_kwh = min(req_in_kwh, max_chg_kwh, max_ac_in_for_target)
            self.energy_ac_kwh = min(e_max, self.energy_ac_kwh + chg_ac_kwh * self.true_rte)
        elif mode == BatteryMode.EXPORT:
            req_w = target_discharge_w if target_discharge_w > 0 else self.battery_cfg.max_discharge_w
            req_dis_kwh = (min(req_w, self.battery_cfg.max_discharge_w) / 1000.0) * QUARTER_H
            dis_ac_kwh = min(req_dis_kwh, max_dis_kwh, self.energy_ac_kwh)
            self.energy_ac_kwh = max(0.0, self.energy_ac_kwh - dis_ac_kwh)
        elif mode in {BatteryMode.HOLD, BatteryMode.EV_PAUSE}:
            if pv_surplus_kwh > 0.0 and not (mode == BatteryMode.HOLD and block_pv_charge):
                headroom_ac_out = max(0.0, e_max - self.energy_ac_kwh)
                chg_ac_kwh = min(pv_surplus_kwh, max_chg_kwh, headroom_ac_out / self.true_rte)
                self.energy_ac_kwh = min(e_max, self.energy_ac_kwh + chg_ac_kwh * self.true_rte)
        elif mode == BatteryMode.DISCHARGE:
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


def _build_cal_cfg(cfg: RunConfig) -> CalibrationConfig:
    hh = HOUSEHOLDS[cfg.household_key]
    max_w = hh.cal_max_w + (1500.0 if cfg.heat_pump else 0.0) + (900.0 if cfg.summer_ac else 0.0)
    night_max = max(700.0, hh.standby_w * 2.2 + cfg.homelab_w + (1200.0 if cfg.heat_pump else 0.0))
    min_w = hh.cal_min_w
    d_night = max(min_w, min(night_max, hh.standby_w + cfg.homelab_w))
    d_morn = max(min_w, min(max_w, hh.standby_w + hh.morning_w * 0.45 + cfg.homelab_w))
    d_aft = max(min_w, min(max_w, hh.standby_w + hh.afternoon_w + cfg.homelab_w))
    d_eve = max(min_w, min(max_w, hh.standby_w + hh.evening_cook_w * 0.65 + cfg.homelab_w))
    d_late = max(min_w, min(max_w, hh.standby_w + hh.late_evening_w * 0.55 + cfg.homelab_w))

    return CalibrationConfig(
        load_profile_blocks=[
            LoadProfileBlockConfig(name="night", start_hour=0, end_hour=7, default_w=d_night, min_w=min_w, max_w=night_max),
            LoadProfileBlockConfig(name="morning", start_hour=7, end_hour=12, default_w=d_morn, min_w=min_w, max_w=max_w),
            LoadProfileBlockConfig(name="afternoon", start_hour=12, end_hour=17, default_w=d_aft, min_w=min_w, max_w=max_w),
            LoadProfileBlockConfig(name="evening_peak", start_hour=17, end_hour=21, default_w=d_eve, min_w=min_w, max_w=max_w),
            LoadProfileBlockConfig(name="late_evening", start_hour=21, end_hour=24, default_w=d_late, min_w=min_w, max_w=max_w),
        ],
        base_load_default_w=d_night,
        base_load_min_w=min_w,
        base_load_max_w=night_max,
    )


def _build_battery_cfg(cfg: RunConfig) -> tuple[BatteryConfig, float, float]:
    bs = BATTERY_SETUPS[cfg.battery_key]
    true_rte = cfg.true_rte_override if cfg.true_rte_override is not None else bs.true_rte
    standby_w = cfg.standby_w_override if cfg.standby_w_override is not None else bs.standby_w
    bcfg = BatteryConfig(
        nominal_capacity_kwh=bs.nominal_kwh,
        usable_capacity_kwh=bs.usable_kwh,
        max_charge_w=bs.max_charge_w,
        max_discharge_w=bs.max_discharge_w,
        degradation_eur_per_kwh=cfg.degradation_eur_kwh,
    )
    return bcfg, true_rte, standby_w


def _bill_for_grid_w(grid_w: float, slot: PriceSlot) -> float:
    kwh = (grid_w / 1000.0) * QUARTER_H
    if kwh >= 0.0:
        return kwh * slot.buy_eur_kwh
    return -(-kwh * slot.sell_eur_kwh)


@dataclass
class PeriodResult:
    season_key: str
    season_label: str
    days: int
    bill_no_battery_eur: float
    bill_dumb_eur: float
    bill_vp_eur: float
    gross_savings_dumb_eur: float
    net_savings_dumb_eur: float
    gross_savings_vp_eur: float
    net_savings_vp_eur: float
    vp_advantage_net_eur: float
    vp_advantage_gross_eur: float
    house_kwh: float
    ev_kwh: float
    pv_kwh: float
    pv_direct_self_kwh: float
    grid_import_no_batt_kwh: float
    grid_import_vp_kwh: float
    grid_export_no_batt_kwh: float
    grid_export_vp_kwh: float
    charged_kwh_vp: float
    grid_charged_kwh_vp: float
    pv_charged_kwh_vp: float
    discharged_kwh_vp: float
    exported_batt_kwh_vp: float
    discharged_kwh_dumb: float
    equivalent_cycles_vp: float
    mode_counts: dict[str, int]
    mode_switches: int
    switches_per_day: float
    micro_price_switches: int
    avg_charge_buy_price: float | None
    avg_discharge_buy_price: float | None
    ev_discharge_kwh_dumb: float
    ev_discharge_kwh_vp: float
    balance_completions: int
    balance_peak_pauses: int
    horizon_jumps: int
    horizon_jump_mode_flips: int
    final_base_load_w: float
    final_load_profile_w: dict[str, float]
    final_pv_factor: float
    final_measured_rte: float
    rte_updates: int
    airco_adapt_day: int | None
    trace_day: int
    anomalies: list[str]
    sample_day_trace: list[dict[str, Any]]
    full_day_quarters: list[dict[str, Any]]  # All 96 quarters on trace_day for SVG dispatch plot


def simulate_period(
    cfg: RunConfig,
    climate: SeasonClimate,
    days: int,
    *,
    capture_full_day: bool = False,
) -> PeriodResult:
    """Run a single closed-loop period using the real VenusPilot LP planner & calibration."""
    world = generate_world(cfg, climate, days=days)
    batt_cfg, true_rte, standby_w = _build_battery_cfg(cfg)
    planner_cfg = PlannerConfig(
        min_arbitrage_margin_eur=cfg.min_arbitrage_margin_eur,
        ev_block_grid_charging=cfg.ev_block_grid_charging,
        allow_grid_export_arbitrage=cfg.allow_grid_export_arbitrage,
    )
    cal_cfg = _build_cal_cfg(cfg)
    modbus_cfg = ModbusConfig()
    tariff_cfg = _make_tariff(cfg)

    n_sim = world.day_start_indices[days]
    init_e = batt_cfg.soc_to_usable_kwh(cfg.init_soc_pct)
    plant_dumb = PhysicalBatteryState(batt_cfg, true_rte, init_e, standby_w=standby_w)
    plant_vp = PhysicalBatteryState(batt_cfg, true_rte, init_e, standby_w=standby_w)

    storage = Storage(":memory:")
    balance_mon = BalanceMonitor(modbus_cfg)
    first_ts = world.slots[0].start_utc
    storage.set_state(
        "last_full_balance_at",
        value_text=(first_ts - timedelta(days=cfg.initial_days_since_balance)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now_utc=first_ts,
    )

    if cfg.warm_start_calibration:
        # Realistic steady-state warm start for annualized runs (calibration still updates daily at 03:15!)
        storage.set_state("pv_factor", value_num=cfg.true_pv_factor, now_utc=first_ts)
        storage.set_state("measured_rte", value_num=max(cal_cfg.rte_min, min(cal_cfg.rte_max, true_rte)), now_utc=first_ts)
        # Estimate realistic steady-state 5-block P25/P50/P75 profile from the first 7 days of daily block means
        by_day_blk: dict[tuple[int, str], list[float]] = {}
        warm_days = min(7, days)
        warm_end = world.day_start_indices[warm_days]
        for wi in range(warm_end):
            d_idx = world.slot_day_idx[wi]
            hr = world.slots[wi].start_utc.astimezone(TZ).hour
            blk = cal_cfg.block_for_hour(hr)
            by_day_blk.setdefault((d_idx, blk.name), []).append(world.house_load_w[wi])
        warm_prof: dict[str, float] = {}
        warm_quantiles: dict[str, dict[str, float]] = {}
        for blk in cal_cfg.load_profile_blocks:
            day_means = sorted(
                sum(vals) / len(vals)
                for (di, bname), vals in by_day_blk.items()
                if bname == blk.name and vals
            )
            if day_means:
                n_dm = len(day_means)
                q_vals: list[float] = []
                for frac in (0.25, 0.50, 0.75):
                    pos = frac * (n_dm - 1)
                    lo_i = int(math.floor(pos))
                    hi_i = int(math.ceil(pos))
                    v = day_means[lo_i] + (day_means[hi_i] - day_means[lo_i]) * (pos - lo_i)
                    q_vals.append(round(max(blk.min_w, min(blk.max_w, v)), 1))
                p25, p50, p75 = q_vals
                trimean = round(max(blk.min_w, min(blk.max_w, 0.25 * p25 + 0.50 * p50 + 0.25 * p75)), 1)
            else:
                p25 = p50 = p75 = trimean = round(blk.default_w, 1)
            warm_prof[blk.name] = trimean
            warm_quantiles[blk.name] = {"p25": p25, "p50": p50, "p75": p75}
        storage.save_load_profile(
            warm_prof,
            calibrated_blocks=list(warm_prof.keys()),
            base_load_w=warm_prof[cal_cfg.night_block.name],
            quantiles=warm_quantiles,
            now_utc=first_ts,
        )

    cal = storage.load_calibration(cal_cfg)

    bill_none = 0.0
    bill_dumb = 0.0
    bill_vp = 0.0
    ev_dis_dumb = 0.0
    ev_dis_vp = 0.0
    house_kwh = 0.0
    ev_kwh = 0.0
    pv_kwh = 0.0
    pv_direct_self_kwh = 0.0
    grid_import_no_batt_kwh = 0.0
    grid_import_vp_kwh = 0.0
    grid_export_no_batt_kwh = 0.0
    grid_export_vp_kwh = 0.0

    mode_counts: Counter[str] = Counter()
    mode_switches = 0
    prev_mode: BatteryMode | None = None
    grid_charged_kwh = 0.0
    pv_charged_kwh = 0.0
    exported_batt_kwh = 0.0
    chg_price_weighted = 0.0
    chg_weight_kwh = 0.0
    dis_price_weighted = 0.0
    dis_weight_kwh = 0.0

    balance_completions = 0
    balance_peak_pauses = 0
    horizon_jumps = 0
    horizon_jump_mode_flips = 0
    micro_price_switches = 0
    rte_updates = 0
    airco_adapt_day: int | None = None
    prev_tomorrow_avail: bool | None = None
    prev_mode_before_jump: BatteryMode | None = None
    prev_buy_price: float | None = None
    anomalies: list[str] = []

    sample_day_trace: list[dict[str, Any]] = []
    full_day_quarters: list[dict[str, Any]] = []
    trace_day_idx = min(max(0, cfg.trace_day - 1), max(0, days - 1))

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

        house_kwh += (house_w / 1000.0) * QUARTER_H
        ev_kwh += (ev_w / 1000.0) * QUARTER_H
        pv_kwh += (pv_w / 1000.0) * QUARTER_H
        pv_direct_self_kwh += (min(pv_w, total_load_w) / 1000.0) * QUARTER_H

        # Baseline 1: No battery
        grid_none_w = total_load_w - pv_w
        bill_none += _bill_for_grid_w(grid_none_w, slot)
        if grid_none_w >= 0.0:
            grid_import_no_batt_kwh += (grid_none_w / 1000.0) * QUARTER_H
        else:
            grid_export_no_batt_kwh += (-grid_none_w / 1000.0) * QUARTER_H

        # Baseline 2: Dumb 24/7 AstraMeter self-consumption
        g_dumb, _, _, d_dumb = plant_dumb.step(
            mode=BatteryMode.DISCHARGE,
            target_charge_w=0,
            target_soc_pct=100.0,
            house_plus_ev_w=total_load_w,
            pv_w=pv_w,
        )
        bill_dumb += _bill_for_grid_w(g_dumb, slot)
        if ev_on:
            ev_dis_dumb += d_dumb

        # Daily 03:15 live SQLite calibration
        if ts_local.hour == 3 and ts_local.minute == 15 and day_idx >= 1:
            yesterday_str = (ts_local.date() - timedelta(days=1)).strftime("%Y-%m-%d")
            prof_now = calibrate_load_profile_w(storage, cal_cfg, tz_name="Europe/Amsterdam", now_utc=ts_utc)
            if (
                cfg.forced_airco_days is not None
                and airco_adapt_day is None
                and day_idx > cfg.forced_airco_days[0]
                and prof_now.get("afternoon", 0.0) >= 850.0
            ):
                airco_adapt_day = day_idx - cfg.forced_airco_days[0]
            calibrate_pv_factor_for_day(storage, cal_cfg, yesterday_str, tz_name="Europe/Amsterdam", now_utc=ts_utc)
            cal = storage.load_calibration(cal_cfg)

        # Realistic 13:15 CET day-ahead publication horizon
        tomorrow_avail = (ts_local.hour > 13) or (ts_local.hour == 13 and ts_local.minute >= 15)
        if tomorrow_avail:
            end_horizon_idx = world.day_start_indices[min(len(world.day_start_indices) - 1, day_idx + 2)]
        else:
            end_horizon_idx = next_day_start_idx
        avail_slots = world.slots[i:end_horizon_idx]
        day_ref_slots = world.slots[today_start_idx:end_horizon_idx]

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

        if prev_tomorrow_avail is False and tomorrow_avail is True:
            horizon_jumps += 1
            if prev_mode_before_jump is not None and prev_mode_before_jump != cur.mode:
                horizon_jump_mode_flips += 1
        prev_tomorrow_avail = tomorrow_avail
        prev_mode_before_jump = cur.mode

        if hard_bal and cur.mode == BatteryMode.HOLD and "paused" in cur.reason.lower():
            balance_peak_pauses += 1
        if ev_on and (
            cur.mode == BatteryMode.EXPORT
            or (cur.mode == BatteryMode.DISCHARGE and not planner_cfg.ev_allow_peak_discharge)
        ):
            anomalies.append(f"{ts_local.isoformat()}: {cur.mode.value} during EV!")

        soc_before = plant_vp.soc_pct
        g_vp, batt_ac_w, c_vp, d_vp = plant_vp.step(
            mode=cur.mode,
            target_charge_w=cur.target_charge_w,
            target_discharge_w=cur.target_discharge_w,
            target_soc_pct=cur.target_soc_pct,
            house_plus_ev_w=total_load_w,
            pv_w=pv_w,
            block_pv_charge=cur.block_pv_charge,
        )
        bill_vp += _bill_for_grid_w(g_vp, slot)
        if g_vp >= 0.0:
            grid_import_vp_kwh += (g_vp / 1000.0) * QUARTER_H
        else:
            grid_export_vp_kwh += (-g_vp / 1000.0) * QUARTER_H
        if ev_on:
            ev_dis_vp += d_vp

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
            grid_exp_kwh = max(0.0, -g_vp / 1000.0 * QUARTER_H)
            batt_exp_kwh = min(d_vp, grid_exp_kwh)
            batt_house_kwh = max(0.0, d_vp - batt_exp_kwh)
            exported_batt_kwh += batt_exp_kwh
            dis_price_weighted += batt_house_kwh * slot.buy_eur_kwh + batt_exp_kwh * slot.sell_eur_kwh
            dis_weight_kwh += d_vp

        mode_counts[cur.mode.value] += 1
        if prev_mode is not None and cur.mode != prev_mode:
            mode_switches += 1
            if prev_buy_price is not None and abs(slot.buy_eur_kwh - prev_buy_price) < 0.015:
                micro_price_switches += 1
        prev_mode = cur.mode
        prev_buy_price = slot.buy_eur_kwh

        # 100% balance completion & fixed-anchor RTE
        is_charging_ctx = cur.mode == BatteryMode.CHARGE or (
            cur.mode in {BatteryMode.HOLD, BatteryMode.DISCHARGE} and (pv_w - total_load_w) > 100.0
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
        if just_balanced or rte_did_upd:
            cal = storage.load_calibration(cal_cfg)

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

        if day_idx == trace_day_idx:
            snap = {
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
            if capture_full_day:
                full_day_quarters.append(snap)
            if q_of_day % 4 == 0:
                sample_day_trace.append(snap)

    # Fair terminal stored-energy valuation
    final_avg_buy = sum(s.buy_eur_kwh for s in world.slots[:n_sim]) / max(1, n_sim)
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
    if avg_chg_price is not None and avg_dis_price is not None and avg_chg_price >= avg_dis_price and not cfg.fixed_tariff_2027:
        anomalies.append(f"Avg grid charge (€{avg_chg_price:.3f}) >= avg discharge (€{avg_dis_price:.3f})")

    final_cal = storage.load_calibration(cal_cfg)
    storage.close()

    return PeriodResult(
        season_key=climate.key,
        season_label=climate.label,
        days=days,
        bill_no_battery_eur=round(bill_none, 2),
        bill_dumb_eur=round(bill_dumb, 2),
        bill_vp_eur=round(bill_vp, 2),
        gross_savings_dumb_eur=round(gross_dumb, 2),
        net_savings_dumb_eur=round(net_dumb, 2),
        gross_savings_vp_eur=round(gross_vp, 2),
        net_savings_vp_eur=round(net_vp, 2),
        vp_advantage_net_eur=round(net_vp - net_dumb, 2),
        vp_advantage_gross_eur=round(gross_vp - gross_dumb, 2),
        house_kwh=round(house_kwh, 1),
        ev_kwh=round(ev_kwh, 1),
        pv_kwh=round(pv_kwh, 1),
        pv_direct_self_kwh=round(pv_direct_self_kwh, 1),
        grid_import_no_batt_kwh=round(grid_import_no_batt_kwh, 1),
        grid_import_vp_kwh=round(grid_import_vp_kwh, 1),
        grid_export_no_batt_kwh=round(grid_export_no_batt_kwh, 1),
        grid_export_vp_kwh=round(grid_export_vp_kwh, 1),
        charged_kwh_vp=round(plant_vp.total_charge_kwh, 1),
        grid_charged_kwh_vp=round(grid_charged_kwh, 1),
        pv_charged_kwh_vp=round(pv_charged_kwh, 1),
        discharged_kwh_vp=round(plant_vp.total_discharge_kwh, 1),
        exported_batt_kwh_vp=round(exported_batt_kwh, 1),
        discharged_kwh_dumb=round(plant_dumb.total_discharge_kwh, 1),
        equivalent_cycles_vp=round(plant_vp.total_discharge_kwh / batt_cfg.usable_capacity_kwh, 1),
        mode_counts=dict(mode_counts),
        mode_switches=mode_switches,
        switches_per_day=round(mode_switches / max(1, days), 1),
        micro_price_switches=micro_price_switches,
        avg_charge_buy_price=round(avg_chg_price, 3) if avg_chg_price is not None else None,
        avg_discharge_buy_price=round(avg_dis_price, 3) if avg_dis_price is not None else None,
        ev_discharge_kwh_dumb=round(ev_dis_dumb, 2),
        ev_discharge_kwh_vp=round(ev_dis_vp, 2),
        balance_completions=balance_completions,
        balance_peak_pauses=balance_peak_pauses,
        horizon_jumps=horizon_jumps,
        horizon_jump_mode_flips=horizon_jump_mode_flips,
        final_base_load_w=final_cal.base_load_w,
        final_load_profile_w=dict(final_cal.load_profile_w),
        final_pv_factor=final_cal.pv_factor,
        final_measured_rte=final_cal.measured_rte,
        rte_updates=rte_updates,
        airco_adapt_day=airco_adapt_day,
        trace_day=trace_day_idx + 1,
        anomalies=anomalies,
        sample_day_trace=sample_day_trace,
        full_day_quarters=full_day_quarters,
    )


# ===========================================================================
# 4. Annualized 4-Season Aggregator & Parallel Workers
# ===========================================================================
@dataclass
class AnnualResult:
    cfg: RunConfig
    simulated_days: int
    bill_no_batt_yr: float
    gross_dumb_yr: float
    net_dumb_yr: float
    gross_vp_yr: float
    net_vp_yr: float
    vp_adv_net_yr: float
    vp_adv_gross_yr: float
    capex_eur: float
    payback_years: float | None
    house_kwh_yr: float
    ev_kwh_yr: float
    pv_kwh_yr: float
    grid_chg_kwh_yr: float
    pv_chg_kwh_yr: float
    discharged_kwh_yr: float
    exported_batt_kwh_yr: float
    cycles_yr: float
    switches_per_day: float
    pv_self_cons_no_batt_pct: float | None
    pv_self_cons_vp_pct: float | None
    autarky_no_batt_pct: float
    autarky_vp_pct: float
    ev_dis_dumb_yr: float
    ev_dis_vp_yr: float
    anomalies: list[str]
    seasons: list[dict[str, Any]] = field(default_factory=list)

    def to_chart_row(self) -> dict[str, Any]:
        return {
            "key": self.cfg.key,
            "label": self.cfg.title,
            "household": self.cfg.household_key,
            "pv_key": self.cfg.pv_key,
            "battery_key": self.cfg.battery_key,
            "gross_vp_yr": self.gross_vp_yr,
            "net_vp_yr": self.net_vp_yr,
            "gross_dumb_yr": self.gross_dumb_yr,
            "net_dumb_yr": self.net_dumb_yr,
            "vp_adv_net_yr": self.vp_adv_net_yr,
            "payback_years": self.payback_years,
            "cycles_yr": self.cycles_yr,
        }


def _run_annual_worker(args: tuple[RunConfig, int]) -> AnnualResult:
    logging.getLogger("venuspilot").setLevel(logging.ERROR)
    cfg, season_days = args
    season_results: list[PeriodResult] = []
    for sk in FOUR_SEASONS:
        season_results.append(simulate_period(cfg, SEASONS[sk], days=season_days, capture_full_day=False))

    total_sim_days = sum(r.days for r in season_results)
    scale = 365.0 / max(1, total_sim_days)
    bs = BATTERY_SETUPS[cfg.battery_key]

    bill_none_yr = sum(r.bill_no_battery_eur for r in season_results) * scale
    gross_dumb_yr = sum(r.gross_savings_dumb_eur for r in season_results) * scale
    net_dumb_yr = sum(r.net_savings_dumb_eur for r in season_results) * scale
    gross_vp_yr = sum(r.gross_savings_vp_eur for r in season_results) * scale
    net_vp_yr = sum(r.net_savings_vp_eur for r in season_results) * scale

    house_yr = sum(r.house_kwh for r in season_results) * scale
    ev_yr = sum(r.ev_kwh for r in season_results) * scale
    pv_yr = sum(r.pv_kwh for r in season_results) * scale
    grid_chg_yr = sum(r.grid_charged_kwh_vp for r in season_results) * scale
    pv_chg_yr = sum(r.pv_charged_kwh_vp for r in season_results) * scale
    dis_yr = sum(r.discharged_kwh_vp for r in season_results) * scale
    exp_batt_yr = sum(r.exported_batt_kwh_vp for r in season_results) * scale
    cycles_yr = sum(r.equivalent_cycles_vp for r in season_results) * scale
    sw_day = sum(r.mode_switches for r in season_results) / max(1, total_sim_days)
    ev_dis_dumb_yr = sum(r.ev_discharge_kwh_dumb for r in season_results) * scale
    ev_dis_vp_yr = sum(r.ev_discharge_kwh_vp for r in season_results) * scale

    pv_direct_tot = sum(r.pv_direct_self_kwh for r in season_results)
    pv_tot = sum(r.pv_kwh for r in season_results)
    pv_exp_vp_tot = sum(r.grid_export_vp_kwh for r in season_results)
    if pv_tot > 1.0:
        sc_no = round(100.0 * pv_direct_tot / pv_tot, 1)
        sc_vp = round(100.0 * max(0.0, pv_tot - pv_exp_vp_tot) / pv_tot, 1)
    else:
        sc_no = None
        sc_vp = None

    total_demand = sum(r.house_kwh + r.ev_kwh for r in season_results)
    imp_no = sum(r.grid_import_no_batt_kwh for r in season_results)
    imp_vp = sum(r.grid_import_vp_kwh for r in season_results)
    aut_no = round(100.0 * max(0.0, total_demand - imp_no) / max(total_demand, 1e-6), 1)
    # Note: grid charging for arbitrage increases gross grid import; autarky reflects net self-supplied load
    aut_vp = round(
        100.0 * max(0.0, total_demand - max(0.0, imp_vp - sum(r.grid_charged_kwh_vp for r in season_results)))
        / max(total_demand, 1e-6),
        1,
    )

    payback = round(bs.capex_eur / gross_vp_yr, 1) if gross_vp_yr > 10.0 else None

    seasons_30d = []
    for r in season_results:
        m_scale = 30.0 / max(1, r.days)
        seasons_30d.append(
            {
                "key": r.season_key,
                "label": r.season_label.split(" ")[0],
                "gross_vp_mo": round(r.gross_savings_vp_eur * m_scale, 2),
                "net_vp_mo": round(r.net_savings_vp_eur * m_scale, 2),
                "net_dumb_mo": round(r.net_savings_dumb_eur * m_scale, 2),
                "pv_chg_mo": round(r.pv_charged_kwh_vp * m_scale, 1),
                "grid_chg_mo": round(r.grid_charged_kwh_vp * m_scale, 1),
            }
        )

    anomalies = [f"{r.season_key}: {a}" for r in season_results for a in r.anomalies]

    return AnnualResult(
        cfg=cfg,
        simulated_days=total_sim_days,
        bill_no_batt_yr=round(bill_none_yr, 1),
        gross_dumb_yr=round(gross_dumb_yr, 1),
        net_dumb_yr=round(net_dumb_yr, 1),
        gross_vp_yr=round(gross_vp_yr, 1),
        net_vp_yr=round(net_vp_yr, 1),
        vp_adv_net_yr=round(net_vp_yr - net_dumb_yr, 1),
        vp_adv_gross_yr=round(gross_vp_yr - gross_dumb_yr, 1),
        capex_eur=bs.capex_eur,
        payback_years=payback,
        house_kwh_yr=round(house_yr, 0),
        ev_kwh_yr=round(ev_yr, 0),
        pv_kwh_yr=round(pv_yr, 0),
        grid_chg_kwh_yr=round(grid_chg_yr, 0),
        pv_chg_kwh_yr=round(pv_chg_yr, 0),
        discharged_kwh_yr=round(dis_yr, 0),
        exported_batt_kwh_yr=round(exp_batt_yr, 1),
        cycles_yr=round(cycles_yr, 0),
        switches_per_day=round(sw_day, 1),
        pv_self_cons_no_batt_pct=sc_no,
        pv_self_cons_vp_pct=sc_vp,
        autarky_no_batt_pct=aut_no,
        autarky_vp_pct=aut_vp,
        ev_dis_dumb_yr=round(ev_dis_dumb_yr, 1),
        ev_dis_vp_yr=round(ev_dis_vp_yr, 1),
        anomalies=anomalies,
        seasons=seasons_30d,
    )


def _run_stress_worker(args: tuple[RunConfig, int, bool]) -> tuple[RunConfig, PeriodResult, float | None]:
    logging.getLogger("venuspilot").setLevel(logging.ERROR)
    cfg, days, capture_full = args
    assert cfg.climate_override is not None
    res = simulate_period(cfg, cfg.climate_override, days=days, capture_full_day=capture_full)
    no_ac_adv: float | None = None
    if cfg.forced_airco_days is not None and cfg.ac_power_w > 0.0:
        base_cfg = replace(cfg, forced_airco_days=None, ac_power_w=0.0)
        no_ac_adv = simulate_period(base_cfg, cfg.climate_override, days=days, capture_full_day=False).vp_advantage_net_eur
    return cfg, res, no_ac_adv


# ===========================================================================
# 5. Scenario Suite Definitions (Suite A, Suite B, Suite C)
# ===========================================================================
def build_suite_a_matrix() -> list[RunConfig]:
    """Core matrix: 3 Households × 2 PV states × 4 Battery Setups + 800W-capped 2×/3× comparisons."""
    configs: list[RunConfig] = []
    for hh_key in ("1p", "2p", "4p"):
        for pv_key in ("no_pv", "pv_4kwp_s"):
            batt_list = ["1x_800w", "1x_2500w", "2x_2500w", "3x_2500w"]
            # Include 800W-capped multi-unit variants for 2p (both PV/No-PV) and 4p (PV) for clean power-cap comparison
            if (hh_key == "2p") or (hh_key == "4p" and pv_key == "pv_4kwp_s"):
                batt_list = ["1x_800w", "1x_2500w", "2x_800w", "2x_2500w", "3x_800w", "3x_2500w"]
            for bk in batt_list:
                configs.append(
                    RunConfig(
                        key=f"{hh_key}_{pv_key}_{bk}",
                        title=f"{hh_key.upper()} · {PV_SETUPS[pv_key].label} · {BATTERY_SETUPS[bk].label}",
                        description="Core annualized matrix scenario",
                        household_key=hh_key,
                        battery_key=bk,
                        pv_key=pv_key,
                    )
                )
    return configs


def build_suite_b_sensitivities() -> list[RunConfig]:
    """One-at-a-time parameter sensitivity scenarios vs Baseline (`2p_pv_4kwp_s_1x_800w`)."""
    return [
        # 1. Battery wear / degradation threshold (vs. default € 0.02/kWh)
        RunConfig(
            key="sens_deg_000",
            title="Wear cost € 0.00/kWh (calendar-life view)",
            description="Treats CapEx as fixed sunk cost; maximizes raw cash bill savings & winter arbitrage cycles.",
            degradation_eur_kwh=0.00,
        ),
        RunConfig(
            key="sens_deg_003",
            title="Wear cost € 0.03/kWh (slightly tighter)",
            description="Adds € 0.01/kWh wear hurdle above the € 0.02 default to compare borderline winter cycles.",
            degradation_eur_kwh=0.03,
        ),
        RunConfig(
            key="sens_deg_006",
            title="Wear cost € 0.06/kWh (conservative)",
            description="Previous conservative wear hurdle; skips moderate autumn/winter spreads.",
            degradation_eur_kwh=0.06,
        ),
        RunConfig(
            key="sens_deg_010",
            title="Wear cost € 0.10/kWh (strict wear)",
            description="High cycle-wear hurdle; restricts cycling mainly to PV surplus and steep spreads.",
            degradation_eur_kwh=0.10,
        ),
        # 2. Arbitrage safety margin & grid export trading
        RunConfig(
            key="sens_margin_000",
            title="Arbitrage margin € 0.00/kWh (no buffer)",
            description="Removes the € 0.01/kWh grid-charge & export safety margin.",
            min_arbitrage_margin_eur=0.00,
        ),
        RunConfig(
            key="sens_margin_005",
            title="Arbitrage margin € 0.05/kWh (strict)",
            description="Requires a € 0.05/kWh extra net margin before grid charging or grid export.",
            min_arbitrage_margin_eur=0.05,
        ),
        RunConfig(
            key="sens_no_export",
            title="Export Trading OFF (house-only LP)",
            description="Disables `allow_grid_export_arbitrage` (EXPORT mode) to isolate pure house self-consumption + grid charge.",
            allow_grid_export_arbitrage=False,
        ),
        # 3. PV sizing & roof orientation
        RunConfig(
            key="sens_pv_4kwp_ew",
            title="PV: 4 kWp East-West (15° roof)",
            description="Lower noon peak, stronger morning/evening shoulders (~88% of South annual yield).",
            pv_key="pv_4kwp_ew",
        ),
        RunConfig(
            key="sens_pv_6kwp_s",
            title="PV: 6 kWp South (35° roof)",
            description="Larger roof array (~5,700 kWh/yr); fills battery faster on shoulder days.",
            pv_key="pv_6kwp_s",
        ),
        RunConfig(
            key="sens_pv_8kwp_s",
            title="PV: 8 kWp South (35° roof)",
            description="Large family PV array (~7,600 kWh/yr); frequent full-battery curtailment at 1× unit.",
            pv_key="pv_8kwp_s",
        ),
        # 4. Electrification loads (EV, Heat Pump, AC, Homelab)
        RunConfig(
            key="sens_ev_smart_allow",
            title="Smart EV (night/midday, grid-chg allowed)",
            description="10× 7.4 kW sessions/mo in cheap hours; `ev_block_grid_charging=false` lets battery co-charge.",
            ev_mode="smart",
            ev_block_grid_charging=False,
        ),
        RunConfig(
            key="sens_ev_smart_block",
            title="Smart EV (night/midday, grid-chg blocked)",
            description="Same Smart EV sessions, but `ev_block_grid_charging=true` blocks battery grid charging during EV.",
            ev_mode="smart",
            ev_block_grid_charging=True,
        ),
        RunConfig(
            key="sens_ev_evening",
            title="Unscheduled Evening EV (17:30–19:30)",
            description="10× 7.4 kW evening plug-ins; tests `EV_PAUSE` protection vs dumb self-consumption drain.",
            ev_mode="evening",
            ev_block_grid_charging=False,
        ),
        RunConfig(
            key="sens_hp_4p_1x800",
            title="4p + Heat Pump (+2.8 MWh/yr, 1× 800 W)",
            description="All-electric 4-person home with air-to-water heat pump and 1× 800 W battery.",
            household_key="4p",
            battery_key="1x_800w",
            heat_pump=True,
        ),
        RunConfig(
            key="sens_hp_4p_2x2500",
            title="4p + Heat Pump (+2.8 MWh/yr, 2× 5 kW)",
            description="All-electric 4-person home with heat pump and 2× unrestricted Venus E (10.24 kWh / 5 kW).",
            household_key="4p",
            battery_key="2x_2500w",
            heat_pump=True,
        ),
        RunConfig(
            key="sens_ac_summer",
            title="Summer Air Conditioning (+850 W hot days)",
            description="Realistic Dutch summer cooling on sunny afternoons (12:00–17:30).",
            summer_ac=True,
        ),
        RunConfig(
            key="sens_homelab",
            title="Home-Office / Homelab (+150 W 24/7)",
            description="Always-on Proxmox server, NAS, and network gear (+1,314 kWh/yr base load).",
            homelab_w=150.0,
        ),
        # 5. Market volatility & contract type
        RunConfig(
            key="sens_epex_low",
            title="EPEX Low Volatility (0.6× spreads)",
            description="Calmer wholesale price curve with fewer negative hours and smaller evening spikes.",
            epex_vol_mult=0.6,
        ),
        RunConfig(
            key="sens_epex_high",
            title="EPEX High Volatility (1.5× spreads, 2028+)",
            description="Steeper duck curve with deeper midday negative dips and sharper evening peaks.",
            epex_vol_mult=1.5,
        ),
        RunConfig(
            key="sens_fixed_2027",
            title="Fixed 2027 Tariff (€0.28 buy / €0.05 exp)",
            description="Post-net-metering fixed contract (zero arbitrage spread, pure € 0.23/kWh PV self-consumption).",
            fixed_tariff_2027=True,
        ),
        # 6. Battery efficiency & standby draw
        RunConfig(
            key="sens_rte_75",
            title="Lower Battery RTE (75% cold garage)",
            description="Lower conversion efficiency (75% vs 81% nominal) reduces arbitrage viability.",
            true_rte_override=0.75,
        ),
        RunConfig(
            key="sens_rte_85",
            title="Higher Battery RTE (85% optimal load)",
            description="Best-case round-trip efficiency (85% vs 81% nominal).",
            true_rte_override=0.85,
        ),
        RunConfig(
            key="sens_standby_18w",
            title="High Standby Draw (18 W off-grid port ON)",
            description="Leaving Marstek backup/off-grid socket + Bluetooth enabled (+10 W continuous idle draw).",
            standby_w_override=18.0,
        ),
    ]


def build_suite_c_stress_tests() -> list[tuple[RunConfig, bool]]:
    """6 deep 30-day cold-start calibration & controller stress tests."""
    return [
        (
            RunConfig(
                key="stress_winter",
                title="1. Winter — Calibrated January (2p + 4 kWp, cold-start calibration)",
                description=(
                    "Realistic January mix of windy low-spread days, normal winter days, and cold evening peaks "
                    "(~110 kWh PV). Cold-starts calibration from defaults to verify live convergence."
                ),
                warm_start_calibration=False,
                climate_override=SEASONS["winter"],
                trace_day=24,  # Crisp winter arbitrage day with grid charge + evening peak discharge
            ),
            False,
        ),
        (
            RunConfig(
                key="stress_summer",
                title="2. Summer — Calibrated July & Negative Midday EPEX (2p + 4 kWp)",
                description=(
                    "Realistic Dutch July PV (~495 kWh/mo) with weekend/sunny negative midday EPEX troughs "
                    "(no zero-clamp on export) and evening self-consumption."
                ),
                warm_start_calibration=False,
                climate_override=SEASONS["summer"],
                trace_day=13,  # Sunny negative-dip weekend/summer day
            ),
            True,  # Capture all 96 quarters for SVG dispatch chart
        ),
        (
            RunConfig(
                key="stress_flat",
                title="3. Flat Market — Anti-Chatter & No Unprofitable Grid Charging (October)",
                description=(
                    "30 days of suppressed EPEX spreads (~€ 0.04–0.06/kWh, well below RTE + € 0.02 + € 0.01). "
                    "Verifies VenusPilot avoids losing grid-charge cycles while keeping mode switches low."
                ),
                warm_start_calibration=False,
                climate_override=SeasonClimate(
                    key="flat",
                    label="Flat (Oct)",
                    start_date_local=(2027, 10, 4),
                    seed=2404,
                    spot_base=0.105,
                    spot_amp_morning=0.014,
                    spot_amp_evening=0.028,
                    spot_midday_dip=0.010,
                    spot_daily_vol=0.008,
                    spot_noise=0.004,
                    neg_prob_weekday=0.0,
                    neg_prob_weekend=0.0,
                    neg_depth=0.0,
                    pv_peak_ratio=0.68,
                    sunrise_h=7.75,
                    sunset_h=18.50,
                    cloud_mean=0.52,
                    load_seasonal_mult=1.0,
                    hp_avg_w=0.0,
                    ac_hot_prob=0.0,
                ),
                trace_day=12,
            ),
            False,
        ),
        (
            RunConfig(
                key="stress_extreme",
                title="4. Extreme — Autumn Storm (Negative) + Cold Dunkelflaute + EV (November)",
                description=(
                    "First 15 days heavy North Sea windstorms (spot down to € -0.18 bare); last 15 days cold "
                    "Dunkelflaute with evening peaks above € 0.65 all-in, plus 6 unscheduled evening EV sessions."
                ),
                ev_mode="evening",
                ev_sessions_per_30d=6,
                warm_start_calibration=False,
                climate_override=SeasonClimate(
                    key="extreme",
                    label="Extreme (Nov)",
                    start_date_local=(2027, 11, 1),
                    seed=2505,
                    spot_base=0.082,
                    spot_amp_morning=0.075,
                    spot_amp_evening=0.170,
                    spot_midday_dip=0.030,
                    spot_daily_vol=0.038,
                    spot_noise=0.009,
                    neg_prob_weekday=0.35,
                    neg_prob_weekend=0.50,
                    neg_depth=0.20,
                    pv_peak_ratio=0.52,
                    sunrise_h=8.0,
                    sunset_h=17.0,
                    cloud_mean=0.38,
                    load_seasonal_mult=1.08,
                    hp_avg_w=0.0,
                    ac_hot_prob=0.0,
                    dunkelflaute_second_half=True,
                ),
                trace_day=17,  # Textbook arbitrage day: cheap CHARGE -> HOLD -> expensive DISCHARGE
            ),
            True,  # Capture all 96 quarters for SVG dispatch chart
        ),
        (
            RunConfig(
                key="stress_hard_balance",
                title="5. Day-14 Hard-Balance Stress Test — Peak Pause & Resume (December)",
                description=(
                    "Starts at day 14 since last full balance (12% SoC) in dark December with sharp morning and "
                    "evening peaks. Verifies `balancing_hard` pauses in `HOLD` on price peaks and finishes at 100%."
                ),
                warm_start_calibration=False,
                initial_days_since_balance=14.0,
                init_soc_pct=12.0,
                climate_override=SeasonClimate(
                    key="hard_balance",
                    label="December",
                    start_date_local=(2027, 12, 1),
                    seed=2606,
                    spot_base=0.085,
                    spot_amp_morning=0.19,
                    spot_amp_evening=0.21,
                    spot_midday_dip=0.01,
                    spot_daily_vol=0.024,
                    spot_noise=0.006,
                    neg_prob_weekday=0.0,
                    neg_prob_weekend=0.0,
                    neg_depth=0.0,
                    pv_peak_ratio=0.44,
                    sunrise_h=8.75,
                    sunset_h=16.5,
                    cloud_mean=0.38,
                    load_seasonal_mult=1.14,
                    hp_avg_w=0.0,
                    ac_hot_prob=0.0,
                ),
                trace_day=1,
            ),
            False,
        ),
        (
            RunConfig(
                key="stress_heatwave_ac",
                title="6. Heatwave AC Adaptation — 10-Day Afternoon AC (+850 W, Days 21–30)",
                description=(
                    "Partly cloudy 2.5 kWp-equivalent roof (`pv_4kwp_ew` + lower cloud_mean) with a 10-day "
                    "heatwave adding +850 W AC from 12:00–17:30. Verifies `afternoon` block adapts in ~3–4 days."
                ),
                pv_key="pv_4kwp_ew",
                warm_start_calibration=False,
                forced_airco_days=(20, 29),
                ac_power_w=850.0,
                climate_override=replace(SEASONS["summer"], key="heatwave_ac", cloud_mean=0.42, pv_peak_ratio=0.60),
                trace_day=26,
            ),
            False,
        ),
    ]


# ===========================================================================
# 6. Realism Self-Audit & Report Renderer
# ===========================================================================
def compute_world_realism_stats(season_days: int) -> dict[str, Any]:
    """Measure generated synthetic world statistics to prove realism against Dutch benchmarks."""
    hh_kwh: dict[str, float] = {}
    for hk in ("1p", "2p", "4p"):
        tot = 0.0
        tot_d = 0
        cfg = RunConfig(key="audit", title="audit", description="", household_key=hk, pv_key="no_pv")
        for sk in FOUR_SEASONS:
            w = generate_world(cfg, SEASONS[sk], days=season_days)
            n = w.day_start_indices[season_days]
            tot += sum(w.house_load_w[:n]) * QUARTER_H / 1000.0
            tot_d += season_days
        hh_kwh[hk] = round(tot * 365.0 / tot_d, 0)

    pv_mo: dict[str, float] = {}
    epex_spreads: dict[str, float] = {}
    epex_means: dict[str, float] = {}
    neg_hours_total = 0.0
    cfg_pv = RunConfig(key="audit_pv", title="audit", description="", household_key="2p", pv_key="pv_4kwp_s")
    for sk in FOUR_SEASONS:
        w = generate_world(cfg_pv, SEASONS[sk], days=season_days)
        n = w.day_start_indices[season_days]
        pv_mo[sk] = round((sum(w.pv_actual_w[:n]) * QUARTER_H / 1000.0) * 30.0 / season_days, 0)
        spots = [s.spot_eur_kwh for s in w.slots[:n]]
        epex_means[sk] = sum(spots) / len(spots)
        spreads = []
        for di in range(season_days):
            s0, s1 = w.day_start_indices[di], w.day_start_indices[di + 1]
            ds = [s.spot_eur_kwh for s in w.slots[s0:s1]]
            spreads.append(max(ds) - min(ds))
        epex_spreads[sk] = sum(spreads) / len(spreads)
        neg_hours_total += sum(1 for sp in spots if sp < 0.0) * QUARTER_H

    pv_ew_yr = 0.0
    cfg_ew = RunConfig(key="audit_ew", title="audit", description="", household_key="2p", pv_key="pv_4kwp_ew")
    for sk in FOUR_SEASONS:
        w = generate_world(cfg_ew, SEASONS[sk], days=season_days)
        n = w.day_start_indices[season_days]
        pv_ew_yr += sum(w.pv_actual_w[:n]) * QUARTER_H / 1000.0
    pv_ew_yr = round(pv_ew_yr * 365.0 / (4 * season_days), 0)

    neg_hours_yr = round(neg_hours_total * 365.0 / (4 * season_days), 0)
    return {
        "house_kwh_yr": hh_kwh,
        "pv_monthly_kwh": pv_mo,
        "pv_4kwp_south_yr": round(sum(pv_mo.values()) * 3.0, 0),
        "pv_4kwp_ew_yr": pv_ew_yr,
        "epex_mean_yr": round(sum(epex_means.values()) / 4.0, 3),
        "epex_spreads": epex_spreads,
        "epex_metrics": {
            "jan_spread_ct": round(epex_spreads["winter"] * 100.0, 1),
            "jul_spread_ct": round(epex_spreads["summer"] * 100.0, 1),
            "neg_hours_yr": neg_hours_yr,
        },
    }


def _fmt_payback(pb: float | None) -> str:
    if pb is None:
        return ">25 yr"
    if pb > 25.0:
        return ">25 yr"
    return f"{pb:.1f} yr"


def _fmt_pct(count: int, total: int) -> str:
    pct = 100.0 * count / max(1, total)
    if count > 0 and pct < 0.05:
        return "<0.1%"
    return f"{pct:.1f}%"


def render_markdown_report(
    *,
    realism: dict[str, Any],
    suite_a: list[AnnualResult],
    suite_b: list[AnnualResult],
    suite_c: list[tuple[RunConfig, PeriodResult, float | None]],
    season_days: int,
    stress_days: int,
) -> str:
    lines: list[str] = []
    total_sim_days = sum(r.simulated_days for r in suite_a) + sum(r.simulated_days for r in suite_b) + sum(
        r.days for _, r, _ in suite_c
    )
    total_quarters = total_sim_days * 96

    baseline = next(r for r in suite_a if r.cfg.key == "2p_pv_4kwp_s_1x_800w")

    lines.append("# VenusPilot — Comprehensive Simulation Report & Parameter Study")
    lines.append("")
    lines.append(
        "> [!NOTE]\n"
        f"> Closed-loop **Netherlands-focused** simulation across **{len(suite_a) + len(suite_b) + len(suite_c)} scenarios** "
        f"(**{total_sim_days:,} simulated days / ~{total_quarters:,} real 15-minute LP solves**) exercising the "
        "actual VenusPilot domain code (`build_plan`, Dutch 2027 Zonneplan dynamic tariffs, 5-block load calibration, "
        "13:15 CET day-ahead publication, full-day `v_end`, anti-chatter hysteresis, `EV_PAUSE`, and 14-day cell balancing). "
        f"Annualized scenarios simulate 4 representative seasonal blocks (Jan, Apr, Jul, Oct × {season_days} days = "
        f"{4 * season_days} days/config) scaled to 365 days."
    )
    lines.append("")
    lines.append(
        "**Geographic scope disclaimer:** All electricity tariffs, taxes/VAT, wholesale EPEX SPOT spreads, solar PV yields, "
        "household load profiles, hardware street prices, payback periods, and optimization results in this report are calibrated "
        "specifically for **the Netherlands**. In other countries — with different energy taxes, VAT rates, export/feed-in tariffs, "
        "grid capacity charges (e.g., Belgian *capaciteitstarief* or German EEG), solar irradiance, or wholesale bidding zones — "
        "**costs, profits, payback times, and optimal battery sizing or dispatch strategies may differ substantially**."
    )
    lines.append("")

    # ------------------------------------------------------------------
    # Section 1: Data Realism Audit
    # ------------------------------------------------------------------
    lines.append("## 1. Data Realism Audit (Before vs. After Calibration)")
    lines.append("")
    lines.append(
        "Before expanding the scenario matrix, we audited the original synthetic world generator against "
        "published Dutch benchmarks (**Nibud / Milieu Centraal 2025–2026**, **PVGIS Netherlands**, "
        "**EPEX SPOT NL 2024–2025**, and **Marstek Venus E 3.0** field tests). The original generator had "
        "several systematic biases that overstated winter arbitrage and summer solar yield:"
    )
    lines.append("")
    lines.append("| Input Dimension | Old Simulator | Calibrated Model (This Report) | Real Dutch Benchmark | Key Correction Made |")
    lines.append("| :--- | :--- | :--- | :--- | :--- |")
    lines.append(
        f"| **Household load (excl. EV/HP)** | Single profile: `4,417–5,079 kWh/yr` | "
        f"1p `{realism['house_kwh_yr']['1p']:.0f}`, 2p `{realism['house_kwh_yr']['2p']:.0f}`, 4p `{realism['house_kwh_yr']['4p']:.0f} kWh/yr` | "
        "1p ~1,600–1,800 · 2p ~2,450–2,700 · 4p ~3,510–4,000 kWh/yr *(Nibud)* | "
        "Split into 1p/2p/4p with weekday/weekend & seasonal shifts |"
    )
    lines.append(
        f"| **4 kWp South PV yield** | Jan `59`, Apr `382`, Jul `757`, Oct `192` kWh/mo | "
        f"Jan `{realism['pv_monthly_kwh']['winter']:.0f}`, Apr `{realism['pv_monthly_kwh']['spring']:.0f}`, "
        f"Jul `{realism['pv_monthly_kwh']['summer']:.0f}`, Oct `{realism['pv_monthly_kwh']['autumn']:.0f}` (`~{realism['pv_4kwp_south_yr']:.0f}/yr`) | "
        "Jan ~110, Apr ~430, Jul ~495, Oct ~240 (`~3,800 kWh/yr`, *PVGIS NL*) | "
        "Fixed 55% July overestimate & 2× Jan underestimate; added AR(1) clouds |"
    )
    lines.append(
        f"| **EPEX daily bare spread** | Jan `€ 0.250`, Jul `€ 0.299` every day | "
        f"Jan `€ {realism['epex_spreads']['winter']:.3f}`, Apr `€ {realism['epex_spreads']['spring']:.3f}`, "
        f"Jul `€ {realism['epex_spreads']['summer']:.3f}`, Oct `€ {realism['epex_spreads']['autumn']:.3f}` | "
        "Mean spot `€ 0.075–0.087`; typical daily spread `€ 0.12–0.18` *(EPEX NL)* | "
        "Added windy/calm/peak day mix, weekend effect & AR(1) 15m steps |"
    )
    lines.append(
        f"| **Negative EPEX hours/yr** | Implied `~888 h/yr` (74 h in July alone) | "
        f"`~{realism['epex_metrics']['neg_hours_yr']:.0f} h/yr` (mean bare `€ {realism['epex_mean_yr']:.3f}/kWh`) | "
        "`458 h` (2024) → `584 h` (2025) *(EPEX SPOT NL)* | "
        "Calibrated weekday vs. weekend midday solar negative probabilities |"
    )
    lines.append(
        "| **Marstek Venus E 3.0 physics** | 800 W only, `11 W` idle, `4.70 kWh` fixed | "
        "800 W (`4.70 kWh`, `81.0%`) vs 2.5 kW (`4.45 kWh`, `79.5%`), `8 W/unit` | "
        "`~4.6–4.7 kWh` usable @ 800 W, `79–82%` RTE, `7–8 W` idle, `~€ 1,050/unit` | "
        "Modeled C-rate derating, per-unit idle scaling (`8/16/24 W`), & CapEx |"
    )
    lines.append(
        "| **EV charging schedule** | 67% plugged in at 18:00–20:00 peak | "
        "Separate **Smart EV** (cheap night/midday) vs **Evening EV** scenarios | "
        "Dynamic EV owners schedule off-peak; occasional urgent evening plug-ins | "
        "Separated realistic smart charging from evening `EV_PAUSE` stress test |"
    )
    lines.append("")
    lines.append("![Data Realism Audit — Old vs Calibrated Model vs Dutch Benchmarks](charts/01_realism_benchmark.svg)")
    lines.append("")

    # ------------------------------------------------------------------
    # Section 2: Parameter Assumptions & Methodology
    # ------------------------------------------------------------------
    lines.append("## 2. Parameter Assumptions & Modeling Methodology")
    lines.append("")
    lines.append("### 2.1 Tariffs, Controller Defaults & Economic Accounting")
    lines.append("")
    lines.append("| Parameter | Value | Rationale / Source |")
    lines.append("| :--- | :--- | :--- |")
    lines.append("| **2027 Dynamic Buy Tariff** | `1.21 × spot + € 0.1265/kWh` | Zonneplan 2027 (post-net-metering): 21% VAT + € 0.0200 markup + € 0.1065 energy tax |")
    lines.append("| **2027 Dynamic Export Tariff** | `spot + € 0.0200/kWh` (unclamped) | No VAT, no energy tax; negative spot below `-€ 0.02` genuinely costs money to export |")
    lines.append("| **2027 Fixed Comparison Tariff** | `€ 0.280` buy / `€ 0.050` net export | Typical post-net-metering fixed contract net of feed-in fees (`terugleverkosten`) |")
    lines.append("| **Battery Wear Cost (`c_deg`)** | `€ 0.02/kWh` discharged *(default)* | Calendar-life-oriented default (~200–300 cycles/yr); sensitivity also tests `€ 0.00`, `€ 0.03`, `€ 0.06`, and `€ 0.10/kWh` |")
    lines.append("| **Grid Arbitrage Margin (`m_arb`)** | `€ 0.01/kWh` on grid charge & export | Total hurdle above pure RTE is `€ 0.02 + € 0.01/0.80 = € 0.0325/kWh` on grid arbitrage and `€ 0.03/kWh` on `EXPORT`; PV storage stays at `c_deg` only |")
    lines.append("| **Grid Export Trading (`EXPORT`)** | `allow_grid_export_arbitrage = true` | Splits LP discharge into house offset (`price_buy`) + grid export (`price_sell`); only triggers Force Discharge (`42010=2`) on rare lucrative peaks |")
    lines.append("| **Load Calibration (P25/P50/P75)** | 5 daily blocks, 7-day window, `half_life = 5.0d` | Recency-weighted P25/P50/P75 quantiles: Tukey trimean (`0.25·P25 + 0.50·P50 + 0.25·P75`) in LP; `P75` protects Pass 2 PV unmasking |")
    lines.append("| **Anti-Chatter Hysteresis** | `mode_hysteresis_eur = € 0.015`, `min_charge_block_quarters = 2` | Suppresses micro-switching (`HOLD <-> DISCHARGE`) and 15m noise spikes |")
    lines.append("| **Day-Ahead Publication** | `13:15 CET` daily horizon jump | Before 13:15 only today is known (+ full-day `v_end`); from 13:15 today + tomorrow |")
    lines.append("| **LFP Cell Balancing** | Soft day 7–13, hard day 14 (paused on peaks) | Full 100% top-balance with taper confirmation & peak-price pause |")
    lines.append("| **Gross vs. Net Savings** | Gross = cash bill diff (+ terminal SoC adj.); Net = Gross − `c_deg × kWh_dis` | **Simple Payback = CapEx ÷ Gross Cash Savings** (avoids double-counting CapEx + wear) |")
    lines.append("")

    lines.append("### 2.2 Household, PV & Battery Hardware Assumptions")
    lines.append("")
    lines.append("| Battery Setup | Units | Power Limit | Nominal / Usable AC | True RTE | Idle Draw | Est. Installed CapEx (NL 2026) |")
    lines.append("| :--- | :---: | ---: | :---: | ---: | ---: | ---: |")
    for bk in ("1x_800w", "1x_2500w", "2x_800w", "2x_2500w", "3x_800w", "3x_2500w"):
        bs = BATTERY_SETUPS[bk]
        lines.append(
            f"| **{bs.label}** | {bs.units} | {bs.max_charge_w:,} W | "
            f"{bs.nominal_kwh:.2f} / {bs.usable_kwh:.2f} kWh | {bs.true_rte * 100:.1f}% | "
            f"{bs.standby_w:.0f} W | € {bs.capex_eur:,.0f} |"
        )
    lines.append("")
    lines.append(
        "> [!TIP]\n"
        "> **Config note for 1-person homes:** Because a realistic 1-person Dutch home has a `~110 W` night "
        "standby load (below VenusPilot's default `min_w: 200 W` floor), the `1p` simulations use `min_w: 60 W` "
        "in `calibration.load_profile_blocks`. Single-person households deploying VenusPilot should lower `min_w` to `80` in `config.yaml`."
    )
    lines.append("")

    # ------------------------------------------------------------------
    # Section 3: Core Matrix — Households × Batteries × Solar PV
    # ------------------------------------------------------------------
    lines.append("## 3. Core Annualized Matrix — Households × Batteries × Solar PV")
    lines.append("")
    lines.append(
        "Comparison across **1-person**, **2-person**, and **4-person** households, **without PV (0 kWp)** "
        "and **with 4 kWp South PV**, scaling from **1 battery (800 W plug-in and 2,500 W unrestricted)** "
        "up to **2 and 3 batteries**."
    )
    lines.append("")
    lines.append("![Annual Savings Matrix — Households x Batteries x Solar PV](charts/02_household_battery_pv_matrix.svg)")
    lines.append("")

    lines.append(
        "| Household | Solar PV | Battery Setup | Gross VP (€/yr) | Net VP (€/yr) | Net Dumb (€/yr) | "
        "VP Adv. (€/yr) | Payback (Gross) | Cycles/yr | Grid / PV Chg (kWh) | PV Self-Cons. |"
    )
    lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |")
    for r in suite_a:
        hh_s = {"1p": "1-Person", "2p": "2-Person", "4p": "4-Person"}[r.cfg.household_key]
        pv_s = "No PV" if r.cfg.pv_key == "no_pv" else "4 kWp S"
        b_s = {
            "1x_800w": "1× 800 W",
            "1x_2500w": "1× 2.5 kW",
            "2x_800w": "2× 800 W",
            "2x_2500w": "2× 5.0 kW",
            "3x_800w": "3× 800 W",
            "3x_2500w": "3× 7.5 kW",
        }[r.cfg.battery_key]
        sc_str = (
            f"{r.pv_self_cons_no_batt_pct:.0f}% → {r.pv_self_cons_vp_pct:.0f}%"
            if (r.pv_self_cons_no_batt_pct is not None and r.pv_self_cons_vp_pct is not None)
            else "—"
        )
        lines.append(
            f"| {hh_s} | {pv_s} | **{b_s}** | € {r.gross_vp_yr:.0f} | **€ {r.net_vp_yr:.0f}** | "
            f"€ {r.net_dumb_yr:.0f} | **{r.vp_adv_net_yr:+.0f} €** | {_fmt_payback(r.payback_years)} | "
            f"{r.cycles_yr:.0f} | {r.grid_chg_kwh_yr:.0f} / {r.pv_chg_kwh_yr:.0f} | {sc_str} |"
        )
    lines.append("")

    # Battery scaling & payback visual
    lines.append("### 3.1 Battery Scaling (800 W-Capped vs. Unrestricted) & Payback Analysis")
    lines.append("")
    lines.append("![Battery Scaling and Simple Payback Period](charts/03_battery_scaling_payback.svg)")
    lines.append("")
    r_2p_1_800 = next(r for r in suite_a if r.cfg.key == "2p_pv_4kwp_s_1x_800w")
    r_2p_1_2500 = next(r for r in suite_a if r.cfg.key == "2p_pv_4kwp_s_1x_2500w")
    r_2p_2_2500 = next(r for r in suite_a if r.cfg.key == "2p_pv_4kwp_s_2x_2500w")
    r_2p_3_2500 = next(r for r in suite_a if r.cfg.key == "2p_pv_4kwp_s_3x_2500w")
    r_4p_1_800 = next(r for r in suite_a if r.cfg.key == "4p_pv_4kwp_s_1x_800w")
    r_4p_2_2500 = next(r for r in suite_a if r.cfg.key == "4p_pv_4kwp_s_2x_2500w")
    r_2p_nopv_1 = next(r for r in suite_a if r.cfg.key == "2p_no_pv_1x_800w")
    lines.append(
        f"- **800 W plug-in vs. 2,500 W unrestricted (1 unit, 2p + 4 kWp PV):** Unrestricted 2.5 kW increases "
        f"gross cash savings from `€ {r_2p_1_800.gross_vp_yr:.0f}/yr` to `€ {r_2p_1_2500.gross_vp_yr:.0f}/yr` "
        f"(`{r_2p_1_2500.gross_vp_yr - r_2p_1_800.gross_vp_yr:+.0f} €/yr`), because it captures cooking/appliance peaks "
        f"above 800 W and charges faster in narrow negative-price troughs. However, once a `€ 400` dedicated 16 A "
        f"circuit is included, simple payback shifts from **`{_fmt_payback(r_2p_1_800.payback_years)}`** to "
        f"**`{_fmt_payback(r_2p_1_2500.payback_years)}`** — the 800 W plug-in setup delivers the sharpest ROI per euro invested."
    )
    lines.append(
        f"- **Diminishing returns & multi-unit economics at 2× and 3× batteries:** For a 2-person home with 4 kWp PV, gross savings grow from "
        f"`€ {r_2p_1_800.gross_vp_yr:.0f}/yr` (1× 800 W) → `€ {r_2p_2_2500.gross_vp_yr:.0f}/yr` (2× 5 kW) → "
        f"`€ {r_2p_3_2500.gross_vp_yr:.0f}/yr` (3× 7.5 kW), while CapEx triples and idle draw grows from `8 W` to `24 W` "
        f"(`~210 kWh/yr` standby overhead). With `EXPORT` trading enabled, VenusPilot strongly outperforms dumb self-consumption even on "
        f"2×–3× battery banks (`+{r_2p_2_2500.vp_adv_net_yr:.0f}` to `+{r_2p_3_2500.vp_adv_net_yr:.0f} €/yr`) by monetizing midday solar "
        f"troughs and cheap winter/spring spreads during evening peaks, yet marginal ROI still drops with each extra unit. A **2nd battery** "
        f"shines primarily for **4-person families** (`€ {r_4p_1_800.gross_vp_yr:.0f}` → `€ {r_4p_2_2500.gross_vp_yr:.0f}/yr`, "
        f"payback `{_fmt_payback(r_4p_2_2500.payback_years)}`) or all-electric heat-pump households (Section 5); a **3rd battery** "
        "is rarely economical at 2026 Dutch residential loads."
    )
    lines.append(
        f"- **Without solar panels (pure EPEX arbitrage):** Dumb self-consumption loses money (`€ {r_2p_nopv_1.net_dumb_yr:.0f}/yr`, "
        "pure idle draw), while VenusPilot generates positive cash savings (`€ "
        f"{r_2p_nopv_1.gross_vp_yr:.0f}/yr` gross, `€ {r_2p_nopv_1.net_vp_yr:.0f}/yr` net on 1× 800 W for 2p). "
        "Still, pure arbitrage without PV has a much longer payback (`"
        f"{_fmt_payback(r_2p_nopv_1.payback_years)}`) than PV-backed self-consumption (`{_fmt_payback(r_2p_1_800.payback_years)}`) "
        "because every grid-charged kWh pays energy tax + VAT (`€ 0.1265`) and loses ~19% to RTE."
    )
    lines.append("")

    # ------------------------------------------------------------------
    # Section 4: Seasonal Breakdown
    # ------------------------------------------------------------------
    lines.append("## 4. Seasonal Breakdown (Winter, Spring, Summer, Autumn)")
    lines.append("")
    lines.append("![Seasonal Breakdown — Savings and Charging Sources](charts/04_seasonal_breakdown.svg)")
    lines.append("")
    lines.append("| Season (30d eq.) | 2p + 4 kWp PV: VP Net | Dumb Net | VP Adv. | PV / Grid Chg | 2p No PV: VP Net | Dumb Net | VP Adv. |")
    lines.append("| :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: |")
    for spv, snp in zip(r_2p_1_800.seasons, r_2p_nopv_1.seasons, strict=True):
        lines.append(
            f"| **{spv['label']}** | € {spv['net_vp_mo']:.2f} | € {spv['net_dumb_mo']:.2f} | "
            f"**{spv['net_vp_mo'] - spv['net_dumb_mo']:+.2f} €** | "
            f"{spv['pv_chg_mo']:.0f} / {spv['grid_chg_mo']:.0f} kWh | "
            f"€ {snp['net_vp_mo']:.2f} | € {snp['net_dumb_mo']:.2f} | "
            f"**{snp['net_vp_mo'] - snp['net_dumb_mo']:+.2f} €** |"
        )
    lines.append("")

    # ------------------------------------------------------------------
    # Section 5: Parameter Sensitivity Suite
    # ------------------------------------------------------------------
    lines.append("## 5. Parameter Sensitivity Analysis (Other Relevant Factors)")
    lines.append("")
    lines.append(
        f"Each row varies one real-world parameter relative to the reference baseline (**2-Person + 4 kWp South PV + "
        f"1× 800 W**, Gross `€ {baseline.gross_vp_yr:.0f}/yr`, Net `€ {baseline.net_vp_yr:.0f}/yr`, "
        f"`{baseline.cycles_yr:.0f}` cycles/yr, Payback `{_fmt_payback(baseline.payback_years)}`). "
        "*(Note: Heat-pump rows use a 4-person home + 4 kWp PV to represent a realistic Dutch all-electric family house.)*"
    )
    lines.append("")
    lines.append("![Parameter Sensitivity Tornado Chart](charts/05_parameter_sensitivity_tornado.svg)")
    lines.append("")
    lines.append(
        "| Sensitivity Scenario | Gross VP (€/yr) | Net VP (€/yr) | Δ Net vs. Base | Net Dumb (€/yr) | "
        "VP Adv. (€/yr) | Payback | Cycles/yr | Grid / PV Chg (kWh) |"
    )
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    lines.append(
        f"| **Baseline (2p · 4 kWp S · 1× 800 W)** | € {baseline.gross_vp_yr:.0f} | **€ {baseline.net_vp_yr:.0f}** | "
        f"0 € | € {baseline.net_dumb_yr:.0f} | {baseline.vp_adv_net_yr:+.0f} € | "
        f"{_fmt_payback(baseline.payback_years)} | {baseline.cycles_yr:.0f} | "
        f"{baseline.grid_chg_kwh_yr:.0f} / {baseline.pv_chg_kwh_yr:.0f} |"
    )
    for r in sorted(suite_b, key=lambda x: x.net_vp_yr, reverse=True):
        d_net = r.net_vp_yr - baseline.net_vp_yr
        lines.append(
            f"| {r.cfg.title} | € {r.gross_vp_yr:.0f} | **€ {r.net_vp_yr:.0f}** | "
            f"{d_net:+.0f} € | € {r.net_dumb_yr:.0f} | **{r.vp_adv_net_yr:+.0f} €** | "
            f"{_fmt_payback(r.payback_years)} | {r.cycles_yr:.0f} | "
            f"{r.grid_chg_kwh_yr:.0f} / {r.pv_chg_kwh_yr:.0f} |"
        )
    lines.append("")

    # Key sensitivity takeaways
    s_by_key = {r.cfg.key: r for r in suite_b}
    lines.append("### Key Sensitivity Insights")
    lines.append("")
    lines.append(
        f"1. **Degradation hurdle (`€ 0.00` vs `€ 0.02` default vs `€ 0.03` vs `€ 0.06` vs `€ 0.10/kWh`):** Because an LFP battery running "
        f"`~{baseline.cycles_yr:.0f}` cycles/yr hits calendar age (~10–15 yr) well before cycle exhaustion (6,000 cycles), "
        f"the default `€ 0.02/kWh` captures profitable autumn/winter spreads (`€ {baseline.gross_vp_yr:.0f}/yr` gross, "
        f"`€ {baseline.net_vp_yr:.0f}/yr` net, payback `{_fmt_payback(baseline.payback_years)}`). Tightening to `€ 0.03/kWh` trims "
        f"gross cash savings slightly to `€ {s_by_key['sens_deg_003'].gross_vp_yr:.0f}/yr` (`{s_by_key['sens_deg_003'].cycles_yr:.0f}` cycles/yr, "
        f"net `€ {s_by_key['sens_deg_003'].net_vp_yr:.0f}/yr`), whereas the older conservative `€ 0.06/kWh` drops gross cash savings to "
        f"`€ {s_by_key['sens_deg_006'].gross_vp_yr:.0f}/yr` (`{s_by_key['sens_deg_006'].cycles_yr:.0f}` cycles/yr). Setting `€ 0.00` pushes gross cash to "
        f"`€ {s_by_key['sens_deg_000'].gross_vp_yr:.0f}/yr` (`{s_by_key['sens_deg_000'].cycles_yr:.0f}` cycles/yr)."
    )
    lines.append(
        f"2. **EPEX volatility is the single biggest market lever:** Moving from low volatility (`0.6×`, Net "
        f"`€ {s_by_key['sens_epex_low'].net_vp_yr:.0f}/yr`) to high 2028+ renewable volatility (`1.5×`, Net "
        f"`€ {s_by_key['sens_epex_high'].net_vp_yr:.0f}/yr`, Gross `€ {s_by_key['sens_epex_high'].gross_vp_yr:.0f}/yr`) "
        "dramatically expands both arbitrage and negative-price PV avoidance."
    )
    lines.append(
        f"3. **Fixed 2027 contract vs. Dynamic 2027:** Under a flat `€ 0.28` buy / `€ 0.05` net export contract, "
        f"pure PV self-consumption earns `€ {s_by_key['sens_fixed_2027'].gross_vp_yr:.0f}/yr` gross (`€ {s_by_key['sens_fixed_2027'].net_vp_yr:.0f}/yr` net, "
        f"payback `{_fmt_payback(s_by_key['sens_fixed_2027'].payback_years)}`). Notice that dumb 24/7 AstraMeter (`€ {s_by_key['sens_fixed_2027'].net_dumb_yr:.0f}/yr`) "
        f"actually beats the EPEX LP by `{abs(s_by_key['sens_fixed_2027'].vp_adv_net_yr):.0f} €/yr` on a flat tariff because with zero intraday spread, "
        "the LP's small `tie_breaker` slightly favors holding stored charge over immediate discharge. Takeaway: on a fixed flat contract, "
        "you do **not** need EPEX planning — run pure AstraMeter self-consumption."
    )
    ev_eve_adv = s_by_key["sens_ev_evening"].vp_adv_net_yr
    ev_eve_phrase = (
        f"still beats dumb self-consumption by **`{ev_eve_adv:+.0f} €/yr`** (`€ {s_by_key['sens_ev_evening'].net_vp_yr:.0f}` vs Dumb `€ {s_by_key['sens_ev_evening'].net_dumb_yr:.0f}/yr`) "
        "thanks to arbitrage & `EXPORT` on non-EV days, though it trims VenusPilot's advantage versus Smart EV"
        if ev_eve_adv >= 0
        else f"**costs `{abs(ev_eve_adv):.0f} €/yr`** (`€ {s_by_key['sens_ev_evening'].net_vp_yr:.0f}` vs Dumb `€ {s_by_key['sens_ev_evening'].net_dumb_yr:.0f}/yr`)"
    )
    lines.append(
        f"4. **Smart EV vs. Evening EV & `ev_block_grid_charging`:** With **Smart EV** charging in cheap night/midday hours, "
        f"VenusPilot beats dumb self-consumption by **`{s_by_key['sens_ev_smart_allow'].vp_adv_net_yr:+.0f} €/yr`** (`EV_PAUSE` prevents draining the home "
        f"battery during cheap hours), and keeping `ev_block_grid_charging: false` (`€ {s_by_key['sens_ev_smart_allow'].net_vp_yr:.0f}/yr`) matches or slightly beats "
        f"blocking (`€ {s_by_key['sens_ev_smart_block'].net_vp_yr:.0f}/yr`) because the battery can co-charge in the same cheap slots. "
        f"By contrast, if you plug in an **unscheduled EV right on the 18:00 price peak**, unconditionally blocking discharge via `EV_PAUSE` "
        f"saves `{s_by_key['sens_ev_evening'].ev_dis_dumb_yr:.0f} kWh/yr` of battery discharge into the car and {ev_eve_phrase} "
        "— because offsetting `800 W` of `€ 0.38/kWh` peak grid import is financially optimal whether the load is the oven or the EV! "
        "Use `EV_PAUSE` primarily for cheap/gray-hour EV sessions."
    )
    lines.append(
        f"5. **Heat pump + multi-battery synergy:** A 4-person all-electric heat-pump home achieves "
        f"`€ {s_by_key['sens_hp_4p_1x800'].gross_vp_yr:.0f}/yr` gross (payback `{_fmt_payback(s_by_key['sens_hp_4p_1x800'].payback_years)}`) on 1× 800 W and "
        f"**`€ {s_by_key['sens_hp_4p_2x2500'].gross_vp_yr:.0f}/yr` gross** (`€ {s_by_key['sens_hp_4p_2x2500'].net_vp_yr:.0f}/yr` net, payback "
        f"**`{_fmt_payback(s_by_key['sens_hp_4p_2x2500'].payback_years)}`**) on 2× unrestricted Venus E (10.24 kWh / 5 kW), because winter "
        "heat-pump demand absorbs every stored kWh during peak tariff hours."
    )
    standby_loss = round(baseline.net_vp_yr - s_by_key["sens_standby_18w"].net_vp_yr, 0)
    lines.append(
        f"6. **East-West PV & Standby Hygiene:** A `4 kWp East-West` roof yields slightly lower battery savings (`€ {s_by_key['sens_pv_4kwp_ew'].net_vp_yr:.0f}/yr`) "
        "simply because more solar is already consumed directly without needing storage (`"
        f"{s_by_key['sens_pv_4kwp_ew'].pv_self_cons_no_batt_pct:.0f}%` vs `{baseline.pv_self_cons_no_batt_pct:.0f}%` direct self-consumption). "
        f"Higher idle standby (`18 W` vs `8 W`) costs **`€ {standby_loss:.0f}/yr`** during idle quarters alone (and up to `~€ 18–20/yr` if an active "
        "backup/off-grid inverter draws `+10 W` continuously 24/7)."
    )
    extreme_res = next(r for c, r, _ in suite_c if c.key == "stress_extreme")
    lines.append(
        f"7. **Grid Export Trading (`EXPORT` mode, `allow_grid_export_arbitrage: true`):** Enabling active Force Discharge export "
        f"adds **`{baseline.net_vp_yr - s_by_key['sens_no_export'].net_vp_yr:+.0f} €/yr`** net (`{baseline.gross_vp_yr - s_by_key['sens_no_export'].gross_vp_yr:+.0f} €/yr` "
        f"gross, `{baseline.exported_batt_kwh_yr:.0f} kWh/yr` exported on 1× 800 W, shrinking payback from `{_fmt_payback(s_by_key['sens_no_export'].payback_years)}` "
        f"to `{_fmt_payback(baseline.payback_years)}`). Crucially, most of this upside comes not from grid-to-grid trading (which Dutch VAT + energy tax "
        f"keeps rare outside Dunkelflaute peaks like `stress_extreme`, `{extreme_res.exported_batt_kwh_vp:.1f} kWh` in 30d), but from **solar time-shifting "
        "in spring and summer**: absorbing surplus PV during negative midday troughs (`-€ 0.06/kWh` export) and exporting the surplus at `+€ 0.16/kWh` "
        "during evening peaks — which both earns a `+€ 0.22/kWh` spread and empties the battery for the next sunny day. Under high volatility (`1.5×`), "
        f"exports rise further to `{s_by_key['sens_epex_high'].exported_batt_kwh_yr:.0f} kWh/yr`."
    )
    lines.append("")

    # ------------------------------------------------------------------
    # Section 6: 30-Day Stress Tests, Cold-Start Calibration & 15m Traces
    # ------------------------------------------------------------------
    lines.append(f"## 6. {stress_days}-Day Stress Tests, Calibration Convergence & 15-Minute Dispatch Traces")
    lines.append("")
    lines.append(
        "To verify closed-loop controller safety and live SQLite calibration convergence from cold defaults "
        "(`pv_factor = 0.850` vs truth `0.900`, `RTE = 80.0%` vs truth `81.0%`), all 6 stress tests start cold:"
    )
    lines.append("")
    lines.append("![15-Minute Dispatch Traces — Winter Arbitrage vs Summer Negative-Price Solar](charts/06_typical_24h_dispatch.svg)")
    lines.append("")
    lines.append(
        "| Stress Scenario (30d) | Net Dumb | Net VP | VP Adv. | Switches/day | CHARGE / HOLD / DIS / EXP / EV | "
        "Balance (100% / pauses) | Converged (`night` / `pv_f` / `RTE`) |"
    )
    lines.append("| :--- | ---: | ---: | ---: | ---: | :---: | :---: | :---: |")
    for cfg_c, r, _ in suite_c:
        tot = max(1, sum(r.mode_counts.values()))
        modes_s = (
            f"{_fmt_pct(r.mode_counts.get('CHARGE', 0), tot)} / "
            f"{_fmt_pct(r.mode_counts.get('HOLD', 0), tot)} / "
            f"{_fmt_pct(r.mode_counts.get('DISCHARGE', 0), tot)} / "
            f"{_fmt_pct(r.mode_counts.get('EXPORT', 0), tot)} / "
            f"{_fmt_pct(r.mode_counts.get('EV_PAUSE', 0), tot)}"
        )
        lines.append(
            f"| **{cfg_c.title.split('—')[0].strip()}** | € {r.net_savings_dumb_eur:.2f} | "
            f"**€ {r.net_savings_vp_eur:.2f}** | **{r.vp_advantage_net_eur:+.2f} €** | "
            f"{r.switches_per_day:.1f} | {modes_s} | "
            f"{r.balance_completions}x / {r.balance_peak_pauses}q | "
            f"`{r.final_base_load_w:.0f}W` / `{r.final_pv_factor:.3f}` / `{r.final_measured_rte * 100:.1f}%` |"
        )
    lines.append("")

    for cfg_c, r, no_ac_adv in suite_c:
        lines.append(f"### {cfg_c.title}")
        lines.append("")
        lines.append(cfg_c.description)
        lines.append("")
        lines.append(
            f"- **Financials ({r.days}d):** No-battery bill `€ {r.bill_no_battery_eur:.2f}` → "
            f"Dumb net `€ {r.net_savings_dumb_eur:.2f}` → **VenusPilot net `€ {r.net_savings_vp_eur:.2f}`** "
            f"(gross `€ {r.gross_savings_vp_eur:.2f}`, VP advantage **`{r.vp_advantage_net_eur:+.2f} €`**)."
        )
        if no_ac_adv is not None:
            inc = r.vp_advantage_net_eur - no_ac_adv
            adapt_s = f"**{r.airco_adapt_day} days**" if r.airco_adapt_day is not None else "n/a"
            lines.append(
                f"- **Heatwave attribution:** Total advantage `{r.vp_advantage_net_eur:+.2f} €` = "
                f"`{no_ac_adv:+.2f} €` (partly-cloudy base) + **`{inc:+.2f} €`** (10-day AC heatwave); "
                f"`afternoon` adapted in {adapt_s} (final `afternoon = {r.final_load_profile_w.get('afternoon', 0):.0f} W`, "
                f"`night = {r.final_load_profile_w.get('night', 0):.0f} W`)."
            )
        if cfg_c.ev_mode != "none":
            lines.append(
                f"- **EV protection:** Dumb drained `{r.ev_discharge_kwh_dumb:.2f} kWh` into the EV; "
                f"VenusPilot blocked it completely (`{r.ev_discharge_kwh_vp:.2f} kWh`)."
            )
        lines.append(
            f"- **Switching & 13:15 jump:** `{r.switches_per_day:.1f}` switches/day (`{r.mode_switches}` total, "
            f"`{r.horizon_jump_mode_flips}/{r.horizon_jumps}` immediate flips at 13:15). "
            + ("Zero anomalies." if not r.anomalies else f"**Anomalies:** {'; '.join(r.anomalies)}")
        )
        lines.append("")
        lines.append("<details>")
        lines.append(f"<summary>Sample day trace (day {r.trace_day}, every 2 hours) — click to expand</summary>")
        lines.append("")
        lines.append("| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |")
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

    # ------------------------------------------------------------------
    # Section 7: Practical Sizing & Configuration Recommendations
    # ------------------------------------------------------------------
    lines.append("## 7. Practical Sizing & Configuration Conclusions")
    lines.append("")
    lines.append(
        "> [!IMPORTANT]\n"
        "> On realistic Dutch 2025–2027 data, a single **800 W plug-in Marstek Venus E 3.0** paired with **solar PV** "
        "is the clear ROI sweet spot for 1-person, 2-person, and standard 4-person households. "
        "Upgrading to 2× unrestricted units pays back inside a 10-year LFP lifespan mainly for high-demand 4-person "
        "families with a heat pump or EV, or under steeper future EPEX volatility."
    )
    lines.append("")
    lines.append("1. **1-Person Household (~1,710 kWh/yr):** Stick to **1× 800 W** (and only with solar PV for good payback). Lower `calibration.load_profile_blocks[0].min_w` to `80` in `config.yaml` so night standby calibrates accurately down to ~110 W.")
    lines.append("2. **2-Person Household (~2,630 kWh/yr):** **1× 800 W** with 4 kWp PV gives the best payback (`~5–7 yr` gross cash); upgrading to 2,500 W adds modest cash savings that rarely recover a € 400 electrician fee unless you have high evening cooking/AC spikes.")
    lines.append("3. **4-Person Family (~3,900 kWh/yr) / Heat Pump (~6,700+ kWh/yr):** **1× 800 W** achieves the fastest payback, while **2× Venus E (10.24 kWh)** delivers substantially higher annual savings with payback inside LFP calendar life when combined with a heat pump or 6+ kWp PV.")
    lines.append("4. **Without Solar Panels:** VenusPilot turns a negative-return dumb battery into positive annual savings via winter/spring EPEX arbitrage, yet payback remains long (>10 yr) due to energy tax + VAT + ~19% RTE loss on every grid-charged kWh.")
    lines.append(
        f"5. **Quick Free Wins in Real Deployment:** Disable the Marstek off-grid backup socket & Bluetooth (saves `€ {standby_loss:.0f}/yr` "
        "in idle draw, and up to `~€ 18–20/yr` if the backup inverter otherwise stays active 24/7), keep `ev_block_grid_charging: false` "
        "if your fuse allows co-charging during cheap hours, and keep the default `degradation_eur_per_kwh: 0.02` + `min_arbitrage_margin_eur: 0.01` "
        "(or compare `0.02` vs `0.03` on your own live history via `cli.py regret --deg 0.03`)."
    )
    lines.append("")
    return "\n".join(lines)


# ===========================================================================
# 7. CLI Entry Point
# ===========================================================================
def main() -> None:
    parser = argparse.ArgumentParser(description="VenusPilot realistic multi-scenario simulator & SVG chart generator")
    parser.add_argument(
        "--season-days",
        type=int,
        default=21,
        help="Simulated days per season (×4 seasons) for annualized suites A & B (default: 21 = 84d/config)",
    )
    parser.add_argument(
        "--stress-days",
        type=int,
        default=30,
        help="Simulated days per stress-test scenario in suite C (default: 30)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=min(8, os.cpu_count() or 4),
        help="Parallel worker processes (default: min(8, cpu_count))",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("docs/simulation_report.md"),
        help="Output Markdown report path",
    )
    args = parser.parse_args()

    t0 = time.perf_counter()
    print(
        f"Running VenusPilot simulation suite (season_days={args.season_days} × 4 = {args.season_days * 4}d/yr, "
        f"stress_days={args.stress_days}d, workers={args.workers})...",
        flush=True,
    )

    realism = compute_world_realism_stats(args.season_days)
    print(
        f"World realism check: 1p={realism['house_kwh_yr']['1p']:.0f} / 2p={realism['house_kwh_yr']['2p']:.0f} / "
        f"4p={realism['house_kwh_yr']['4p']:.0f} kWh/yr | 4kWp S={realism['pv_4kwp_south_yr']:.0f} kWh/yr "
        f"(Jan {realism['pv_monthly_kwh']['winter']:.0f}, Apr {realism['pv_monthly_kwh']['spring']:.0f}, "
        f"Jul {realism['pv_monthly_kwh']['summer']:.0f}, Oct {realism['pv_monthly_kwh']['autumn']:.0f}) | "
        f"EPEX mean €{realism['epex_mean_yr']:.3f}, neg ~{realism['epex_metrics']['neg_hours_yr']:.0f} h/yr",
        flush=True,
    )

    suite_a_cfgs = build_suite_a_matrix()
    suite_b_cfgs = build_suite_b_sensitivities()
    suite_c_specs = build_suite_c_stress_tests()

    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        print(f"Running Suite A ({len(suite_a_cfgs)} annualized household × battery × PV scenarios)...", flush=True)
        suite_a = list(pool.map(_run_annual_worker, [(c, args.season_days) for c in suite_a_cfgs]))
        print(f"  Suite A done ({time.perf_counter() - t0:.1f}s elapsed)", flush=True)

        print(f"Running Suite B ({len(suite_b_cfgs)} annualized parameter sensitivity scenarios)...", flush=True)
        suite_b = list(pool.map(_run_annual_worker, [(c, args.season_days) for c in suite_b_cfgs]))
        print(f"  Suite B done ({time.perf_counter() - t0:.1f}s elapsed)", flush=True)

        print(f"Running Suite C ({len(suite_c_specs)} × {args.stress_days}-day stress tests)...", flush=True)
        suite_c = list(
            pool.map(_run_stress_worker, [(c, args.stress_days, cap) for c, cap in suite_c_specs])
        )
        print(f"  Suite C done ({time.perf_counter() - t0:.1f}s elapsed)", flush=True)

    # Generate all 6 SVG charts
    charts_dir = args.out.parent / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)

    sim_charts.chart_realism_benchmark(
        cal_house_kwh=realism["house_kwh_yr"],
        cal_pv_monthly_kwh=realism["pv_monthly_kwh"],
        cal_epex_metrics=realism["epex_metrics"],
        out_path=charts_dir / "01_realism_benchmark.svg",
    )
    sim_charts.chart_household_battery_pv_matrix(
        [r.to_chart_row() for r in suite_a],
        out_path=charts_dir / "02_household_battery_pv_matrix.svg",
    )
    sim_charts.chart_battery_scaling_payback(
        scaling_rows_2p_pv=[r.to_chart_row() for r in suite_a if r.cfg.household_key == "2p" and r.cfg.pv_key == "pv_4kwp_s"],
        scaling_rows_4p_pv=[r.to_chart_row() for r in suite_a if r.cfg.household_key == "4p" and r.cfg.pv_key == "pv_4kwp_s"],
        scaling_rows_2p_nopv=[r.to_chart_row() for r in suite_a if r.cfg.household_key == "2p" and r.cfg.pv_key == "no_pv"],
        out_path=charts_dir / "03_battery_scaling_payback.svg",
    )
    r_2p_pv = next(r for r in suite_a if r.cfg.key == "2p_pv_4kwp_s_1x_800w")
    r_2p_nopv = next(r for r in suite_a if r.cfg.key == "2p_no_pv_1x_800w")
    sim_charts.chart_seasonal_breakdown(
        r_2p_pv.seasons,
        r_2p_nopv.seasons,
        out_path=charts_dir / "04_seasonal_breakdown.svg",
    )
    sim_charts.chart_parameter_sensitivity_tornado(
        baseline_net_yr=r_2p_pv.net_vp_yr,
        baseline_gross_yr=r_2p_pv.gross_vp_yr,
        items=[
            {
                "label": r.cfg.title,
                "net_vp_yr": r.net_vp_yr,
                "delta_net_yr": round(r.net_vp_yr - r_2p_pv.net_vp_yr, 1),
            }
            for r in suite_b
        ],
        out_path=charts_dir / "05_parameter_sensitivity_tornado.svg",
    )
    extreme_stress = next(r for c, r, _ in suite_c if c.key == "stress_extreme")
    summer_stress = next(r for c, r, _ in suite_c if c.key == "stress_summer")
    sim_charts.chart_typical_24h_dispatch(
        extreme_stress.full_day_quarters,
        summer_stress.full_day_quarters,
        out_path=charts_dir / "06_typical_24h_dispatch.svg",
    )

    report = render_markdown_report(
        realism=realism,
        suite_a=suite_a,
        suite_b=suite_b,
        suite_c=suite_c,
        season_days=args.season_days,
        stress_days=args.stress_days,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(report, encoding="utf-8")

    # Sanity-check anomaly count across all runs
    all_anomalies = [
        *[f"{r.cfg.key}: {a}" for r in suite_a for a in r.anomalies],
        *[f"{r.cfg.key}: {a}" for r in suite_b for a in r.anomalies],
        *[f"{c.key}: {a}" for c, r, _ in suite_c for a in r.anomalies],
    ]
    print(
        f"\nCompleted {len(suite_a) + len(suite_b) + len(suite_c)} scenarios + 6 SVG charts in "
        f"{time.perf_counter() - t0:.1f}s! Anomalies: {len(all_anomalies)}",
        flush=True,
    )
    for a in all_anomalies[:10]:
        print(f"  ANOMALY: {a}", flush=True)
    print(f"Report written to {args.out} and charts to {charts_dir}/", flush=True)


if __name__ == "__main__":
    main()
