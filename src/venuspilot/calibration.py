"""Module 3b: Self-calibrating model parameters (base_load_w, pv_factor, measured_rte)
and daily mirror summary computation."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np

from venuspilot.config import BatteryConfig, CalibrationConfig
from venuspilot.models import DailySummary
from venuspilot.storage import Storage

logger = logging.getLogger("venuspilot.calibration")


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def compute_savings_eur(rows: list[dict]) -> tuple[float, float, float]:
    """Compute realized `(savings_eur, charged_kwh, discharged_kwh)` over telemetry rows.

    Battery AC power sign convention: positive = charging, negative = discharging.
    - Grid-charged energy costs `price_buy_eur`.
    - Surplus PV absorbed by battery has opportunity cost `price_sell_eur`.
    - Discharged energy avoids grid import at `price_buy_eur`.
    """
    savings = 0.0
    charged_kwh = 0.0
    discharged_kwh = 0.0

    for row in rows:
        batt_w = row.get("batt_ac_avg_w")
        p_buy = row.get("price_buy_eur")
        p_sell = row.get("price_sell_eur")
        if batt_w is None or p_buy is None:
            continue

        grid_w = float(row.get("grid_avg_w") or 0.0)
        p_buy_f = float(p_buy)
        p_sell_f = float(p_sell) if p_sell is not None else p_buy_f

        if batt_w > 0.0:
            c_kwh = (float(batt_w) / 1000.0) * 0.25
            charged_kwh += c_kwh
            grid_import_kwh = max(0.0, (grid_w / 1000.0) * 0.25)
            c_grid = min(c_kwh, grid_import_kwh)
            c_pv = max(0.0, c_kwh - c_grid)
            savings -= c_grid * p_buy_f + c_pv * p_sell_f
        elif batt_w < 0.0:
            d_kwh = (-float(batt_w) / 1000.0) * 0.25
            discharged_kwh += d_kwh
            savings += d_kwh * p_buy_f

    return round(savings, 4), round(charged_kwh, 3), round(discharged_kwh, 3)


def calibrate_base_load_w(
    storage: Storage,
    cfg: CalibrationConfig,
    *,
    now_utc: datetime | None = None,
    min_samples: int | None = None,
) -> float:
    """Estimate `base_load_w` as P25 of battery-corrected household consumption over 7 days.

    House demand reconstruction:
        P_house = P_grid + P_pv_actual - P_batt_ac
    (since P_batt_ac < 0 when discharging, subtracting it adds battery output back).
    Defaults to 400 W, clamped to [200, 700] W; requires at least `base_load_min_samples` (48)
    and `P_house >= 50 W`. Once Modbus battery telemetry exists, skips rows where
    `batt_ac_avg_w IS NULL` (preventing AstraMeter outage backfill near 0 W from skewing P25);
    during cold start before any Modbus poll, allows Insights rows capped at `<= 2500 W` to
    exclude unlabeled EV charging spikes.
    """
    required_samples = min_samples if min_samples is not None else cfg.base_load_min_samples
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start_utc = ts_now - timedelta(days=cfg.base_load_window_days)
    rows = storage.get_telemetry_range(start_utc, ts_now)
    has_modbus = storage.has_any_modbus_telemetry()

    samples: list[float] = []
    for row in rows:
        if row.get("ev_charging"):
            continue
        grid_w = row.get("grid_avg_w")
        if grid_w is None:
            continue

        raw_batt = row.get("batt_ac_avg_w")
        if raw_batt is None:
            if has_modbus:
                # Skip backfilled/outage rows without battery telemetry once battery is online
                continue
            batt_w = 0.0
        else:
            batt_w = float(raw_batt)

        pv_actual = row.get("pv_actual_w")
        pv_raw = row.get("pv_forecast_raw_w")

        if pv_actual is not None:
            p_house = float(grid_w) + float(pv_actual) - batt_w
        else:
            # Without measured PV, only use dark/low-irradiance slots so solar doesn't skew P25
            if pv_raw is not None and float(pv_raw) >= 20.0:
                continue
            p_house = float(grid_w) - batt_w

        if p_house < 50.0:
            continue
        if raw_batt is None and p_house > 2500.0:
            # Cold-start Insights outlier guard against unlabeled 7.4 kW EV charging sessions
            continue
        samples.append(p_house)

    current = storage.get_state_num("base_load_w", cfg.base_load_default_w)
    if len(samples) < required_samples:
        logger.info(
            "Keeping base_load_w=%.1f W (only %d/%d valid samples)",
            current,
            len(samples),
            required_samples,
        )
        return current

    p25 = float(np.percentile(samples, 25))
    calibrated = round(_clamp(p25, cfg.base_load_min_w, cfg.base_load_max_w), 1)
    storage.set_state("base_load_w", value_num=calibrated, now_utc=ts_now)
    logger.info("Calibrated base_load_w=%.1f W (raw P25=%.1f W, n=%d)", calibrated, p25, len(samples))
    return calibrated


def calibrate_pv_factor_for_day(
    storage: Storage,
    cfg: CalibrationConfig,
    day_str: str,
    *,
    tz_name: str = "Europe/Amsterdam",
    now_utc: datetime | None = None,
) -> tuple[float, float, float, float]:
    """Update daily EWMA `pv_factor` over `day_str` (typically run at 03:15 over yesterday).

    Returns `(new_pv_factor, pv_pred_kwh, pv_actual_kwh, pv_error_kwh)`.
    Uses alpha=0.10 and clamps to [0.50, 1.30].
    """
    tz = ZoneInfo(tz_name)
    year, month, day = (int(part) for part in day_str.split("-"))
    local_start = datetime(year, month, day, 0, 0, 0, tzinfo=tz)
    local_end = local_start + timedelta(days=1)

    rows = storage.get_telemetry_range(
        local_start.astimezone(timezone.utc),
        local_end.astimezone(timezone.utc),
    )

    old_factor = storage.get_state_num("pv_factor", cfg.pv_factor_default)
    raw_kwh = 0.0
    actual_kwh = 0.0
    paired_raw_kwh = 0.0
    paired_actual_kwh = 0.0
    daylight_slots = 0
    covered_daylight_slots = 0

    for row in rows:
        raw_w = row.get("pv_forecast_raw_w")
        act_w = row.get("pv_actual_w")
        if raw_w is not None:
            raw_f = max(0.0, float(raw_w))
            raw_kwh += raw_f * 0.25 / 1000.0
            if raw_f > 20.0:
                daylight_slots += 1
                if act_w is not None:
                    covered_daylight_slots += 1
        if act_w is not None:
            actual_kwh += max(0.0, float(act_w)) * 0.25 / 1000.0
        if raw_w is not None and act_w is not None:
            paired_raw_kwh += max(0.0, float(raw_w)) * 0.25 / 1000.0
            paired_actual_kwh += max(0.0, float(act_w)) * 0.25 / 1000.0

    pv_pred_kwh = round(raw_kwh * old_factor, 3)
    pv_actual_kwh = round(actual_kwh, 3)
    pv_error_kwh = round(pv_actual_kwh - pv_pred_kwh, 3)

    coverage = (covered_daylight_slots / daylight_slots) if daylight_slots > 0 else 0.0
    if daylight_slots == 0 or coverage < cfg.pv_factor_min_coverage:
        logger.warning(
            "Skipping pv_factor update for %s (daylight pv_actual coverage %.0f%% < %.0f%%; %d/%d slots)",
            day_str,
            coverage * 100.0,
            cfg.pv_factor_min_coverage * 100.0,
            covered_daylight_slots,
            daylight_slots,
        )
        return old_factor, pv_pred_kwh, pv_actual_kwh, pv_error_kwh

    if paired_raw_kwh < cfg.pv_factor_min_pred_kwh or paired_actual_kwh <= 0.0:
        logger.info(
            "Skipping pv_factor update for %s (paired_raw=%.2f kWh, paired_actual=%.2f kWh)",
            day_str,
            paired_raw_kwh,
            paired_actual_kwh,
        )
        return old_factor, pv_pred_kwh, pv_actual_kwh, pv_error_kwh

    ratio = _clamp(paired_actual_kwh / paired_raw_kwh, cfg.pv_factor_min, cfg.pv_factor_max)
    updated = _clamp(
        cfg.pv_factor_alpha * ratio + (1.0 - cfg.pv_factor_alpha) * old_factor,
        cfg.pv_factor_min,
        cfg.pv_factor_max,
    )
    updated = round(updated, 4)
    storage.set_state("pv_factor", value_num=updated, now_utc=now_utc)
    logger.info(
        "Calibrated pv_factor=%.4f (day=%s, ratio=%.3f, old=%.4f, pred=%.2f, actual=%.2f kWh)",
        updated,
        day_str,
        ratio,
        old_factor,
        pv_pred_kwh,
        pv_actual_kwh,
    )
    return updated, pv_pred_kwh, pv_actual_kwh, pv_error_kwh


def calibrate_measured_rte(
    storage: Storage,
    cal_cfg: CalibrationConfig,
    batt_cfg: BatteryConfig,
    *,
    current_soc_pct: float,
    current_chg_kwh: float,
    current_dis_kwh: float,
    ac_power_w: int | None = None,
    soc_is_clean: bool = True,
    force_post_balance: bool = False,
    now_utc: datetime | None = None,
) -> tuple[float, bool]:
    """Update SoC-compensated `measured_rte` using a fixed anchor.

    Anchor only initializes/updates/resets when battery is calm (`|ac_power_w| <= 50 W`)
    AND `soc_is_clean` (`soc_raw == soc_filtered`, no active BMS glitch hold), or directly
    after a completed 100% cell balance (`force_post_balance=True`).
    Anchor only updates RTE once BOTH `elapsed >= 7 days` AND `delta_chg >= 15.0 kWh`.
    Because `batt_cfg.usable_capacity_kwh` is already in AC-dischargeable kWh:
        RTE_window = (delta_dis + delta_soc_usable_kwh) / delta_chg
    Uses alpha=0.05 and clamps to [0.74, 0.86].

    Returns `(measured_rte, was_updated)`.
    """
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    snap = storage.load_calibration(cal_cfg)
    old_rte = snap.measured_rte

    anchor_ready = force_post_balance or (
        soc_is_clean and (ac_power_w is None or abs(ac_power_w) <= 50)
    )
    if not anchor_ready:
        return old_rte, False

    def _set_anchor() -> None:
        storage.set_state("rte_anchor_ts", value_text=ts_now.strftime("%Y-%m-%dT%H:%M:%SZ"), now_utc=ts_now)
        storage.set_state("rte_anchor_soc", value_num=current_soc_pct, now_utc=ts_now)
        storage.set_state("rte_anchor_chg_kwh", value_num=current_chg_kwh, now_utc=ts_now)
        storage.set_state("rte_anchor_dis_kwh", value_num=current_dis_kwh, now_utc=ts_now)

    if (
        snap.rte_anchor_ts is None
        or snap.rte_anchor_soc is None
        or snap.rte_anchor_chg_kwh is None
        or snap.rte_anchor_dis_kwh is None
    ):
        _set_anchor()
        logger.info(
            "Initialized RTE anchor (soc=%.1f%%, chg=%.2f kWh, dis=%.2f kWh)",
            current_soc_pct,
            current_chg_kwh,
            current_dis_kwh,
        )
        return old_rte, False

    delta_chg = current_chg_kwh - snap.rte_anchor_chg_kwh
    delta_dis = current_dis_kwh - snap.rte_anchor_dis_kwh
    # Strictly negative delta indicates a firmware/counter reset -> re-anchor without updating RTE.
    # (Do NOT reset when delta_chg == 0.0.)
    if delta_chg < 0.0 or delta_dis < 0.0:
        logger.warning(
            "Marstek energy counters rolled back (dChg=%.2f, dDis=%.2f); resetting RTE anchor without updating measured_rte",
            delta_chg,
            delta_dis,
        )
        _set_anchor()
        return old_rte, False

    elapsed = ts_now - snap.rte_anchor_ts
    if elapsed < timedelta(days=cal_cfg.rte_min_days) or delta_chg < cal_cfg.rte_min_charged_kwh:
        return old_rte, False

    delta_soc_kwh = batt_cfg.delta_soc_to_usable_kwh(current_soc_pct - snap.rte_anchor_soc)
    raw_rte = (delta_dis + delta_soc_kwh) / delta_chg
    if raw_rte < 0.50 or raw_rte > 1.00:
        logger.warning(
            "Implausible window RTE=%.3f outside [0.50, 1.00] (dChg=%.2f, dDis=%.2f, dSoC_kwh=%.3f); "
            "resetting RTE anchor without updating measured_rte",
            raw_rte,
            delta_chg,
            delta_dis,
            delta_soc_kwh,
        )
        _set_anchor()
        return old_rte, False

    clamped_window = _clamp(raw_rte, cal_cfg.rte_min, cal_cfg.rte_max)
    new_rte = _clamp(
        cal_cfg.rte_alpha * clamped_window + (1.0 - cal_cfg.rte_alpha) * old_rte,
        cal_cfg.rte_min,
        cal_cfg.rte_max,
    )
    new_rte = round(new_rte, 4)

    storage.set_state("measured_rte", value_num=new_rte, now_utc=ts_now)
    _set_anchor()
    logger.info(
        "Calibrated measured_rte=%.4f (window_raw=%.4f, dChg=%.2f, dDis=%.2f, dSoC_kwh=%.3f, days=%.1f)",
        new_rte,
        raw_rte,
        delta_chg,
        delta_dis,
        delta_soc_kwh,
        elapsed.total_seconds() / 86400.0,
    )
    return new_rte, True


def build_daily_summary(
    storage: Storage,
    cal_cfg: CalibrationConfig,
    day_str: str,
    *,
    pv_pred_kwh: float,
    pv_actual_kwh: float,
    pv_error_kwh: float,
    modbus_uptime_pct: float = 100.0,
    balanced_full: bool = False,
    tz_name: str = "Europe/Amsterdam",
) -> DailySummary:
    """Build and persist one mirror row in `daily_summary` for local calendar day `day_str`."""
    tz = ZoneInfo(tz_name)
    year, month, day = (int(part) for part in day_str.split("-"))
    local_start = datetime(year, month, day, 0, 0, 0, tzinfo=tz)
    local_end = local_start + timedelta(days=1)

    rows = storage.get_telemetry_range(
        local_start.astimezone(timezone.utc),
        local_end.astimezone(timezone.utc),
    )

    savings_eur, charged_kwh, discharged_kwh = compute_savings_eur(rows)
    mode_switches = 0
    prev_mode: str | None = None
    for row in rows:
        mode = row.get("actual_mode") or row.get("planned_mode")
        if mode and prev_mode and mode != prev_mode:
            mode_switches += 1
        if mode:
            prev_mode = mode

    snap = storage.load_calibration(cal_cfg)
    summary = DailySummary(
        day=day_str,
        base_load_w=snap.base_load_w,
        pv_factor=snap.pv_factor,
        measured_rte=snap.measured_rte,
        charged_kwh=charged_kwh,
        discharged_kwh=discharged_kwh,
        savings_eur=savings_eur,
        pv_pred_kwh=round(pv_pred_kwh, 3),
        pv_actual_kwh=round(pv_actual_kwh, 3),
        pv_error_kwh=round(pv_error_kwh, 3),
        mode_switches=mode_switches,
        modbus_uptime_pct=round(modbus_uptime_pct, 1),
        balanced_full=balanced_full,
    )
    storage.upsert_daily_summary(summary)
    return summary
