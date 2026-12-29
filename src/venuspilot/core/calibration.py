"""Module 3b: Self-calibrating model parameters (base_load_w, pv_factor, measured_rte)
and daily mirror summary computation."""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from venuspilot.adapters.prices.tariffs import is_daylight_utc
from venuspilot.core.config import BatteryConfig, CalibrationConfig
from venuspilot.core.models import DailySummary
from venuspilot.core.storage import Storage, _parse_iso

logger = logging.getLogger("venuspilot.calibration")


def _finite_float(val: Any) -> float | None:
    """Convert `val` to float if present and finite (`not NaN/Inf`), else `None`."""
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _clamp(val: float, lo: float, hi: float) -> float:
    if not (math.isfinite(val) and math.isfinite(lo) and math.isfinite(hi)):
        raise ValueError(f"_clamp requires finite numbers (got val={val!r}, lo={lo!r}, hi={hi!r})")
    return max(lo, min(hi, val))


def _weighted_quantile(values: list[float], weights: list[float], q: float) -> float:
    """Compute exact linear-interpolated weighted quantile `q` in `[0, 1]`."""
    if not values or len(values) != len(weights):
        raise ValueError("values and weights must be non-empty and of equal length")
    pairs = sorted(zip(values, weights, strict=True), key=lambda pair: pair[0])
    if len(pairs) == 1:
        return float(pairs[0][0])
    sorted_vals = np.array([p[0] for p in pairs], dtype=float)
    sorted_w = np.array([max(0.0, float(p[1])) for p in pairs], dtype=float)
    total_w = float(np.sum(sorted_w))
    if total_w <= 0.0:
        return float(np.percentile(sorted_vals, q * 100.0))
    # Midpoint cumulative weight distribution (matches standard unweighted percentiles when weights are equal)
    cum_w = np.cumsum(sorted_w) - 0.5 * sorted_w
    cdf = cum_w / total_w
    return float(np.interp(q, cdf, sorted_vals))


def compute_savings_eur(rows: list[dict]) -> tuple[float, float, float]:
    """Compute realized `(savings_eur, charged_kwh, discharged_kwh)` over telemetry rows.

    Battery AC power sign convention: positive = charging, negative = discharging.
    - Grid-charged energy costs `price_buy_eur`.
    - Surplus PV absorbed by battery has opportunity cost `price_sell_eur`.
    - If `grid_avg_w` is missing (`None`/non-finite) while charging, conservatively counts
      the full charge energy as grid-charged (`c_grid = c_kwh`, never free PV).
    - Discharged energy serving house load avoids grid import at `price_buy_eur`;
      discharged energy exported to the grid (`grid_avg_w < 0`) earns `price_sell_eur`.
    """
    savings = 0.0
    charged_kwh = 0.0
    discharged_kwh = 0.0

    for row in rows:
        batt_w = _finite_float(row.get("batt_ac_avg_w"))
        p_buy_f = _finite_float(row.get("price_buy_eur"))
        if batt_w is None or p_buy_f is None:
            continue

        p_sell_raw = _finite_float(row.get("price_sell_eur"))
        p_sell_f = p_sell_raw if p_sell_raw is not None else p_buy_f
        grid_w_f = _finite_float(row.get("grid_avg_w"))

        if batt_w > 0.0:
            c_kwh = (batt_w / 1000.0) * 0.25
            charged_kwh += c_kwh
            if grid_w_f is None:
                c_grid = c_kwh
                c_pv = 0.0
            else:
                grid_import_kwh = max(0.0, (grid_w_f / 1000.0) * 0.25)
                c_grid = min(c_kwh, grid_import_kwh)
                c_pv = max(0.0, c_kwh - c_grid)
            savings -= c_grid * p_buy_f + c_pv * p_sell_f
        elif batt_w < 0.0:
            d_kwh = (-batt_w / 1000.0) * 0.25
            discharged_kwh += d_kwh
            if grid_w_f is not None and grid_w_f < 0.0:
                grid_export_kwh = (-grid_w_f / 1000.0) * 0.25
                d_export = min(d_kwh, grid_export_kwh)
                d_house = max(0.0, d_kwh - d_export)
                savings += d_house * p_buy_f + d_export * p_sell_f
            else:
                savings += d_kwh * p_buy_f

    return round(savings, 4), round(charged_kwh, 3), round(discharged_kwh, 3)


def _expected_quarters_for_day(
    local_day: date,
    cfg: CalibrationConfig,
    tz: ZoneInfo,
) -> dict[str, int]:
    """Compute exact DST-aware 15-minute slot count per load-profile block on `local_day`."""
    next_day = local_day + timedelta(days=1)
    start_utc = datetime(local_day.year, local_day.month, local_day.day, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    end_utc = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    counts: dict[str, int] = defaultdict(int)
    cur = start_utc
    while cur < end_utc:
        blk = cfg.block_for_hour(cur.astimezone(tz).hour)
        counts[blk.name] += 1
        cur += timedelta(minutes=15)
    return dict(counts)


def calibrate_load_profile_w(
    storage: Storage,
    cfg: CalibrationConfig,
    *,
    max_discharge_w: float | None = None,
    tz_name: str = "Europe/Amsterdam",
    latitude: float = 52.10,
    longitude: float = 5.10,
    now_utc: datetime | None = None,
) -> dict[str, float]:
    """Calibrate the 5 configurable daily load-profile blocks as P50 of daily block means.

    Runs daily at 03:15 local over the last `load_profile_window_days` (7) completed local
    calendar days `[D-7 00:00, D 00:00)` in `tz_name`:
      1. Filters valid quarters (`ev_charging == 0`, finite `grid_avg_w`, skips
         `batt_ac_avg_w IS NULL` once Modbus exists or caps cold-start at `<= 2500 W`,
         skips `pv_actual_w IS NULL` whenever `pv_forecast_raw_w >= 20 W` OR when
         `pv_forecast_raw_w IS NULL` outside `00:00–05:00` local time, requires
         `P_house >= 50 W`, does NOT cap at `max_discharge_w` so airco/cooking stay intact).
      2. Groups by `(local_date, block_name)` and computes arithmetic daily mean when
         valid quarter coverage >= `load_profile_min_day_coverage` (0.60) of that DST-exact day.
      3. Takes median (P50) across valid days once >= `load_profile_min_days` (3) exist,
         clamped to `[block.min_w, block.max_w]`.
      4. Fallback when a block has < 3 valid days: preserves `prev_profile[blk.name]` if that
         block was previously calibrated; otherwise falls back to calibrated `night` (clamped
         to block bounds), or `block.default_w` if `night` itself is not yet calibrated.
      5. Atomically persists `load_profile_w` JSON, calibrated block names, and `base_load_w` = `night`.
    """
    tz = ZoneInfo(tz_name)
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local_today = ts_now.astimezone(tz).date()
    local_end = datetime(local_today.year, local_today.month, local_today.day, 0, 0, tzinfo=tz)
    first_day = local_today - timedelta(days=cfg.load_profile_window_days)
    local_start = datetime(first_day.year, first_day.month, first_day.day, 0, 0, tzinfo=tz)

    expected_per_day_block: dict[tuple[str, str], int] = {}
    for offset in range(cfg.load_profile_window_days):
        d = first_day + timedelta(days=offset)
        d_key = d.strftime("%Y-%m-%d")
        for blk_name, cnt in _expected_quarters_for_day(d, cfg, tz).items():
            expected_per_day_block[(d_key, blk_name)] = cnt

    rows = storage.get_telemetry_range(
        local_start.astimezone(timezone.utc),
        local_end.astimezone(timezone.utc),
    )
    has_modbus = storage.has_any_modbus_telemetry()

    grouped: dict[tuple[str, str], list[float]] = defaultdict(list)
    grouped_cov: dict[tuple[str, str], list[float]] = defaultdict(list)
    grouped_hour: dict[tuple[str, int], list[float]] = defaultdict(list)
    grouped_hour_cov: dict[tuple[str, int], list[float]] = defaultdict(list)
    away_quiet_samples: list[tuple[float, float]] = []  # (p_house, recency_weight)
    cov_cap = (
        float(max_discharge_w)
        if (max_discharge_w is not None and math.isfinite(max_discharge_w) and max_discharge_w > 0.0)
        else None
    )
    half_life = max(0.5, float(cfg.load_profile_recency_half_life_days))
    for row in rows:
        if row.get("ev_charging"):
            continue
        if (row.get("home_state") or "home") == "away":
            continue
        grid_w = _finite_float(row.get("grid_avg_w"))
        if grid_w is None:
            continue

        slot_dt = _parse_iso(row.get("slot_start"))
        if slot_dt is None:
            continue
        dt_local = slot_dt.astimezone(tz)

        raw_batt = row.get("batt_ac_avg_w")
        if raw_batt is None:
            if has_modbus:
                continue
            batt_w = 0.0
        else:
            batt_f = _finite_float(raw_batt)
            if batt_f is None:
                continue
            batt_w = batt_f

        raw_pv_actual = row.get("pv_actual_w")
        raw_pv_fc = row.get("pv_forecast_raw_w")
        pv_active = False
        if raw_pv_actual is not None:
            pv_act_f = _finite_float(raw_pv_actual)
            if pv_act_f is None:
                continue
            pv_active = pv_act_f > 100.0
            p_house = grid_w + pv_act_f - batt_w
        else:
            if raw_pv_fc is not None:
                pv_fc_f = _finite_float(raw_pv_fc)
                if pv_fc_f is None or pv_fc_f >= 20.0:
                    continue
            elif (
                is_daylight_utc(slot_dt, latitude=latitude, longitude=longitude)
                or is_daylight_utc(slot_dt + timedelta(minutes=30), latitude=latitude, longitude=longitude)
                or is_daylight_utc(slot_dt - timedelta(minutes=30), latitude=latitude, longitude=longitude)
            ):
                # Fail-closed during astronomical daylight and ±30m civil twilight when both pv_actual and pv_forecast are missing.
                continue
            p_house = grid_w - batt_w

        # Avoid per-quarter truncation bias during variable clouds/PV lag: allow mild negative
        # per-quarter timing noise (down to -300 W) when live PV > 100 W so symmetric lag errors
        # cancel out across the multi-hour daily block mean, while still enforcing >= 50 W on
        # dark quarters and on the final daily block mean.
        min_quarter_w = -300.0 if pv_active else 50.0
        if not math.isfinite(p_house) or p_house < min_quarter_w:
            continue
        if raw_batt is None and p_house > cfg.cold_start_max_house_w:
            continue

        day_key = dt_local.strftime("%Y-%m-%d")
        blk = cfg.block_for_hour(dt_local.hour)
        p_cov = min(p_house, cov_cap) if cov_cap is not None else p_house
        grouped[(day_key, blk.name)].append(p_house)
        grouped_cov[(day_key, blk.name)].append(p_cov)
        grouped_hour[(day_key, dt_local.hour)].append(p_house)
        grouped_hour_cov[(day_key, dt_local.hour)].append(p_cov)
        if cfg.away_quiet_start_hour <= dt_local.hour < cfg.away_quiet_end_hour and p_house >= 50.0:
            age_d = max(1, (local_today - dt_local.date()).days)
            away_quiet_samples.append((p_house, 0.5 ** ((age_d - 1) / half_life)))

    daily_means: dict[str, list[tuple[float, float]]] = defaultdict(list)  # blk_name -> [(mean_w, recency_weight)]
    daily_means_cov: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for (day_key, blk_name), vals in grouped.items():
        expected_q = expected_per_day_block.get((day_key, blk_name), 0)
        if expected_q > 0 and (len(vals) / expected_q) >= cfg.load_profile_min_day_coverage:
            day_mean = float(np.mean(vals))
            if not math.isfinite(day_mean) or day_mean < 50.0:
                continue
            d_obj = date.fromisoformat(day_key)
            age_days = max(1, (local_today - d_obj).days)
            recency_weight = 0.5 ** ((age_days - 1) / half_life)
            daily_means[blk_name].append((day_mean, recency_weight))
            cov_vals = grouped_cov.get((day_key, blk_name), vals)
            cov_mean = float(np.mean(cov_vals))
            if math.isfinite(cov_mean) and cov_mean >= 50.0:
                daily_means_cov[blk_name].append((cov_mean, recency_weight))

    def _compute_weighted_trimean_and_quantiles(
        samples: list[tuple[float, float]],
        lo: float,
        hi: float,
    ) -> tuple[float, dict[str, float]]:
        vals_only = [s[0] for s in samples]
        weights_only = [s[1] for s in samples]
        p25 = round(_clamp(_weighted_quantile(vals_only, weights_only, 0.25), lo, hi), 1)
        p50 = round(_clamp(_weighted_quantile(vals_only, weights_only, 0.50), lo, hi), 1)
        p75 = round(_clamp(_weighted_quantile(vals_only, weights_only, 0.75), lo, hi), 1)
        # Tukey trimean blends P25/P50/P75 (0.25*P25 + 0.50*P50 + 0.25*P75): outlier-resistant & skew-aware
        eff = round(_clamp(0.25 * p25 + 0.50 * p50 + 0.25 * p75, lo, hi), 1)
        return eff, {"p25": p25, "p50": p50, "p75": p75}

    prev_profile = storage.load_load_profile(cfg)
    prev_quantiles = storage.load_load_profile_quantiles(cfg, prev_profile)
    prev_calibrated = storage.load_calibrated_block_names()

    night_blk = cfg.night_block
    night_means = daily_means.get(night_blk.name, [])
    if len(night_means) >= cfg.load_profile_min_days:
        night_val, _ = _compute_weighted_trimean_and_quantiles(night_means, night_blk.min_w, night_blk.max_w)
        night_calibrated = True
    elif night_blk.name in prev_calibrated:
        prev_night_raw = _finite_float(prev_profile.get(night_blk.name))
        prev_night = prev_night_raw if prev_night_raw is not None else float(night_blk.default_w)
        night_val = round(_clamp(prev_night, night_blk.min_w, night_blk.max_w), 1)
        night_calibrated = True
        logger.warning(
            "Block %r had only %d/%d valid days; keeping previous calibrated value %.1f W",
            night_blk.name,
            len(night_means),
            cfg.load_profile_min_days,
            night_val,
        )
    else:
        existing_night = storage.get_state_row("base_load_w")
        existing_val = _finite_float(existing_night["value_num"]) if existing_night is not None else None
        if existing_val is not None:
            night_val = round(_clamp(existing_val, night_blk.min_w, night_blk.max_w), 1)
        else:
            night_val = round(float(night_blk.default_w), 1)
        # Keep night_calibrated=False on legacy base_load_w fallback so uncalibrated daytime/evening
        # blocks (e.g. evening_peak=600 W) retain their own defaults instead of collapsing to 400 W.
        night_calibrated = False

    profile: dict[str, float] = {}
    coverable_profile: dict[str, float] = {}
    quantiles_out: dict[str, dict[str, float]] = {}
    new_calibrated: set[str] = set(prev_calibrated)
    if night_calibrated:
        new_calibrated.add(night_blk.name)
    summary_parts: list[str] = []
    for blk in cfg.load_profile_blocks:
        means = daily_means.get(blk.name, [])
        cov_means = daily_means_cov.get(blk.name, [])
        if len(means) >= cfg.load_profile_min_days:
            val, q_dict = _compute_weighted_trimean_and_quantiles(means, blk.min_w, blk.max_w)
            cov_hi = min(blk.max_w, cov_cap) if cov_cap is not None else blk.max_w
            cov_lo = min(blk.min_w, cov_hi)
            cov_val, _ = (
                _compute_weighted_trimean_and_quantiles(cov_means, cov_lo, cov_hi)
                if len(cov_means) >= cfg.load_profile_min_days
                else (min(val, cov_hi), {})
            )
            new_calibrated.add(blk.name)
            src = f"p25/50/75={q_dict['p25']:.0f}/{q_dict['p50']:.0f}/{q_dict['p75']:.0f}({len(means)}d)"
        elif blk.name in prev_calibrated:
            # Prefer previously calibrated value for this exact block (e.g. EV-heavy week in evening_peak!)
            prev_blk_raw = _finite_float(prev_profile.get(blk.name))
            prev_blk = prev_blk_raw if prev_blk_raw is not None else float(blk.default_w)
            val = round(_clamp(prev_blk, blk.min_w, blk.max_w), 1)
            cov_val = round(min(val, cov_cap) if cov_cap is not None else val, 1)
            q_dict = prev_quantiles.get(blk.name, {"p25": val, "p50": val, "p75": val})
            logger.warning(
                "Block %r had only %d/%d valid days; preserving previous calibrated value %.1f W",
                blk.name,
                len(means),
                cfg.load_profile_min_days,
                val,
            )
            src = f"prev({len(means)}d)"
        elif blk.name == night_blk.name:
            val = night_val
            cov_val = round(min(val, cov_cap) if cov_cap is not None else val, 1)
            q_dict = {"p25": val, "p50": val, "p75": val}
            src = f"default({len(means)}d)"
        else:
            # H5: Uncalibrated daytime/evening blocks retain their configured default_w
            # (e.g. evening_peak=600 W) instead of collapsing to night_val when PV data is absent.
            val = round(float(blk.default_w), 1)
            cov_val = round(min(val, cov_cap) if cov_cap is not None else val, 1)
            q_dict = {"p25": val, "p50": val, "p75": val}
            src = f"default({len(means)}d)"
        profile[blk.name] = val
        coverable_profile[blk.name] = round(min(val, cov_val), 1)
        quantiles_out[blk.name] = q_dict
        summary_parts.append(f"{blk.name}={val:.0f}W[{src}]")

    # Load Profile 2.0: 24-hour smoothed growth model (>= hourly_profile_min_days, default 7d)
    # with automatic weekday/weekend split once >= 4 weekdays and >= 2 weekend days exist.
    hour_samples_all: dict[int, list[tuple[float, float]]] = defaultdict(list)
    hour_samples_wd: dict[int, list[tuple[float, float]]] = defaultdict(list)
    hour_samples_we: dict[int, list[tuple[float, float]]] = defaultdict(list)
    hour_cov_all: dict[int, list[tuple[float, float]]] = defaultdict(list)
    hour_cov_wd: dict[int, list[tuple[float, float]]] = defaultdict(list)
    hour_cov_we: dict[int, list[tuple[float, float]]] = defaultdict(list)
    valid_days_all: set[str] = set()
    valid_days_wd: set[str] = set()
    valid_days_we: set[str] = set()

    for (day_key, hr), vals in grouped_hour.items():
        if len(vals) < 2:  # require at least 2 quarters (30m) in that hour
            continue
        h_mean = float(np.mean(vals))
        if not math.isfinite(h_mean) or h_mean < 50.0:
            continue
        d_obj = date.fromisoformat(day_key)
        age_days = max(1, (local_today - d_obj).days)
        w = 0.5 ** ((age_days - 1) / half_life)
        cov_vals = grouped_hour_cov.get((day_key, hr), vals)
        h_cov = float(np.mean(cov_vals))
        if not math.isfinite(h_cov) or h_cov < 50.0:
            h_cov = h_mean

        hour_samples_all[hr].append((h_mean, w))
        hour_cov_all[hr].append((h_cov, w))
        valid_days_all.add(day_key)
        if d_obj.weekday() >= 5:
            hour_samples_we[hr].append((h_mean, w))
            hour_cov_we[hr].append((h_cov, w))
            valid_days_we.add(day_key)
        else:
            hour_samples_wd[hr].append((h_mean, w))
            hour_cov_wd[hr].append((h_cov, w))
            valid_days_wd.add(day_key)

    def _build_smoothed_24h(
        bucket_map: dict[int, list[tuple[float, float]]],
        fallback_by_hour: list[float],
        min_samples: int,
        blend_w: float,
        side_w: float = 0.20,
        cap_w: float | None = None,
    ) -> list[float]:
        raw_24: list[float] = []
        for h in range(24):
            blk = cfg.block_for_hour(h)
            hi = min(blk.max_w, cap_w) if cap_w is not None else blk.max_w
            lo = min(blk.min_w, hi)
            s_list = bucket_map.get(h, [])
            if len(s_list) >= min_samples:
                est, _ = _compute_weighted_trimean_and_quantiles(s_list, lo, hi)
                raw_24.append(blend_w * est + (1.0 - blend_w) * fallback_by_hour[h])
            else:
                raw_24.append(fallback_by_hour[h])
        # Circular smoothing kernel sharpens from [0.20, 0.60, 0.20] (7d) to [0.10, 0.80, 0.10] (>=14d)
        center_w = 1.0 - 2.0 * side_w
        smoothed: list[float] = []
        for h in range(24):
            blk = cfg.block_for_hour(h)
            hi = min(blk.max_w, cap_w) if cap_w is not None else blk.max_w
            lo = min(blk.min_w, hi)
            val_h = side_w * raw_24[(h - 1) % 24] + center_w * raw_24[h] + side_w * raw_24[(h + 1) % 24]
            smoothed.append(round(_clamp(val_h, lo, hi), 1))
        return smoothed

    hourly_profile_out: dict[str, list[float]] | None = None
    hourly_coverable_out: dict[str, list[float]] | None = None
    if len(valid_days_all) >= cfg.hourly_profile_min_days:
        blk_prior = [profile[cfg.block_for_hour(h).name] for h in range(24)]
        cov_prior = [coverable_profile[cfg.block_for_hour(h).name] for h in range(24)]
        blend_w = _clamp((len(valid_days_all) - cfg.hourly_profile_min_days + 1) / 7.0, 0.25, 1.0)
        side_w = _clamp(0.20 - 0.10 * ((len(valid_days_all) - cfg.hourly_profile_min_days) / 7.0), 0.10, 0.20)
        min_wd = min(cfg.hourly_profile_min_days, max(2, cfg.weekday_weekend_min_weekdays - 1))
        min_we = max(2, cfg.weekday_weekend_min_weekend_days)
        all_24 = _build_smoothed_24h(hour_samples_all, blk_prior, min_samples=min_wd, blend_w=blend_w, side_w=side_w)
        all_cov_24 = [
            round(min(all_24[h], c), 1)
            for h, c in enumerate(
                _build_smoothed_24h(
                    hour_cov_all, cov_prior, min_samples=min_wd, blend_w=blend_w, side_w=side_w, cap_w=cov_cap
                )
            )
        ]
        hourly_profile_out = {"all": all_24}
        hourly_coverable_out = {"all": all_cov_24}
        if (
            len(valid_days_wd) >= cfg.weekday_weekend_min_weekdays
            and len(valid_days_we) >= cfg.weekday_weekend_min_weekend_days
        ):
            wd_24 = _build_smoothed_24h(hour_samples_wd, all_24, min_samples=min_wd, blend_w=blend_w, side_w=side_w)
            we_24 = _build_smoothed_24h(hour_samples_we, all_24, min_samples=min_we, blend_w=blend_w, side_w=side_w)
            hourly_profile_out["weekday"] = wd_24
            hourly_profile_out["weekend"] = we_24
            hourly_coverable_out["weekday"] = [
                round(min(wd_24[h], c), 1)
                for h, c in enumerate(
                    _build_smoothed_24h(
                        hour_cov_wd, all_cov_24, min_samples=min_wd, blend_w=blend_w, side_w=side_w, cap_w=cov_cap
                    )
                )
            ]
            hourly_coverable_out["weekend"] = [
                round(min(we_24[h], c), 1)
                for h, c in enumerate(
                    _build_smoothed_24h(
                        hour_cov_we, all_cov_24, min_samples=min_we, blend_w=blend_w, side_w=side_w, cap_w=cov_cap
                    )
                )
            ]

    # Pure away floor: recency-weighted P25 of quiet night window (default 04:00-07:00)
    away_base_w: float | None = None
    q_per_night = max(1, (cfg.away_quiet_end_hour - cfg.away_quiet_start_hour) * 4)
    min_away_samples = max(8, int(round(0.75 * cfg.load_profile_min_days * q_per_night)))
    if len(away_quiet_samples) >= min_away_samples:
        q_vals = [s[0] for s in away_quiet_samples]
        q_weights = [s[1] for s in away_quiet_samples]
        away_raw = _weighted_quantile(q_vals, q_weights, 0.25)
        away_base_w = round(_clamp(away_raw, night_blk.min_w, night_blk.max_w), 1)

    # Keep only calibrated names that still exist in current config blocks; persist atomically
    valid_names = {b.name for b in cfg.load_profile_blocks}
    storage.save_load_profile(
        profile,
        quantiles=quantiles_out,
        calibrated_blocks=sorted(new_calibrated & valid_names),
        base_load_w=profile[night_blk.name] if night_calibrated else None,
        coverable_profile=coverable_profile,
        hourly_profile=hourly_profile_out,
        hourly_coverable_profile=hourly_coverable_out,
        away_base_load_w=away_base_w,
        now_utc=ts_now,
    )

    logger.info(
        "Calibrated load_profile_w (recency-weighted P25/P50/P75): %s (hourly=%s, away=%.0fW)",
        ", ".join(summary_parts),
        "active" if hourly_profile_out else f"wait({len(valid_days_all)}/{cfg.hourly_profile_min_days}d)",
        away_base_w if away_base_w is not None else profile[night_blk.name],
    )
    return profile


def calibrate_base_load_w(
    storage: Storage,
    cfg: CalibrationConfig,
    *,
    tz_name: str = "Europe/Amsterdam",
    now_utc: datetime | None = None,
) -> float:
    """Calibrate 5-block `load_profile_w` and return the `night` block value (`base_load_w`)."""
    profile = calibrate_load_profile_w(storage, cfg, tz_name=tz_name, now_utc=now_utc)
    return profile[cfg.night_block.name]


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
    `pv_pred_kwh` and `pv_actual_kwh` are the full-day totals, while `pv_error_kwh` is
    computed over **paired** slots (`paired_actual_kwh - paired_raw_kwh * old_factor`) so
    missing `pv_actual_w` rows never bias the error downward.
    Requires both >= 60% full-day forecast slot coverage (DST-exact) and >= `pv_factor_min_coverage`
    (80%) daylight `pv_actual_w` coverage. Uses alpha=0.10 and clamps to [0.50, 1.30].
    """
    tz = ZoneInfo(tz_name)
    year, month, day = (int(part) for part in day_str.split("-"))
    local_day = date(year, month, day)
    local_start = datetime(year, month, day, 0, 0, 0, tzinfo=tz)
    local_end = local_start + timedelta(days=1)
    expected_day_slots = sum(_expected_quarters_for_day(local_day, cfg, tz).values())

    rows = storage.get_telemetry_range(
        local_start.astimezone(timezone.utc),
        local_end.astimezone(timezone.utc),
    )

    old_factor_raw = _finite_float(storage.get_state_num("pv_factor", cfg.pv_factor_default))
    old_factor = (
        _clamp(old_factor_raw, cfg.pv_factor_min, cfg.pv_factor_max)
        if old_factor_raw is not None
        else cfg.pv_factor_default
    )
    raw_kwh = 0.0
    actual_kwh = 0.0
    paired_raw_kwh = 0.0
    paired_actual_kwh = 0.0
    forecast_slots = 0
    daylight_slots = 0
    covered_daylight_slots = 0

    for row in rows:
        raw_f = _finite_float(row.get("pv_forecast_raw_w"))
        act_f = _finite_float(row.get("pv_actual_w"))
        if raw_f is not None:
            forecast_slots += 1
            raw_clamped = max(0.0, raw_f)
            raw_kwh += raw_clamped * 0.25 / 1000.0
            if raw_clamped > 20.0:
                daylight_slots += 1
                if act_f is not None:
                    covered_daylight_slots += 1
        if act_f is not None:
            actual_kwh += max(0.0, act_f) * 0.25 / 1000.0
        if raw_f is not None and act_f is not None:
            paired_raw_kwh += max(0.0, raw_f) * 0.25 / 1000.0
            paired_actual_kwh += max(0.0, act_f) * 0.25 / 1000.0

    pv_pred_kwh = round(raw_kwh * old_factor, 3)
    pv_actual_kwh = round(actual_kwh, 3)
    pv_error_kwh = round(paired_actual_kwh - paired_raw_kwh * old_factor, 3)

    day_forecast_coverage = (forecast_slots / expected_day_slots) if expected_day_slots > 0 else 0.0
    if day_forecast_coverage < cfg.load_profile_min_day_coverage:
        logger.warning(
            "Skipping pv_factor update for %s (partial-day forecast coverage %.0f%% < %.0f%%; %d/%d slots)",
            day_str,
            day_forecast_coverage * 100.0,
            cfg.load_profile_min_day_coverage * 100.0,
            forecast_slots,
            expected_day_slots,
        )
        return old_factor, pv_pred_kwh, pv_actual_kwh, pv_error_kwh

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
    standby_loss_w: float = 0.0,
    idle_hours: float = 0.0,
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
    old_rte_raw = _finite_float(snap.measured_rte)
    old_rte = (
        _clamp(old_rte_raw, cal_cfg.rte_min, cal_cfg.rte_max)
        if old_rte_raw is not None
        else cal_cfg.rte_default
    )

    soc_f = _finite_float(current_soc_pct)
    chg_f = _finite_float(current_chg_kwh)
    dis_f = _finite_float(current_dis_kwh)
    ac_f = _finite_float(ac_power_w) if ac_power_w is not None else None
    if soc_f is None or chg_f is None or dis_f is None or (ac_power_w is not None and ac_f is None):
        logger.warning(
            "Skipping measured_rte update due to non-finite telemetry (soc=%r, chg=%r, dis=%r, ac=%r)",
            current_soc_pct,
            current_chg_kwh,
            current_dis_kwh,
            ac_power_w,
        )
        return old_rte, False

    # `force_post_balance` bypasses only the |AC| <= idle threshold check, NEVER `soc_is_clean`.
    # `ac_power_w is None` is NOT treated as calm (fail-closed).
    anchor_ready = soc_is_clean and (
        force_post_balance or (ac_f is not None and abs(ac_f) <= cal_cfg.battery_idle_threshold_w)
    )
    if not anchor_ready:
        return old_rte, False

    def _anchor_items() -> list[tuple[str, float | None, str | None]]:
        return [
            ("rte_anchor_ts", None, ts_now.strftime("%Y-%m-%dT%H:%M:%SZ")),
            ("rte_anchor_soc", soc_f, None),
            ("rte_anchor_chg_kwh", chg_f, None),
            ("rte_anchor_dis_kwh", dis_f, None),
        ]

    def _set_anchor() -> None:
        storage.set_states_atomic(_anchor_items(), now_utc=ts_now)

    anchor_soc = _finite_float(snap.rte_anchor_soc)
    anchor_chg = _finite_float(snap.rte_anchor_chg_kwh)
    anchor_dis = _finite_float(snap.rte_anchor_dis_kwh)
    if (
        snap.rte_anchor_ts is None
        or anchor_soc is None
        or anchor_chg is None
        or anchor_dis is None
    ):
        _set_anchor()
        logger.info(
            "Initialized RTE anchor (soc=%.1f%%, chg=%.2f kWh, dis=%.2f kWh)",
            soc_f,
            chg_f,
            dis_f,
        )
        return old_rte, False

    delta_chg = chg_f - anchor_chg
    delta_dis = dis_f - anchor_dis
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
    min_chg = max(float(cal_cfg.rte_min_charged_kwh), 1e-6)
    if elapsed > timedelta(days=cal_cfg.rte_max_days):
        logger.info(
            "RTE anchor window exceeded rte_max_days (%d d; dChg=%.2f kWh); re-anchoring so "
            "long-term standby self-discharge does not bias marginal measured_rte",
            cal_cfg.rte_max_days,
            delta_chg,
        )
        _set_anchor()
        return old_rte, False
    if elapsed < timedelta(days=cal_cfg.rte_min_days) or delta_chg < min_chg or delta_chg <= 0.0:
        return old_rte, False

    delta_soc_kwh = batt_cfg.delta_soc_to_usable_kwh(soc_f - anchor_soc)
    standby_kwh = (
        max(0.0, float(standby_loss_w)) * max(0.0, float(idle_hours)) / 1000.0
        if (math.isfinite(standby_loss_w) and math.isfinite(idle_hours))
        else 0.0
    )
    raw_rte = (delta_dis + delta_soc_kwh + standby_kwh) / delta_chg
    if not math.isfinite(raw_rte) or raw_rte < 0.50 or raw_rte > 1.00:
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

    # Persist `measured_rte` together with the new anchor in a single atomic transaction
    storage.set_states_atomic(
        [("measured_rte", new_rte, None), *_anchor_items()],
        now_utc=ts_now,
    )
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
    modbus_writes: int = 0,
    modbus_eeprom_writes: int = 0,
    modbus_shadow_writes: int = 0,
    modbus_errors: int = 0,
    bms_glitches: int = 0,
    p1_stale_seconds: int = 0,
    tz_name: str = "Europe/Amsterdam",
) -> DailySummary:
    """Build and persist one mirror row in `daily_summary` for local calendar day `day_str`.

    Counts `mode_switches` from `actual_mode or planned_mode` (so Shadow Mode or unapplied
    quarters still mirror transitions) and records the current `CalibrationSnapshot` as of
    the `03:15` daily calibration run.
    """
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
    safe_pred = _finite_float(pv_pred_kwh) or 0.0
    safe_actual = _finite_float(pv_actual_kwh) or 0.0
    safe_error = _finite_float(pv_error_kwh) or 0.0
    safe_uptime = _finite_float(modbus_uptime_pct)
    if safe_uptime is None:
        safe_uptime = 100.0
    summary = DailySummary(
        day=day_str,
        base_load_w=snap.base_load_w,
        pv_factor=snap.pv_factor,
        measured_rte=snap.measured_rte,
        charged_kwh=charged_kwh,
        discharged_kwh=discharged_kwh,
        savings_eur=savings_eur,
        pv_pred_kwh=round(safe_pred, 3),
        pv_actual_kwh=round(safe_actual, 3),
        pv_error_kwh=round(safe_error, 3),
        mode_switches=mode_switches,
        modbus_uptime_pct=round(_clamp(safe_uptime, 0.0, 100.0), 1),
        balanced_full=balanced_full,
        modbus_writes=max(0, int(modbus_writes)),
        modbus_eeprom_writes=max(0, int(modbus_eeprom_writes)),
        modbus_shadow_writes=max(0, int(modbus_shadow_writes)),
        modbus_errors=max(0, int(modbus_errors)),
        bms_glitches=max(0, int(bms_glitches)),
        p1_stale_seconds=max(0, int(p1_stale_seconds)),
    )
    storage.upsert_daily_summary(summary)
    return summary


# ---------------------------------------------------------------------------
# 4-Plane NNLS PV Growth Model (East 35°, South 35°, West 35°, Flat 0°)
# ---------------------------------------------------------------------------
_PV_PLANE_NAMES = ("east", "south", "west", "flat")


def _seed_prior_weights_kwp(
    pv_planes: list[Any] | None,
    pv_factor: float,
) -> tuple[float, float, float, float]:
    """Project configured `solar.planes` onto the 4 canonical orientations as a ridge prior (kWp)."""
    w_e = w_s = w_w = w_f = 0.0
    for plane in pv_planes or ():
        kwp = max(0.0, float(getattr(plane, "kwp", 0.0))) * max(0.1, pv_factor)
        tilt = float(getattr(plane, "tilt", 35.0))
        az = float(getattr(plane, "azimuth", 0.0))  # Open-Meteo: 0=South, -90=East, +90=West
        if kwp <= 0.0:
            continue
        if tilt <= 10.0:
            w_f += kwp
        elif az <= -45.0:
            w_e += kwp
        elif az >= 45.0:
            w_w += kwp
        else:
            w_s += kwp
    return (round(w_e, 4), round(w_s, 4), round(w_w, 4), round(w_f, 4))


def predict_pv_multiplane_w(
    raw_w: float,
    *,
    ts_utc: datetime,
    dni_w_m2: float | None,
    dhi_w_m2: float | None,
    pv_factor: float,
    mp_state: dict[str, Any] | None,
    enabled: bool = False,
    latitude: float = 52.10,
    longitude: float = 5.10,
) -> float:
    """Predict PV generation (W) blending single-factor `raw_w * pv_factor` with the 4-plane NNLS model.

    Always falls back cleanly to `max(0.0, raw_w * pv_factor)` when disabled, in `fallback` mode,
    or when `dni_w_m2`/`dhi_w_m2` are absent.
    """
    base_w = max(0.0, float(raw_w) * float(pv_factor)) if math.isfinite(raw_w) else 0.0
    if not enabled or not isinstance(mp_state, dict):
        return base_w
    blend = _finite_float(mp_state.get("blend_weight"))
    weights = mp_state.get("weights_kwp")
    if blend is None or blend <= 0.0 or not isinstance(weights, dict):
        return base_w
    if dni_w_m2 is None or dhi_w_m2 is None:
        return base_w

    from venuspilot.adapters.solar.open_meteo.provider import compute_virtual_plane_irradiances

    g_e, g_s, g_w, g_f = compute_virtual_plane_irradiances(
        ts_utc, dni_w_m2, dhi_w_m2, latitude=latitude, longitude=longitude
    )
    mp_w = (
        max(0.0, float(weights.get("east", 0.0))) * g_e
        + max(0.0, float(weights.get("south", 0.0))) * g_s
        + max(0.0, float(weights.get("west", 0.0))) * g_w
        + max(0.0, float(weights.get("flat", 0.0))) * g_f
    )
    b = _clamp(blend, 0.0, 1.0)
    return max(0.0, (1.0 - b) * base_w + b * mp_w)


def calibrate_pv_multiplane(
    storage: Storage,
    cfg: CalibrationConfig,
    *,
    latitude: float = 52.10,
    longitude: float = 5.10,
    tz_name: str = "Europe/Amsterdam",
    pv_planes: list[Any] | None = None,
    window_days: int = 90,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Fit 4-plane NNLS PV weights (East/South/West 35°, Flat 0°) with winter collinearity guards & EMA damping.

    Always persists status (`fallback` | `blending` | `active`), sample counts, condition number,
    and shadow MAE vs. single `pv_factor` so users can inspect convergence safely in Shadow Mode.
    """
    import numpy as np
    from scipy.optimize import nnls

    from venuspilot.adapters.solar.open_meteo.provider import compute_virtual_plane_irradiances

    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    rows = storage.get_telemetry_range(ts_now - timedelta(days=max(7, window_days)), ts_now)
    prev_state = storage.load_pv_multiplane_state() or {}
    pv_factor = storage.get_state_num("pv_factor", cfg.pv_factor_default)

    x_rows: list[tuple[float, float, float, float]] = []
    y_kw: list[float] = []
    base_pred_w: list[float] = []
    direct_indices: list[int] = []
    morning_direct = 0
    afternoon_direct = 0

    for row in rows:
        pv_act = _finite_float(row.get("pv_actual_w"))
        dni = _finite_float(row.get("dni_w_m2"))
        dhi = _finite_float(row.get("dhi_w_m2"))
        if pv_act is None or dni is None or dhi is None:
            continue
        if pv_act < 0.0 or (dni + dhi) < 25.0:
            continue
        dt_utc = _parse_iso(row.get("slot_start"))
        if dt_utc is None:
            continue
        g_e, g_s, g_w, g_f = compute_virtual_plane_irradiances(
            dt_utc, dni, dhi, latitude=latitude, longitude=longitude
        )
        idx = len(y_kw)
        x_rows.append((g_e / 1000.0, g_s / 1000.0, g_w / 1000.0, g_f / 1000.0))
        y_kw.append(pv_act / 1000.0)
        pv_raw = _finite_float(row.get("pv_forecast_raw_w"))
        base_pred_w.append(max(0.0, pv_raw * pv_factor) if pv_raw is not None else 0.0)
        if dni >= 150.0:
            direct_indices.append(idx)
            # Physical solar-noon split (East plane >= West plane => solar azimuth <= 180°, independent of DST/clock)
            if g_e >= g_w:
                morning_direct += 1
            else:
                afternoon_direct += 1

    n_samples = len(y_kw)
    n_direct = len(direct_indices)

    # Prior weights: previous persisted EMA weights if active/blending, else seeded from solar.planes
    prev_w_dict = prev_state.get("weights_kwp") if isinstance(prev_state.get("weights_kwp"), dict) else None
    if prev_w_dict and prev_state.get("status") in {"blending", "active"}:
        prior_vec = np.array(
            [max(0.0, float(prev_w_dict.get(k, 0.0))) for k in _PV_PLANE_NAMES], dtype=float
        )
    else:
        prior_vec = np.array(_seed_prior_weights_kwp(pv_planes, pv_factor), dtype=float)

    cond_num: float | None = None
    fit_vec = prior_vec.copy()
    shadow_mae_w: float | None = None
    single_mae_w: float | None = None

    if n_samples >= 4:
        x_mat = np.asarray(x_rows, dtype=float)
        y_vec = np.asarray(y_kw, dtype=float)
        if n_direct >= 4:
            x_dir = x_mat[direct_indices]
            try:
                c_val = float(np.linalg.cond(x_dir))
                cond_num = round(c_val, 2) if math.isfinite(c_val) else None
            except np.linalg.LinAlgError:
                cond_num = None

        ridge_sqrt = math.sqrt(max(0.0, float(cfg.pv_multiplane_ridge_alpha)))
        if ridge_sqrt > 0.0:
            x_aug = np.vstack([x_mat, ridge_sqrt * np.eye(4, dtype=float)])
            y_aug = np.concatenate([y_vec, ridge_sqrt * prior_vec])
        else:
            x_aug = x_mat
            y_aug = y_vec

        w_raw, _ = nnls(x_aug, y_aug)
        total_cfg_kwp = sum(max(0.0, float(getattr(p, "kwp", 0.0))) for p in (pv_planes or []))
        max_plane_kwp = max(10.0, 2.5 * total_cfg_kwp) if total_cfg_kwp > 0.0 else 50.0
        fit_vec = np.clip(w_raw, 0.0, max_plane_kwp)
        pred_mp_w = (x_mat @ fit_vec) * 1000.0
        act_w = y_vec * 1000.0
        shadow_mae_w = round(float(np.mean(np.abs(act_w - pred_mp_w))), 1)
        single_mae_w = round(float(np.mean(np.abs(act_w - np.asarray(base_pred_w, dtype=float)))), 1)

    gate_ok = (
        n_samples >= cfg.pv_multiplane_min_samples
        and n_direct >= cfg.pv_multiplane_min_direct_samples
        and morning_direct >= cfg.pv_multiplane_min_morning_samples
        and afternoon_direct >= cfg.pv_multiplane_min_afternoon_samples
        and cond_num is not None
        and cond_num <= cfg.pv_multiplane_max_cond
    )

    if gate_ok:
        if prev_w_dict and prev_state.get("status") in {"blending", "active"}:
            ema = cfg.pv_multiplane_ema_alpha
            final_vec = (1.0 - ema) * prior_vec + ema * fit_vec
        else:
            final_vec = fit_vec
        span = max(1, cfg.pv_multiplane_blend_full_samples - cfg.pv_multiplane_min_samples)
        frac = (n_samples - cfg.pv_multiplane_min_samples) / span
        blend_weight = round(_clamp(0.10 + 0.90 * frac, 0.10, 1.0), 3)
        status = "active" if blend_weight >= 1.0 else "blending"
    elif prev_w_dict and prev_state.get("status") in {"blending", "active"}:
        # Preserve persisted weights across gray winter weeks & 90-day telemetry retention
        final_vec = prior_vec
        blend_weight = float(prev_state.get("blend_weight", 0.0))
        status = str(prev_state.get("status", "fallback"))
    else:
        final_vec = fit_vec
        blend_weight = 0.0
        status = "fallback"

    state: dict[str, Any] = {
        "enabled": bool(cfg.pv_multiplane_enabled),
        "status": status,
        "blend_weight": round(blend_weight, 3),
        "weights_kwp": {name: round(float(final_vec[i]), 3) for i, name in enumerate(_PV_PLANE_NAMES)},
        "samples": n_samples,
        "direct_samples": n_direct,
        "morning_direct_samples": morning_direct,
        "afternoon_direct_samples": afternoon_direct,
        "condition_number": cond_num,
        "shadow_mae_w": shadow_mae_w,
        "single_factor_mae_w": single_mae_w,
        "updated_at": ts_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    storage.save_pv_multiplane_state(state, now_utc=ts_now)
    logger.info(
        "PV multi-plane calibration: status=%s blend=%.2f samples=%d (direct=%d, am=%d, pm=%d, cond=%s) "
        "weights=%s shadow_mae=%sW vs single=%sW",
        status,
        blend_weight,
        n_samples,
        n_direct,
        morning_direct,
        afternoon_direct,
        cond_num,
        state["weights_kwp"],
        shadow_mae_w,
        single_mae_w,
        extra={"event": "calibration"},
    )
    return state


# ---------------------------------------------------------------------------
# Battery Calibration 2.0: usable_capacity_kwh, standby_loss_w & BMS drift
# ---------------------------------------------------------------------------
def calibrate_usable_capacity_kwh(
    storage: Storage,
    cal_cfg: CalibrationConfig,
    batt_cfg: BatteryConfig,
    *,
    now_utc: datetime | None = None,
) -> tuple[float | None, bool]:
    """Self-calibrate AC-dischargeable `usable_capacity_kwh` from deep monotonic discharge swings.

    Scans `telemetry_15m` strictly after `usable_capacity_last_ts` (or last 14 days) for contiguous
    non-charging discharge runs (`batt_ac_avg_w <= 50 W`) with `soc_start - soc_end >= min_soc_swing_pct`
    (default 45%). Prefers hardware `dis_kwh_counter` delta when available, falling back to integrated
    `-batt_ac_avg_w * 0.25 / 1000`. Updates a damped EWMA (`alpha=0.10`) clamped to safe bounds so each
    swing is processed at most once.
    """
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    last_ts = _parse_iso(storage.get_state_text("usable_capacity_last_ts"))
    start_utc = last_ts + timedelta(minutes=15) if last_ts is not None else (ts_now - timedelta(days=14))
    rows = storage.get_telemetry_range(start_utc, ts_now)

    prev_usable = storage._load_optional_num("measured_usable_kwh")
    base_usable = prev_usable if prev_usable is not None else float(batt_cfg.usable_capacity_kwh)
    lo_clamp = round(max(0.5, cal_cfg.usable_capacity_min_ratio * batt_cfg.usable_capacity_kwh), 3)
    hi_clamp = round(min(batt_cfg.nominal_capacity_kwh, 1.15 * batt_cfg.usable_capacity_kwh), 3)
    if lo_clamp > hi_clamp:
        lo_clamp = hi_clamp

    min_swing = float(cal_cfg.usable_capacity_min_soc_swing_pct)
    soc_span = batt_cfg.soc_span_pct
    if soc_span <= 0.0:
        return prev_usable, False

    def _finalize_segment(seg: list[dict[str, Any]]) -> tuple[float | None, datetime | None]:
        if len(seg) < 2:
            return None, None
        s0 = _finite_float(seg[0].get("soc_start_pct"))
        s1 = _finite_float(seg[-1].get("soc_end_pct"))
        end_dt = _parse_iso(seg[-1].get("slot_start"))
        if s0 is None or s1 is None or end_dt is None:
            return None, None
        soc_drop = s0 - s1
        if soc_drop < min_swing:
            return None, None

        c0 = _finite_float(seg[0].get("dis_kwh_counter"))
        c1 = _finite_float(seg[-1].get("dis_kwh_counter"))
        first_dis_w = _finite_float(seg[0].get("batt_ac_avg_w")) or 0.0
        # Hardware counter is recorded at quarter end -> add first quarter's discharge if using counter delta
        if c0 is not None and c1 is not None and (c1 - c0) > 0.0:
            dis_kwh = (c1 - c0) + max(0.0, -first_dis_w) * 0.25 / 1000.0
        else:
            dis_kwh = sum(max(0.0, -(_finite_float(r.get("batt_ac_avg_w")) or 0.0)) * 0.25 / 1000.0 for r in seg)
        if dis_kwh <= 0.1:
            return None, None
        implied = dis_kwh / (soc_drop / soc_span)
        min_plausible = 0.85 * lo_clamp
        max_plausible = min(batt_cfg.nominal_capacity_kwh * 1.05, 1.15 * hi_clamp)
        if not math.isfinite(implied) or implied < min_plausible or implied > max_plausible:
            return None, None
        return implied, end_dt

    updated_val = base_usable
    any_updated = False
    latest_processed_dt: datetime | None = last_ts
    cur_seg: list[dict[str, Any]] = []
    prev_dt: datetime | None = None

    for row in rows:
        dt = _parse_iso(row.get("slot_start"))
        batt_w = _finite_float(row.get("batt_ac_avg_w"))
        s0 = _finite_float(row.get("soc_start_pct"))
        s1 = _finite_float(row.get("soc_end_pct"))
        valid_dis_row = (
            dt is not None
            and batt_w is not None
            and s0 is not None
            and s1 is not None
            and batt_w <= cal_cfg.battery_idle_threshold_w
        )
        contiguous = (
            prev_dt is not None
            and dt is not None
            and abs((dt - prev_dt).total_seconds() - 900.0) <= 60.0
        )
        if valid_dis_row and (not cur_seg or contiguous):
            cur_seg.append(row)
            prev_dt = dt
        else:
            implied, end_dt = _finalize_segment(cur_seg)
            if implied is not None and end_dt is not None:
                clamped_imp = _clamp(implied, lo_clamp, hi_clamp)
                updated_val = _clamp(
                    cal_cfg.usable_capacity_alpha * clamped_imp + (1.0 - cal_cfg.usable_capacity_alpha) * updated_val,
                    lo_clamp,
                    hi_clamp,
                )
                any_updated = True
                latest_processed_dt = end_dt
            cur_seg = [row] if valid_dis_row else []
            prev_dt = dt if valid_dis_row else None

    implied, end_dt = _finalize_segment(cur_seg)
    if implied is not None and end_dt is not None:
        clamped_imp = _clamp(implied, lo_clamp, hi_clamp)
        updated_val = _clamp(
            cal_cfg.usable_capacity_alpha * clamped_imp + (1.0 - cal_cfg.usable_capacity_alpha) * updated_val,
            lo_clamp,
            hi_clamp,
        )
        any_updated = True
        latest_processed_dt = end_dt

    if any_updated and latest_processed_dt is not None:
        rounded = round(updated_val, 3)
        storage.set_states_atomic(
            [
                ("measured_usable_kwh", rounded, None),
                ("usable_capacity_last_ts", None, latest_processed_dt.strftime("%Y-%m-%dT%H:%M:%SZ")),
            ],
            now_utc=ts_now,
        )
        logger.info(
            "Calibrated measured_usable_kwh=%.3f kWh (config=%.2f kWh, bounds=[%.2f, %.2f])",
            rounded,
            batt_cfg.usable_capacity_kwh,
            lo_clamp,
            hi_clamp,
            extra={"event": "calibration"},
        )
        return rounded, True
    return prev_usable, False


def calibrate_standby_loss_w(
    storage: Storage,
    cal_cfg: CalibrationConfig,
    batt_cfg: BatteryConfig,
    *,
    min_quarters: int = 8,
    now_utc: datetime | None = None,
) -> tuple[float | None, bool]:
    """Estimate battery-side standby drain (W) from quiet HOLD runs (>= min_quarters, |AC| <= 10 W)."""
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    last_ts = _parse_iso(storage.get_state_text("standby_loss_last_ts"))
    start_utc = last_ts + timedelta(minutes=15) if last_ts is not None else (ts_now - timedelta(days=7))
    rows = storage.get_telemetry_range(start_utc, ts_now)

    prev_loss = storage._load_optional_num("measured_standby_loss_w")
    cur_loss = prev_loss
    any_updated = False
    latest_dt: datetime | None = last_ts
    min_q = max(4, int(min_quarters))

    def _eval_hold_run(seg: list[dict[str, Any]]) -> tuple[float | None, datetime | None]:
        if len(seg) < min_q:
            return None, None
        s0 = _finite_float(seg[0].get("soc_start_pct"))
        s1 = _finite_float(seg[-1].get("soc_end_pct"))
        end_dt = _parse_iso(seg[-1].get("slot_start"))
        if s0 is None or s1 is None or end_dt is None:
            return None, None
        soc_drop = s0 - s1
        if soc_drop < 0.0:
            return None, None
        hours = len(seg) * 0.25
        loss_kwh = batt_cfg.delta_soc_to_usable_kwh(soc_drop)
        loss_w = (loss_kwh / hours) * 1000.0
        if not math.isfinite(loss_w) or loss_w > cal_cfg.standby_loss_max_w:
            return None, None
        return loss_w, end_dt

    cur_seg: list[dict[str, Any]] = []
    prev_dt: datetime | None = None
    for row in rows:
        dt = _parse_iso(row.get("slot_start"))
        batt_w = _finite_float(row.get("batt_ac_avg_w"))
        s0 = _finite_float(row.get("soc_start_pct"))
        s1 = _finite_float(row.get("soc_end_pct"))
        is_quiet = (
            dt is not None
            and batt_w is not None
            and s0 is not None
            and s1 is not None
            and abs(batt_w) <= 10.0
            and s0 > batt_cfg.min_soc_pct + 5.0
            and s1 < batt_cfg.max_soc_pct - 2.0
        )
        contiguous = (
            prev_dt is not None
            and dt is not None
            and abs((dt - prev_dt).total_seconds() - 900.0) <= 60.0
        )
        if is_quiet and (not cur_seg or contiguous):
            cur_seg.append(row)
            prev_dt = dt
        else:
            est_w, end_dt = _eval_hold_run(cur_seg)
            if est_w is not None and end_dt is not None:
                cur_loss = (
                    est_w
                    if cur_loss is None
                    else (cal_cfg.standby_loss_alpha * est_w + (1.0 - cal_cfg.standby_loss_alpha) * cur_loss)
                )
                any_updated = True
                latest_dt = end_dt
            cur_seg = [row] if is_quiet else []
            prev_dt = dt if is_quiet else None

    est_w, end_dt = _eval_hold_run(cur_seg)
    if est_w is not None and end_dt is not None:
        cur_loss = (
            est_w
            if cur_loss is None
            else (cal_cfg.standby_loss_alpha * est_w + (1.0 - cal_cfg.standby_loss_alpha) * cur_loss)
        )
        any_updated = True
        latest_dt = end_dt

    if any_updated and cur_loss is not None and latest_dt is not None:
        rounded = round(_clamp(cur_loss, 0.0, cal_cfg.standby_loss_max_w), 2)
        storage.set_states_atomic(
            [
                ("measured_standby_loss_w", rounded, None),
                ("standby_loss_last_ts", None, latest_dt.strftime("%Y-%m-%dT%H:%M:%SZ")),
            ],
            now_utc=ts_now,
        )
        logger.info("Calibrated measured_standby_loss_w=%.2f W", rounded, extra={"event": "calibration"})
        return rounded, True
    return prev_loss, False


def count_idle_hours_in_range(
    storage: Storage,
    start_utc: datetime,
    end_utc: datetime,
    *,
    idle_threshold_w: float = 50.0,
) -> float:
    """Count total hours in `[start_utc, end_utc)` where battery AC power was idle (`|batt_ac_avg_w| <= idle_threshold_w`)."""
    rows = storage.get_telemetry_range(start_utc, end_utc)
    idle_q = 0
    for row in rows:
        bw = _finite_float(row.get("batt_ac_avg_w"))
        if bw is not None and abs(bw) <= idle_threshold_w:
            idle_q += 1
    return idle_q * 0.25


def record_bms_drift(
    storage: Storage,
    *,
    drift_pct: float,
    now_utc: datetime | None = None,
) -> float:
    """Persist observed BMS SoC drift (%) upon completing a 100% LFP cell balance."""
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    safe_drift = round(_clamp(float(drift_pct), -30.0, 30.0), 2)
    storage.set_states_atomic(
        [
            ("last_bms_drift_pct", safe_drift, None),
            ("last_bms_drift_at", None, ts_now.strftime("%Y-%m-%dT%H:%M:%SZ")),
        ],
        now_utc=ts_now,
    )
    logger.info("Recorded BMS SoC drift at 100%% balance: %+.2f%%", safe_drift, extra={"event": "calibration"})
    return safe_drift
