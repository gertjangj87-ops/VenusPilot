"""Module 2: 36-hour 4-mode Linear Programming planner (SciPy HiGHS).

Models battery energy `e_t` directly in AC-dischargeable kWh over
`[0.0, battery.usable_capacity_kwh]` (default 0..4.70 kWh across 12%..100% SoC):
    e_{t+1} = e_t + RTE * (c_grid_t + c_pv_t) - d_t
This avoids double-counting DoD or `sqrt(RTE)` against `usable_capacity_kwh`.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
from scipy.optimize import linprog
from scipy.sparse import csc_matrix

from venuspilot.core.config import BatteryConfig, CalibrationConfig, PlannerConfig, TariffConfig
from venuspilot.core.models import (
    BatteryMode,
    CalibrationSnapshot,
    PlannedSlot,
    PlanResult,
    PriceSlot,
    PvForecastSlot,
)

logger = logging.getLogger("venuspilot.planner")

_QUARTER_HOURS = 0.25
_SOFT_BALANCE_PENALTY_EUR_KWH = 10.0


def _solve_lp(
    *,
    buy_prices: list[float],
    sell_prices: list[float],
    net_loads_kwh: list[float],
    pv_surpluses_kwh: list[float],
    e_init: float,
    e_max: float,
    max_chg_kwh: float,
    max_dis_kwh: float,
    rte: float,
    degradation: float,
    min_arbitrage_margin: float,
    tie_breaker: float,
    terminal_value: float,
    chg_low_kwh: float | None = None,
    chg_high_rte_penalty: float = 0.0,
    dis_low_kwh: float | None = None,
    dis_high_rte_penalty: float = 0.0,
    force_full_at_slot: int | None = None,
    soft_full_at_slot: int | None = None,
    soft_balance_penalty: float = _SOFT_BALANCE_PENALTY_EUR_KWH,
    blocked_grid_charge_slots: set[int] | None = None,
    blocked_discharge_slots: set[int] | None = None,
    blocked_export_slots: set[int] | None = None,
    predicted_slots: set[int] | None = None,
    forecast_uncertainty_eur_kwh: float = 0.0,
    allow_export: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Solve the quarter-hourly battery dispatch LP via SciPy HiGHS (with optional 2-tier efficiency).

    Variables per slot t in 0..N-1 (9*N total, plus optional slack s >= 0 at index 9*N):
      9*t + 0 : c_grid_low_t   (AC kWh charged from grid in efficient low tier)
      9*t + 1 : c_grid_high_t  (AC kWh charged from grid in high-power tier)
      9*t + 2 : c_pv_low_t     (AC kWh charged from PV surplus in efficient low tier)
      9*t + 3 : c_pv_high_t    (AC kWh charged from PV surplus in high-power tier)
      9*t + 4 : d_house_low_t  (AC kWh discharged to house in efficient low tier)
      9*t + 5 : d_house_high_t (AC kWh discharged to house in high-power tier)
      9*t + 6 : d_export_low_t (AC kWh exported to grid in efficient low tier)
      9*t + 7 : d_export_high_t(AC kWh exported to grid in high-power tier)
      9*t + 8 : e_{t+1}        (AC-dischargeable kWh in battery at end of slot t)
    """
    if not math.isfinite(rte) or rte < 0.5 or rte > 1.0:
        raise ValueError(f"Invalid RTE for LP solver: {rte!r} (expected finite value in [0.5, 1.0])")
    n = len(buy_prices)

    # 2-tier piecewise-linear convex power/efficiency split (auto-collapses to 1 tier when penalty == 0 or low >= max)
    raw_p_chg_low = max_chg_kwh if chg_low_kwh is None else min(max_chg_kwh, max(0.0, chg_low_kwh))
    raw_p_chg_high = max(0.0, max_chg_kwh - raw_p_chg_low)
    use_chg_high = (raw_p_chg_high > 1e-9) and (chg_high_rte_penalty > 0.0)
    p_chg_low = raw_p_chg_low if use_chg_high else max_chg_kwh
    p_chg_high = raw_p_chg_high if use_chg_high else 0.0

    raw_p_dis_low = max_dis_kwh if dis_low_kwh is None else min(max_dis_kwh, max(0.0, dis_low_kwh))
    raw_p_dis_high = max(0.0, max_dis_kwh - raw_p_dis_low)
    use_dis_high = (raw_p_dis_high > 1e-9) and (dis_high_rte_penalty > 0.0)
    p_dis_low = raw_p_dis_low if use_dis_high else max_dis_kwh
    p_dis_high = raw_p_dis_high if use_dis_high else 0.0

    eta_c_low = rte
    eta_c_high = max(0.50, rte - chg_high_rte_penalty)
    dis_high_factor = 1.0 / max(0.50, 1.0 - dis_high_rte_penalty)

    has_soft_slack = soft_full_at_slot is not None and 0 <= soft_full_at_slot < n
    stride = 9
    num_vars = stride * n + (1 if has_soft_slack else 0)

    c = np.zeros(num_vars, dtype=float)
    bounds: list[tuple[float, float]] = []
    blocked_chg = blocked_grid_charge_slots or set()
    blocked_dis = blocked_discharge_slots or set()
    blocked_exp = blocked_export_slots or set()
    pred_set = predicted_slots or set()
    unc_margin = max(0.0, float(forecast_uncertainty_eur_kwh)) if math.isfinite(forecast_uncertainty_eur_kwh) else 0.0

    time_step = min(0.01 * tie_breaker, tie_breaker / max(1, n)) if tie_breaker > 0.0 else 0.0
    for t in range(n):
        idx = stride * t
        time_eps = time_step * t
        unc = unc_margin if t in pred_set else 0.0
        c_grid_coef = buy_prices[t] + min_arbitrage_margin + unc + tie_breaker + time_eps
        c_pv_coef = sell_prices[t] + tie_breaker + time_eps
        c_house_coef = degradation + unc - buy_prices[t] + tie_breaker + time_eps
        c_export_coef = degradation + min_arbitrage_margin + unc - sell_prices[t] + tie_breaker + time_eps

        c[idx + 0] = c_grid_coef
        c[idx + 1] = c_grid_coef
        c[idx + 2] = c_pv_coef
        c[idx + 3] = c_pv_coef
        c[idx + 4] = c_house_coef
        c[idx + 5] = c_house_coef
        c[idx + 6] = c_export_coef
        c[idx + 7] = c_export_coef
        c[idx + 8] = 0.0

        c_grid_low_ub = 0.0 if t in blocked_chg else p_chg_low
        c_grid_high_ub = 0.0 if t in blocked_chg else p_chg_high
        # Guard against simultaneous charge + discharge becoming profitable at extreme negative prices
        sim_house_profitable = ((c_grid_coef / eta_c_low) + c_house_coef) <= 0.0
        d_house_low_ub = (
            0.0
            if (t in blocked_dis or sim_house_profitable)
            else min(p_dis_low, net_loads_kwh[t])
        )
        d_house_high_ub = (
            0.0
            if (t in blocked_dis or sim_house_profitable)
            else min(p_dis_high, net_loads_kwh[t])
        )
        sim_export_profitable = (
            (((c_grid_coef / eta_c_low) + c_export_coef) <= 0.0)
            or (((c_pv_coef / eta_c_low) + c_export_coef) <= 0.0)
        )
        exp_ok = (
            allow_export
            and t not in blocked_dis
            and t not in blocked_exp
            and sell_prices[t] > 0.0
            and not sim_export_profitable
        )
        d_export_low_ub = p_dis_low if exp_ok else 0.0
        d_export_high_ub = p_dis_high if exp_ok else 0.0
        pv_low_ub = min(p_chg_low, pv_surpluses_kwh[t])
        pv_high_ub = min(p_chg_high, pv_surpluses_kwh[t])

        e_lb = 0.0
        if force_full_at_slot is not None and t == force_full_at_slot:
            e_lb = max(0.0, e_max - 0.01)

        bounds.append((0.0, c_grid_low_ub))
        bounds.append((0.0, c_grid_high_ub))
        bounds.append((0.0, pv_low_ub))
        bounds.append((0.0, pv_high_ub))
        bounds.append((0.0, d_house_low_ub))
        bounds.append((0.0, d_house_high_ub))
        bounds.append((0.0, d_export_low_ub))
        bounds.append((0.0, d_export_high_ub))
        bounds.append((e_lb, e_max))

    # Terminal value on final AC-dischargeable energy e_N
    c[stride * (n - 1) + 8] = -terminal_value

    if has_soft_slack:
        c[stride * n] = soft_balance_penalty
        bounds.append((0.0, e_max))

    # Equality constraints: 2-tier energy balance per slot t
    #   e_{t+1} - e_t - eta_c_low*(c_gl + c_pl) - eta_c_high*(c_gh + c_ph)
    #   + (d_hl + d_el) + dis_high_factor*(d_hh + d_eh) = 0
    t_idx = np.arange(n, dtype=np.int32)
    base_col = stride * t_idx
    eq_row_parts = [t_idx] * 9
    eq_col_parts = [base_col + k for k in range(9)]
    eq_data_parts = [
        np.full(n, -eta_c_low, dtype=float),
        np.full(n, -eta_c_high, dtype=float),
        np.full(n, -eta_c_low, dtype=float),
        np.full(n, -eta_c_high, dtype=float),
        np.ones(n, dtype=float),
        np.full(n, dis_high_factor, dtype=float),
        np.ones(n, dtype=float),
        np.full(n, dis_high_factor, dtype=float),
        np.ones(n, dtype=float),
    ]
    if n > 1:
        t_prev = t_idx[1:]
        eq_row_parts.append(t_prev)
        eq_col_parts.append(stride * (t_prev - 1) + 8)
        eq_data_parts.append(np.full(n - 1, -1.0, dtype=float))
    a_eq = csc_matrix(
        (np.concatenate(eq_data_parts), (np.concatenate(eq_row_parts), np.concatenate(eq_col_parts))),
        shape=(n, num_vars),
    )
    b_eq = np.zeros(n, dtype=float)
    if n > 0:
        b_eq[0] = e_init

    # Inequality constraints:
    #   Rows 0..n-1:     c_grid_low + c_pv_low <= p_chg_low
    #   Rows n..2n-1:    c_grid_high + c_pv_high <= p_chg_high
    #   Rows 2n..3n-1:   d_house_low + d_export_low <= p_dis_low
    #   Rows 3n..4n-1:   d_house_high + d_export_high <= p_dis_high
    #   Rows 4n..5n-1:   c_pv_low + c_pv_high <= pv_surpluses_kwh[t]
    #   Rows 5n..6n-1:   d_house_low + d_house_high <= net_loads_kwh[t]
    #   Row 6n (opt):    -e_{t*+1} - s <= -(e_max - 0.01)
    num_ub = 6 * n + (1 if has_soft_slack else 0)
    b_ub = np.empty(num_ub, dtype=float)
    b_ub[0:n] = p_chg_low
    b_ub[n : 2 * n] = p_chg_high
    b_ub[2 * n : 3 * n] = p_dis_low
    b_ub[3 * n : 4 * n] = p_dis_high
    b_ub[4 * n : 5 * n] = pv_surpluses_kwh
    b_ub[5 * n : 6 * n] = net_loads_kwh

    ub_row_parts = [
        t_idx, t_idx,
        t_idx + n, t_idx + n,
        t_idx + 2 * n, t_idx + 2 * n,
        t_idx + 3 * n, t_idx + 3 * n,
        t_idx + 4 * n, t_idx + 4 * n,
        t_idx + 5 * n, t_idx + 5 * n,
    ]
    ub_col_parts = [
        base_col + 0, base_col + 2,
        base_col + 1, base_col + 3,
        base_col + 4, base_col + 6,
        base_col + 5, base_col + 7,
        base_col + 2, base_col + 3,
        base_col + 4, base_col + 5,
    ]
    ub_data_parts = [np.ones(12 * n, dtype=float)]
    if has_soft_slack and soft_full_at_slot is not None:
        ub_row_parts.append(np.array([6 * n, 6 * n], dtype=np.int32))
        ub_col_parts.append(np.array([stride * soft_full_at_slot + 8, stride * n], dtype=np.int32))
        ub_data_parts.append(np.array([-1.0, -1.0], dtype=float))
        b_ub[6 * n] = -max(0.0, e_max - 0.01)

    a_ub = csc_matrix(
        (np.concatenate(ub_data_parts), (np.concatenate(ub_row_parts), np.concatenate(ub_col_parts))),
        shape=(num_ub, num_vars),
    )

    res = linprog(
        c,
        A_ub=a_ub,
        b_ub=b_ub,
        A_eq=a_eq,
        b_eq=b_eq,
        bounds=bounds,
        method="highs",
    )
    if not res.success or res.x is None:
        raise RuntimeError(f"LP solver failed: {res.message}")

    x = res.x[: stride * n]
    c_grid = x[0::stride] + x[1::stride]
    c_pv = x[2::stride] + x[3::stride]
    d_house = x[4::stride] + x[5::stride]
    d_export = x[6::stride] + x[7::stride]
    e_next = x[8::stride]
    raw_marginals = getattr(getattr(res, "eqlin", None), "marginals", None)
    if raw_marginals is not None and len(raw_marginals) == n:
        shadow_values = -np.asarray(raw_marginals, dtype=float)
    else:
        shadow_values = np.full(n, np.nan, dtype=float)
    return c_grid, c_pv, d_house, d_export, e_next, shadow_values


def _pick_soft_balance_slot(
    buy_prices: list[float],
    sell_prices: list[float],
    pv_surpluses_kwh: list[float],
    e_init: float,
    e_max: float,
    max_chg_kwh: float,
    rte: float,
    blocked_grid_charge_slots: set[int] | None = None,
    peak_slots: set[int] | None = None,
    pv_threshold_kwh: float = 0.025,
    local_days: list[object] | None = None,
    max_gain_per_slot: float | None = None,
    near_full_tol_kwh: float = 0.02,
) -> int | None:
    """Choose the optimal target slot index for soft 100% balance (using slack if horizon is short).

    When meaningful PV surplus is forecast in the horizon, places the 100% target at the LAST
    non-peak quarter with PV surplus (`pv_surpluses_kwh[t] >= pv_threshold_kwh`) on the current
    local day first (preventing 13:05 tomorrow-procrastination when tomorrow's prices arrive),
    falling back to tomorrow's PV surplus only if today is physically too short to reach 100%.
    Otherwise falls back to ranking eligible slots by blended opportunity cost.
    """
    n = len(buy_prices)
    if n == 0:
        return None
    needed_ac_kwh = max(0.0, e_max - e_init)
    if needed_ac_kwh <= near_full_tol_kwh:
        return 0

    eff_gain_per_slot = max_gain_per_slot if max_gain_per_slot is not None else (max_chg_kwh * rte)
    if eff_gain_per_slot <= 0.0:
        return None

    min_slots = math.ceil((needed_ac_kwh + 1e-6) / eff_gain_per_slot)
    blocked = blocked_grid_charge_slots or set()
    peaks = peak_slots or set()

    # On multi-day forecast horizons (3-7 days), keep soft balancing within today + tomorrow
    # so 7-day LFP balancing is never postponed to day 6 of a predicted tail.
    search_end = n
    if local_days is not None and len(local_days) == n:
        max_day = local_days[0] + timedelta(days=1)
        near_indices = [t for t in range(n) if local_days[t] <= max_day]
        if near_indices and sum(1 for k in near_indices if k not in blocked) >= min_slots:
            search_end = near_indices[-1] + 1

    # Prefer the end of forecasted PV surplus on the CURRENT local day first (PLAN-1: no 13:05 procrastination),
    # counting only non-blocked slots and requiring meaningful total PV surplus (>= 0.25 kWh) so one tiny
    # 100 W morning quarter cannot pin the whole balance target.
    pv_candidates = [
        t
        for t in range(search_end)
        if t not in blocked and t not in peaks and pv_surpluses_kwh[t] >= pv_threshold_kwh
    ]
    min_pv_for_balance = min(
        max(pv_threshold_kwh, 0.5 * needed_ac_kwh / max(rte, 0.5)),
        max(4.0 * pv_threshold_kwh, 0.06 * e_max),
    )
    if pv_candidates:
        if local_days is not None and len(local_days) == n:
            today_pv = [t for t in pv_candidates if local_days[t] == local_days[0]]
            if (
                today_pv
                and sum(pv_surpluses_kwh[k] for k in today_pv) >= min_pv_for_balance
                and sum(1 for k in range(today_pv[-1] + 1) if k not in blocked) >= min_slots
            ):
                return today_pv[-1]
        last_pv_idx = pv_candidates[-1]
        if (
            sum(pv_surpluses_kwh[k] for k in pv_candidates) >= min_pv_for_balance
            and sum(1 for k in range(last_pv_idx + 1) if k not in blocked) >= min_slots
        ):
            return last_pv_idx

    effective_costs: list[tuple[float, int]] = []
    for t in range(search_end):
        if t in blocked:
            continue
        pv_frac = min(1.0, max(0.0, pv_surpluses_kwh[t]) / max_chg_kwh) if max_chg_kwh > 0.0 else 0.0
        eff_cost = pv_frac * sell_prices[t] + (1.0 - pv_frac) * buy_prices[t]
        effective_costs.append((eff_cost, t))

    if len(effective_costs) < min_slots:
        # Short or blocked horizon: aim as close to 100% as possible at end-of-horizon via slack `s >= 0`
        return n - 1

    cheapest = sorted(effective_costs)[:min_slots]
    last_cheap_idx = max(idx for _, idx in cheapest)
    return max(min_slots - 1, last_cheap_idx)


def _dedup_finite_reference_slots(ref_slots: list[PriceSlot]) -> list[PriceSlot]:
    """Deduplicate reference slots by UTC timestamp and drop entries with non-finite buy prices."""
    dedup: dict[datetime, PriceSlot] = {}
    for s in ref_slots:
        if not math.isfinite(s.buy_eur_kwh):
            continue
        dedup[s.start_utc.astimezone(timezone.utc)] = s
    return [dedup[k] for k in sorted(dedup.keys())]


def _identify_peak_slots(
    slots: list[PriceSlot],
    *,
    reference_slots: list[PriceSlot] | None = None,
    tz_name: str = "Europe/Amsterdam",
) -> set[int]:
    """Identify expensive peak quarters (top quartile of the full local day, strictly above mean).

    Uses deduplicated finite `reference_slots` (all 96 quarters of each local calendar day) when
    available so short evening horizons (e.g. 20:00-00:00) or single-slot horizons do not
    misclassify cheap hours as peaks. Flat-price days return an empty set.
    """
    if not slots:
        return set()

    tz = ZoneInfo(tz_name)
    ref_pool = _dedup_finite_reference_slots(reference_slots if reference_slots else slots)
    if len(ref_pool) < 2:
        return set()

    ref_day_prices: dict[str, list[float]] = {}
    for s in ref_pool:
        day_key = s.start_utc.astimezone(tz).strftime("%Y-%m-%d")
        ref_day_prices.setdefault(day_key, []).append(s.buy_eur_kwh)
    all_ref_prices = [s.buy_eur_kwh for s in ref_pool]

    day_groups: dict[str, list[int]] = {}
    for idx, slot in enumerate(slots):
        day_key = slot.start_utc.astimezone(tz).strftime("%Y-%m-%d")
        day_groups.setdefault(day_key, []).append(idx)

    peaks: set[int] = set()
    for day_key, indices in day_groups.items():
        day_ref = ref_day_prices.get(day_key, [])
        ref_prices = day_ref if len(day_ref) >= 48 else all_ref_prices
        if len(ref_prices) < 2:
            continue
        p75 = float(np.percentile(ref_prices, 75))
        avg = float(np.mean(ref_prices))
        for i in indices:
            price = slots[i].buy_eur_kwh
            if price >= p75 and price > avg + 0.005:
                peaks.add(i)
    return peaks


def _compute_terminal_value(
    slots: list[PriceSlot],
    *,
    reference_slots: list[PriceSlot] | None,
    cached_full_day_prices: list[float] | None = None,
    tz_name: str,
    degradation: float,
    min_arbitrage_margin: float,
    rte: float,
    fixed_buy_floor: float,
    tie_breaker: float = 0.001,
) -> float:
    """Compute drift-free, conservative terminal energy value `v_end` (EUR/kWh AC-out).

    Anchors on the last FULL local calendar day (>= 92 deduplicated finite quarters) present
    in the horizon, falling back to finite `cached_full_day_prices` from SQLite if no full day
    exists in horizon, and finally to the available slice with a warning:
        v_end = max(0, min(max(avg_last_day, fixed_buy_floor) - c_deg,
                           (max(p10_last_day, fixed_buy_floor) + m_arb) / rte))
    Using `max(avg_last_day, fixed_buy_floor)` keeps `v_end > 0` on negative storm days,
    while the upper cap prevents phantom grid-charging on prices above `p10` of the last full day
    (and above `fixed_buy_floor`) without a subsequent price peak.
    """
    tz = ZoneInfo(tz_name)
    horizon_days = {s.start_utc.astimezone(tz).date() for s in slots}
    ref_pool = _dedup_finite_reference_slots(reference_slots if reference_slots else slots)

    day_prices: dict[date, list[float]] = {}
    for s in ref_pool:
        day_key = s.start_utc.astimezone(tz).date()
        if day_key in horizon_days:
            day_prices.setdefault(day_key, []).append(s.buy_eur_kwh)

    full_days = [day for day in sorted(day_prices.keys()) if len(day_prices[day]) >= 92]
    cached_clean = (
        [float(p) for p in cached_full_day_prices if p is not None and math.isfinite(float(p))]
        if cached_full_day_prices
        else []
    )
    if full_days:
        target_prices = day_prices[full_days[-1]]
    elif len(cached_clean) >= 92:
        target_prices = cached_clean
        logger.info(
            "No full calendar day (>=92q) in horizon; anchoring v_end on cached full-day prices (%dq)",
            len(target_prices),
        )
    else:
        target_prices = [
            s.buy_eur_kwh
            for s in ref_pool
            if s.start_utc.astimezone(tz).date() in horizon_days
        ]
        if not target_prices:
            target_prices = [s.buy_eur_kwh for s in slots if math.isfinite(s.buy_eur_kwh)]
        logger.warning(
            "No full calendar day (>=92q) available for v_end (only %dq); falling back to available horizon slice",
            len(target_prices),
        )

    if not target_prices:
        return 0.0

    avg_last_day = float(np.mean(target_prices))
    p10_last_day = float(np.percentile(target_prices, 10))
    floored_avg = max(avg_last_day, fixed_buy_floor)
    cap_no_phantom = (max(p10_last_day, fixed_buy_floor) + min_arbitrage_margin) / max(rte, 0.5)
    # Subtract 2 * tie_breaker so discharging today beats hoarding to end-of-horizon on flat/fixed tariffs (H4)
    return max(0.0, min(floored_avg - degradation - 2.0 * tie_breaker, cap_no_phantom))


def _snap_to_quarter_utc(dt: datetime, *, tolerance_s: float = 5.0) -> datetime | None:
    """Snap a UTC timestamp within `±tolerance_s` of an exact 15-minute boundary, else `None`."""
    dt_utc = dt.astimezone(timezone.utc)
    ts_s = dt_utc.timestamp()
    nearest_q = round(ts_s / 900.0) * 900.0
    if abs(ts_s - nearest_q) > tolerance_s:
        return None
    return datetime.fromtimestamp(nearest_q, tz=timezone.utc)


def _normalize_contiguous_slots(
    price_slots: list[PriceSlot],
    *,
    max_quarters: int,
) -> tuple[list[PriceSlot], set[int]]:
    """Snap quarter-aligned timestamps (±5s), deduplicate, finite-check, and enforce 15m contiguity.

    - Drops non-finite (`NaN`/`Inf`) price entries or skewed timestamps (>5s off quarter start).
    - Forward-fills small 1-2 quarter gaps (`30` or `45` min jump) with a warning and
      returns their indices in `gap_indices` so `min_charge_block_quarters` never merges across a gap.
    - Truncates the horizon BEFORE any large gap (>= 3 quarters / >= 60 min jump).
    """
    dedup: dict[datetime, PriceSlot] = {}
    for s in price_slots:
        if not (
            math.isfinite(s.spot_eur_kwh)
            and math.isfinite(s.buy_eur_kwh)
            and math.isfinite(s.sell_eur_kwh)
        ):
            logger.warning("Dropping non-finite PriceSlot at %s", s.start_utc.isoformat())
            continue
        snapped = _snap_to_quarter_utc(s.start_utc)
        if snapped is None:
            logger.warning(
                "Dropping skewed PriceSlot not aligned within ±5s of quarter boundary: %s",
                s.start_utc.isoformat(),
            )
            continue
        dedup[snapped] = PriceSlot(
            start_utc=snapped,
            end_utc=snapped + timedelta(minutes=15),
            spot_eur_kwh=s.spot_eur_kwh,
            buy_eur_kwh=s.buy_eur_kwh,
            sell_eur_kwh=s.sell_eur_kwh,
            is_predicted=s.is_predicted,
        )

    ordered = [dedup[k] for k in sorted(dedup.keys())]
    if not ordered:
        return [], set()

    normalized: list[PriceSlot] = [ordered[0]]
    gap_indices: set[int] = set()

    for cur in ordered[1:]:
        if len(normalized) >= max_quarters:
            break
        prev = normalized[-1]
        gap_min = int(round((cur.start_utc - prev.start_utc).total_seconds() / 60.0))
        if gap_min <= 0:
            logger.warning("Skipping duplicate/non-advancing PriceSlot at %s", cur.start_utc.isoformat())
            continue
        if gap_min == 15:
            normalized.append(cur)
        elif gap_min in (30, 45):
            missing = (gap_min // 15) - 1
            logger.warning(
                "EPEX horizon gap of %d quarter(s) between %s and %s; forward-filling previous price",
                missing,
                prev.start_utc.isoformat(),
                cur.start_utc.isoformat(),
            )
            for step in range(1, missing + 1):
                if len(normalized) >= max_quarters:
                    break
                fill_start = prev.start_utc + timedelta(minutes=15 * step)
                gap_indices.add(len(normalized))
                normalized.append(
                    PriceSlot(
                        start_utc=fill_start,
                        end_utc=fill_start + timedelta(minutes=15),
                        spot_eur_kwh=prev.spot_eur_kwh,
                        buy_eur_kwh=prev.buy_eur_kwh,
                        sell_eur_kwh=prev.sell_eur_kwh,
                        is_predicted=prev.is_predicted or cur.is_predicted,
                    )
                )
            if len(normalized) < max_quarters:
                normalized.append(cur)
        else:
            logger.warning(
                "Large EPEX horizon gap (%d min) between %s and %s; truncating planning horizon before gap",
                gap_min,
                prev.start_utc.isoformat(),
                cur.start_utc.isoformat(),
            )
            break

    return normalized[:max_quarters], gap_indices


def build_plan(
    *,
    price_slots: list[PriceSlot],
    pv_forecast: dict[datetime, PvForecastSlot],
    current_soc_pct: float,
    calibration: CalibrationSnapshot,
    battery_cfg: BatteryConfig,
    planner_cfg: PlannerConfig,
    calibration_cfg: CalibrationConfig | None = None,
    tariff_cfg: TariffConfig | None = None,
    day_reference_slots: list[PriceSlot] | None = None,
    cached_full_day_prices: list[float] | None = None,
    prev_mode: BatteryMode | None = None,
    ev_charging: bool = False,
    home_state: str = "home",
    home_state_until_utc: datetime | None = None,
    balancing_soft: bool = False,
    balancing_hard: bool = False,
    tomorrow_available: bool = True,
    forecast_uncertainty_eur_kwh: float = 0.0,
    absorbs_pv_in_hold: bool = True,
    supports_pv_block_in_hold: bool = True,
    tz_name: str = "Europe/Amsterdam",
    latitude: float = 52.10,
    longitude: float = 5.10,
    now_utc: datetime | None = None,
) -> PlanResult:
    """Compute the optimal strategic schedule (`CHARGE`, `HOLD`, `DISCHARGE`, `EV_PAUSE`) over available quarters.

    - Before ~13:05 CET (`tomorrow_available=False`), plans strictly over remaining
      slots of today + conservative terminal value anchored on the full local calendar day.
    - Applies `EV_PAUSE` on slot 0 when `ev_charging=True` (blocking `DISCHARGE`, and also
      blocking `CHARGE` when `planner_cfg.ev_block_grid_charging=True`).
    - Sets per-slot `target_soc_pct` to the end-of-block target SoC for `CHARGE`
      (and 100% during balancing) so Modbus `42011` acts as a crash safety net.
    """
    if not math.isfinite(current_soc_pct):
        raise ValueError(f"current_soc_pct must be finite (got {current_soc_pct!r})")
    if not math.isfinite(calibration.measured_rte) or not (0.5 <= calibration.measured_rte <= 1.0):
        raise ValueError(
            f"calibration.measured_rte must be finite in [0.5, 1.0] (got {calibration.measured_rte!r})"
        )
    if not math.isfinite(calibration.pv_factor) or calibration.pv_factor < 0.0:
        raise ValueError(
            f"calibration.pv_factor must be finite and >= 0 (got {calibration.pv_factor!r})"
        )

    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    slots, gap_filled_indices = _normalize_contiguous_slots(
        price_slots, max_quarters=planner_cfg.horizon_quarters
    )
    if not slots:
        return PlanResult(
            generated_at=ts_now,
            current_soc_pct=current_soc_pct,
            horizon_quarters=0,
            tomorrow_available=tomorrow_available,
            terminal_value_eur_kwh=0.0,
            balancing_active=balancing_hard or balancing_soft,
            ev_charging=ev_charging,
            slots=[],
        )

    n = len(slots)
    buy_prices = [s.buy_eur_kwh for s in slots]
    sell_prices = [s.sell_eur_kwh for s in slots]

    if (
        calibration.measured_usable_kwh is not None
        and math.isfinite(calibration.measured_usable_kwh)
        and 0.5 <= calibration.measured_usable_kwh <= battery_cfg.nominal_capacity_kwh
    ):
        battery_cfg = battery_cfg.model_copy(
            update={"usable_capacity_kwh": float(calibration.measured_usable_kwh)}
        )

    tz = ZoneInfo(tz_name)
    cal_cfg = calibration_cfg or CalibrationConfig()
    use_profile = bool(calibration.load_profile_w)
    quantiles_map = calibration.load_profile_quantiles or {}
    coverable_map = calibration.load_profile_coverable_w or {}
    hourly_map = calibration.load_profile_hourly_w or {}
    hourly_cov_map = calibration.load_profile_hourly_coverable_w or {}
    slot_load_w_list: list[float] = []
    slot_load_p75_w_list: list[float] = []
    pv_pred_w_list: list[float] = []
    net_loads_kwh: list[float] = []
    pv_surpluses_kwh: list[float] = []

    away_mode = home_state == "away"
    away_until = (
        home_state_until_utc.astimezone(timezone.utc)
        if home_state_until_utc is not None
        else None
    )
    night_blk = cal_cfg.night_block
    use_multiplane = bool(cal_cfg.pv_multiplane_enabled and calibration.pv_multiplane is not None)
    if use_multiplane:
        from venuspilot.core.calibration import predict_pv_multiplane_w
    for s in slots:
        dt_loc = s.start_utc.astimezone(tz)
        local_hr = dt_loc.hour
        slot_away = away_mode and (away_until is None or s.start_utc < away_until)
        if slot_away and calibration.away_base_load_w is not None and math.isfinite(calibration.away_base_load_w):
            slot_load_w = float(calibration.away_base_load_w)
            slot_coverable_w = slot_load_w
            slot_load_p75_w = slot_load_w
        elif use_profile:
            blk = night_blk if slot_away else cal_cfg.block_for_hour(local_hr)
            day_key = "weekend" if dt_loc.weekday() >= 5 else "weekday"
            h_arr = None if slot_away else (hourly_map.get(day_key) or hourly_map.get("all"))
            hc_arr = None if slot_away else (hourly_cov_map.get(day_key) or hourly_cov_map.get("all"))
            q_entry = quantiles_map.get(blk.name)
            if isinstance(h_arr, list) and len(h_arr) == 24 and math.isfinite(float(h_arr[local_hr])):
                slot_load_w = float(h_arr[local_hr])
                if isinstance(hc_arr, list) and len(hc_arr) == 24 and math.isfinite(float(hc_arr[local_hr])):
                    slot_coverable_w = min(slot_load_w, float(hc_arr[local_hr]))
                else:
                    slot_coverable_w = slot_load_w
                p75_blk = (
                    float(q_entry["p75"])
                    if isinstance(q_entry, dict) and "p75" in q_entry and math.isfinite(float(q_entry["p75"]))
                    else slot_load_w
                )
                slot_load_p75_w = max(slot_load_w, p75_blk)
            elif (
                isinstance(q_entry, dict)
                and all(k in q_entry and math.isfinite(float(q_entry[k])) for k in ("p25", "p50", "p75"))
            ):
                p25_w = float(q_entry["p25"])
                p50_w = float(q_entry["p50"])
                p75_w = float(q_entry["p75"])
                slot_load_w = 0.25 * p25_w + 0.50 * p50_w + 0.25 * p75_w
                cov_entry = coverable_map.get(blk.name)
                slot_coverable_w = (
                    min(slot_load_w, float(cov_entry))
                    if (cov_entry is not None and math.isfinite(float(cov_entry)))
                    else slot_load_w
                )
                slot_load_p75_w = max(slot_load_w, p75_w)
            else:
                slot_load_w = float(calibration.load_profile_w.get(blk.name, blk.default_w))
                cov_entry = coverable_map.get(blk.name)
                slot_coverable_w = (
                    min(slot_load_w, float(cov_entry))
                    if (cov_entry is not None and math.isfinite(float(cov_entry)))
                    else slot_load_w
                )
                slot_load_p75_w = slot_load_w
        else:
            slot_load_w = float(calibration.base_load_w)
            slot_coverable_w = slot_load_w
            slot_load_p75_w = slot_load_w
        if not math.isfinite(slot_load_w) or slot_load_w < 0.0:
            raise ValueError(f"slot_load_w must be finite and >= 0 (got {slot_load_w!r})")
        slot_load_kwh = (slot_load_w / 1000.0) * _QUARTER_HOURS
        slot_coverable_kwh = (max(0.0, slot_coverable_w) / 1000.0) * _QUARTER_HOURS
        fc_entry = pv_forecast.get(s.start_utc)
        raw_pv = fc_entry.raw_w if fc_entry is not None else 0.0
        if not math.isfinite(raw_pv):
            logger.warning("Coercing non-finite raw_pv=%r at %s to 0.0", raw_pv, s.start_utc.isoformat())
            raw_pv = 0.0
        if (
            use_multiplane
            and fc_entry is not None
            and fc_entry.dni_w_m2 is not None
            and fc_entry.dhi_w_m2 is not None
            and math.isfinite(fc_entry.dni_w_m2)
            and math.isfinite(fc_entry.dhi_w_m2)
        ):
            pv_w = predict_pv_multiplane_w(
                raw_pv,
                ts_utc=s.start_utc,
                dni_w_m2=fc_entry.dni_w_m2,
                dhi_w_m2=fc_entry.dhi_w_m2,
                pv_factor=calibration.pv_factor,
                mp_state=calibration.pv_multiplane,
                enabled=True,
                latitude=latitude,
                longitude=longitude,
            )
        else:
            pv_w = max(0.0, raw_pv * calibration.pv_factor)
        pv_kwh = (pv_w / 1000.0) * _QUARTER_HOURS
        slot_load_w_list.append(slot_load_w)
        slot_load_p75_w_list.append(slot_load_p75_w)
        pv_pred_w_list.append(pv_w)
        net_loads_kwh.append(max(0.0, slot_coverable_kwh - pv_kwh))
        pv_surpluses_kwh.append(max(0.0, pv_kwh - slot_load_kwh))

    e_max = battery_cfg.usable_capacity_kwh
    e_init = battery_cfg.soc_to_usable_kwh(current_soc_pct)
    eff_max_chg_w = battery_cfg.round_power_w(battery_cfg.max_charge_w, battery_cfg.max_charge_w)
    eff_max_dis_w = battery_cfg.round_power_w(battery_cfg.max_discharge_w, battery_cfg.max_discharge_w)
    max_chg_kwh = (eff_max_chg_w / 1000.0) * _QUARTER_HOURS
    max_dis_kwh = (eff_max_dis_w / 1000.0) * _QUARTER_HOURS
    rte = calibration.measured_rte
    deg = battery_cfg.degradation_eur_per_kwh
    tariff = tariff_cfg or TariffConfig()
    fixed_buy_floor = max(0.0, tariff.buy_price(0.0))
    ref_slots = day_reference_slots if day_reference_slots else slots

    # Drift-free, conservative terminal value anchored on the last full calendar day in horizon.
    terminal_value = _compute_terminal_value(
        slots,
        reference_slots=ref_slots,
        cached_full_day_prices=cached_full_day_prices,
        tz_name=tz_name,
        degradation=deg,
        min_arbitrage_margin=planner_cfg.min_arbitrage_margin_eur,
        rte=rte,
        fixed_buy_floor=fixed_buy_floor,
        tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
    )

    local_days = [s.start_utc.astimezone(tz).date() for s in slots]

    ev_horizon_len = (
        0
        if not ev_charging
        else (1 if planner_cfg.ev_lookahead_quarters == 0 else min(n, planner_cfg.ev_lookahead_quarters))
    )
    # PLAN-13: During active EV charging (`t < ev_horizon_len`), the EV absorbs solar surplus on the
    # AC bus, so the battery sees zero net PV surplus (preventing physically impossible simultaneous
    # PV-charge + max_dis_kwh EV-discharge in the same quarter).
    lp_pv_surpluses_kwh = [
        0.0 if (ev_charging and t < ev_horizon_len) else pv_surpluses_kwh[t]
        for t in range(n)
    ]

    ev_blocked_chg: set[int] = (
        set(range(ev_horizon_len)) if (ev_charging and planner_cfg.ev_block_grid_charging) else set()
    )
    base_blocked_chg: set[int] = ev_blocked_chg | gap_filled_indices

    ev_peak_discharge_slots: set[int] = set()
    if ev_charging and planner_cfg.ev_allow_peak_discharge and n >= 2:
        ev_day_peaks = _identify_peak_slots(slots, reference_slots=ref_slots, tz_name=tz_name)
        for t_ev in range(ev_horizon_len):
            if t_ev not in ev_day_peaks:
                continue
            refill_costs: list[float] = []
            for k in range(t_ev + 1, n):
                if lp_pv_surpluses_kwh[k] >= planner_cfg.mode_threshold_kwh:
                    refill_costs.append(sell_prices[k] / rte + deg)
                elif k not in base_blocked_chg:
                    refill_costs.append(
                        (buy_prices[k] + planner_cfg.min_arbitrage_margin_eur) / rte + deg
                    )
            if refill_costs and (
                buy_prices[t_ev] - min(refill_costs) >= planner_cfg.ev_peak_discharge_min_spread_eur
            ):
                ev_peak_discharge_slots.add(t_ev)

    ev_blocked_dis: set[int] = {
        t for t in range(ev_horizon_len) if t not in ev_peak_discharge_slots
    }
    blocked_exp: set[int] | None = (gap_filled_indices | set(range(ev_horizon_len))) or None
    allow_export = bool(planner_cfg.allow_grid_export_arbitrage)

    # PLAN-3: During active EV peak discharge, P1 sees 3.7-11 kW so Self-Consumption discharges
    # physically at full `max_dis_kwh`, not just the ~450 W non-EV house load.
    lp_net_loads_kwh = [
        max_dis_kwh if t in ev_peak_discharge_slots else net_loads_kwh[t]
        for t in range(n)
    ]

    # 2-tier piecewise-linear efficiency parameters (auto-disables high tier when low_tier_w >= max_*_w or penalty == 0)
    chg_low_kwh = min(max_chg_kwh, (battery_cfg.charge_low_tier_w / 1000.0) * _QUARTER_HOURS)
    chg_high_pen = battery_cfg.charge_high_tier_rte_penalty
    two_tier_chg = (max_chg_kwh - chg_low_kwh) > 1e-9 and chg_high_pen > 0.0
    eta_c_low = rte
    eta_c_high = max(0.50, rte - chg_high_pen) if two_tier_chg else rte
    p_chg_low_sim = chg_low_kwh if two_tier_chg else max_chg_kwh

    dis_low_kwh = min(max_dis_kwh, (battery_cfg.discharge_low_tier_w / 1000.0) * _QUARTER_HOURS)
    dis_high_pen = battery_cfg.discharge_high_tier_rte_penalty
    two_tier_dis = (max_dis_kwh - dis_low_kwh) > 1e-9 and dis_high_pen > 0.0
    dis_high_factor = (1.0 / max(0.50, 1.0 - dis_high_pen)) if two_tier_dis else 1.0
    p_dis_low_sim = dis_low_kwh if two_tier_dis else max_dis_kwh

    predicted_indices = {t for t, s in enumerate(slots) if s.is_predicted}
    eff_forecast_unc = (
        max(0.0, float(forecast_uncertainty_eur_kwh))
        if math.isfinite(forecast_uncertainty_eur_kwh)
        else 0.0
    )

    lp_tier_kwargs = {
        "chg_low_kwh": chg_low_kwh,
        "chg_high_rte_penalty": chg_high_pen,
        "dis_low_kwh": dis_low_kwh,
        "dis_high_rte_penalty": dis_high_pen,
        "predicted_slots": predicted_indices or None,
        "forecast_uncertainty_eur_kwh": eff_forecast_unc,
    }

    # Solve unconstrained base LP first
    c_grid, c_pv, d, d_exp, e_next, shadow_values = _solve_lp(
        buy_prices=buy_prices,
        sell_prices=sell_prices,
        net_loads_kwh=lp_net_loads_kwh,
        pv_surpluses_kwh=lp_pv_surpluses_kwh,
        e_init=e_init,
        e_max=e_max,
        max_chg_kwh=max_chg_kwh,
        max_dis_kwh=max_dis_kwh,
        rte=rte,
        degradation=deg,
        min_arbitrage_margin=planner_cfg.min_arbitrage_margin_eur,
        tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
        terminal_value=terminal_value,
        blocked_grid_charge_slots=base_blocked_chg or None,
        blocked_discharge_slots=ev_blocked_dis or None,
        blocked_export_slots=blocked_exp,
        allow_export=allow_export,
        **lp_tier_kwargs,
    )

    balancing_active = False
    peak_slots: set[int] = set()
    hard_blocked_chg: set[int] = set()
    hard_balance_end_idx: int = -1
    soft_balance_target_slot: int | None = None
    hard_balance_lp_failed: bool = False
    soft_peaks: set[int] = (
        _identify_peak_slots(slots, reference_slots=ref_slots, tz_name=tz_name)
        if balancing_soft and not balancing_hard
        else set()
    )

    max_chg_gain_per_slot = (
        eta_c_low * p_chg_low_sim + eta_c_high * max(0.0, max_chg_kwh - p_chg_low_sim)
    )

    if balancing_hard:
        # Hard balance (>=14d): charge to 100%, but pause in HOLD during price peaks and EPEX gaps
        # (no grid-charging and no discharging on peaks so progress toward 100% is kept).
        balancing_active = True
        peak_slots = _identify_peak_slots(slots, reference_slots=ref_slots, tz_name=tz_name)
        hard_blocked_chg = peak_slots | base_blocked_chg
        non_peak_indices = [i for i in range(n) if i not in hard_blocked_chg]
        near_full_tol = max(0.01, battery_cfg.delta_soc_to_usable_kwh(0.5))
        needed_ac = max(0.0, e_max - e_init)
        if needed_ac <= near_full_tol:
            # PLAN-7: keep 1 constrained slot during LFP taper so LP does not immediately discharge
            min_slots = 1
        elif max_chg_gain_per_slot > 0.0:
            min_slots = math.ceil((needed_ac + 1e-6) / max_chg_gain_per_slot)
        else:
            min_slots = n + 1  # Cannot charge when max_charge_w == 0; do NOT pretend balance is done

        if len(non_peak_indices) >= min_slots:
            hard_balance_end_idx = non_peak_indices[min_slots - 1]
            # Block discharging up through balance completion AND respect active EV discharge blocks
            blocked_dis = set(range(hard_balance_end_idx + 1)) | ev_blocked_dis
            try:
                c_grid, c_pv, d, d_exp, e_next, shadow_values = _solve_lp(
                    buy_prices=buy_prices,
                    sell_prices=sell_prices,
                    net_loads_kwh=lp_net_loads_kwh,
                    pv_surpluses_kwh=lp_pv_surpluses_kwh,
                    e_init=e_init,
                    e_max=e_max,
                    max_chg_kwh=max_chg_kwh,
                    max_dis_kwh=max_dis_kwh,
                    rte=rte,
                    degradation=deg,
                    min_arbitrage_margin=planner_cfg.min_arbitrage_margin_eur,
                    tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
                    terminal_value=terminal_value,
                    force_full_at_slot=hard_balance_end_idx,
                    blocked_grid_charge_slots=hard_blocked_chg,
                    blocked_discharge_slots=blocked_dis,
                    blocked_export_slots=blocked_exp,
                    allow_export=allow_export,
                    **lp_tier_kwargs,
                )
            except RuntimeError as exc:
                hard_balance_lp_failed = True
                logger.warning("Hard-balance constrained LP failed (%s); applying direct peak-aware balance", exc)
        else:
            # Horizon shorter than needed to finish 100% (or max_charge_w == 0): charge on all non-peak slots, hold on peaks
            hard_balance_end_idx = n - 1
            try:
                c_grid, c_pv, d, d_exp, e_next, shadow_values = _solve_lp(
                    buy_prices=buy_prices,
                    sell_prices=sell_prices,
                    net_loads_kwh=lp_net_loads_kwh,
                    pv_surpluses_kwh=lp_pv_surpluses_kwh,
                    e_init=e_init,
                    e_max=e_max,
                    max_chg_kwh=max_chg_kwh,
                    max_dis_kwh=max_dis_kwh,
                    rte=rte,
                    degradation=deg,
                    min_arbitrage_margin=0.0,
                    tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
                    terminal_value=max(buy_prices) / max(rte, 0.5) + 1.0,
                    blocked_grid_charge_slots=hard_blocked_chg,
                    blocked_discharge_slots=set(range(n)),
                    allow_export=False,
                    **lp_tier_kwargs,
                )
            except RuntimeError as exc:
                hard_balance_lp_failed = True
                logger.warning("Short-horizon hard-balance LP failed (%s); applying direct peak-aware balance", exc)
    elif balancing_soft:
        # Soft balance (7..13d): check if base plan naturally reaches 99.5% SoC, while preventing
        # 13:05 tomorrow-procrastination when today already has feasible PV + room for 100%, and
        # always setting `soft_balance_target_slot` so Pass 1.5/2/2.5 protect the trajectory.
        first_full_idx = next(
            (i for i, e in enumerate(e_next) if battery_cfg.usable_kwh_to_soc(float(e)) >= battery_cfg.max_soc_pct - 0.5),
            None,
        )
        needed_ac = max(0.0, e_max - e_init)
        short_horizon = (
            (max_chg_gain_per_slot > 0.0)
            and (math.ceil((needed_ac + 1e-6) / max_chg_gain_per_slot) > n)
        )
        soft_blocked_chg = (
            (soft_peaks | base_blocked_chg)
            if short_horizon
            else (base_blocked_chg or None)
        )
        bal_slot = _pick_soft_balance_slot(
            buy_prices,
            sell_prices,
            lp_pv_surpluses_kwh,
            e_init,
            e_max,
            max_chg_kwh,
            rte,
            blocked_grid_charge_slots=soft_blocked_chg,
            peak_slots=soft_peaks,
            pv_threshold_kwh=planner_cfg.mode_threshold_kwh,
            local_days=local_days,
            max_gain_per_slot=max_chg_gain_per_slot,
        )
        if first_full_idx is not None and (
            local_days[first_full_idx] == local_days[0]
            or bal_slot is None
            or local_days[bal_slot] != local_days[0]
        ):
            balancing_active = True
            soft_balance_target_slot = first_full_idx
        elif bal_slot is not None:
            try:
                c_grid, c_pv, d, d_exp, e_next, shadow_values = _solve_lp(
                    buy_prices=buy_prices,
                    sell_prices=sell_prices,
                    net_loads_kwh=lp_net_loads_kwh,
                    pv_surpluses_kwh=lp_pv_surpluses_kwh,
                    e_init=e_init,
                    e_max=e_max,
                    max_chg_kwh=max_chg_kwh,
                    max_dis_kwh=max_dis_kwh,
                    rte=rte,
                    degradation=deg,
                    min_arbitrage_margin=planner_cfg.min_arbitrage_margin_eur,
                    tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
                    terminal_value=terminal_value,
                    soft_full_at_slot=bal_slot,
                    soft_balance_penalty=10.0,
                    blocked_grid_charge_slots=soft_blocked_chg,
                    blocked_discharge_slots=ev_blocked_dis or None,
                    blocked_export_slots=blocked_exp,
                    allow_export=allow_export,
                    **lp_tier_kwargs,
                )
                balancing_active = True
                soft_balance_target_slot = bal_slot
            except RuntimeError as exc:
                logger.warning("Soft-balance LP failed (%s); keeping base plan", exc)

    # First pass: classify each quarter into raw mode + charge/discharge power
    thresh = planner_cfg.mode_threshold_kwh
    raw_modes: list[BatteryMode] = []
    raw_charge_w: list[int] = []
    raw_discharge_w: list[int] = []
    expected_socs: list[float] = [battery_cfg.usable_kwh_to_soc(float(e)) for e in e_next]
    soft_taper_active_t0 = False
    ev_blocked_charge_t0 = False

    for t in range(n):
        cg = float(c_grid[t])
        cpv = float(c_pv[t])
        dis = float(d[t])
        exp = float(d_exp[t])
        dis_w = 0

        if balancing_hard and t == 0:
            if t in hard_blocked_chg or max_chg_kwh <= 0.0:
                mode = BatteryMode.HOLD
                chg_w = 0
            else:
                mode = BatteryMode.CHARGE
                chg_w = battery_cfg.round_power_w(battery_cfg.max_charge_w, battery_cfg.max_charge_w)
        elif balancing_hard and hard_balance_lp_failed and t <= hard_balance_end_idx:
            if t in hard_blocked_chg or max_chg_kwh <= 0.0:
                mode = BatteryMode.HOLD
                chg_w = 0
            else:
                mode = BatteryMode.CHARGE
                chg_w = battery_cfg.round_power_w(battery_cfg.max_charge_w, battery_cfg.max_charge_w)
        elif (
            balancing_soft
            and t == 0
            and max_chg_kwh > 0.0
            and current_soc_pct >= battery_cfg.max_soc_pct - 1.0
            and lp_pv_surpluses_kwh[0] * 4000.0 <= 100.0
            and 0 not in soft_peaks
            and 0 not in base_blocked_chg
        ):
            # Hold CHARGE at >=99% SoC across consecutive quarters until BalanceMonitor finishes taper
            mode = BatteryMode.CHARGE
            chg_w = battery_cfg.round_power_w(battery_cfg.max_charge_w, battery_cfg.max_charge_w)
            soft_taper_active_t0 = True
            balancing_active = True
        elif balancing_hard and t <= hard_balance_end_idx and t in hard_blocked_chg:
            mode = BatteryMode.HOLD
            chg_w = 0
        elif cg > 0.0 and cg >= thresh and battery_cfg.max_charge_w > 0:
            mode = BatteryMode.CHARGE
            needed_w = (cg + cpv) / _QUARTER_HOURS * 1000.0
            if two_tier_chg:
                if (cg + cpv) <= chg_low_kwh + 1e-4:
                    chg_w = battery_cfg.round_power_w(
                        min(battery_cfg.charge_low_tier_w, battery_cfg.max_charge_w),
                        battery_cfg.max_charge_w,
                    )
                else:
                    chg_w = battery_cfg.round_power_w(needed_w, battery_cfg.max_charge_w)
            else:
                chg_w = battery_cfg.round_power_w(needed_w, battery_cfg.max_charge_w)
            chg_w = max(battery_cfg.power_step_w, chg_w)
        elif exp > 0.0 and exp >= thresh and battery_cfg.max_discharge_w > 0:
            mode = BatteryMode.EXPORT
            chg_w = 0
            needed_dis_w = (dis + exp) / _QUARTER_HOURS * 1000.0
            if two_tier_dis:
                if (dis + exp) <= dis_low_kwh + 1e-4:
                    dis_w = battery_cfg.round_power_w(
                        min(battery_cfg.discharge_low_tier_w, battery_cfg.max_discharge_w),
                        battery_cfg.max_discharge_w,
                    )
                else:
                    dis_w = battery_cfg.round_power_w(needed_dis_w, battery_cfg.max_discharge_w)
            else:
                dis_w = battery_cfg.round_power_w(needed_dis_w, battery_cfg.max_discharge_w)
            dis_w = max(battery_cfg.power_step_w, dis_w)
        elif dis > 0.0 and dis >= thresh and battery_cfg.max_discharge_w > 0:
            mode = BatteryMode.DISCHARGE
            chg_w = 0
        else:
            mode = BatteryMode.HOLD
            chg_w = 0

        # EV_PAUSE overrides current & lookahead non-CHARGE slots (including EXPORT, and DISCHARGE unless
        # peak-discharge is explicitly profitable & enabled, plus CHARGE when `ev_block_grid_charging=True`).
        if ev_charging and t < ev_horizon_len:
            if mode == BatteryMode.CHARGE and planner_cfg.ev_block_grid_charging:
                if t == 0:
                    ev_blocked_charge_t0 = True
                mode = BatteryMode.EV_PAUSE
                chg_w = 0
                dis_w = 0
            elif mode == BatteryMode.DISCHARGE and t in ev_blocked_dis:
                mode = BatteryMode.EV_PAUSE
                chg_w = 0
                dis_w = 0
            elif mode in {BatteryMode.EXPORT, BatteryMode.HOLD}:
                if t == 0 and planner_cfg.ev_block_grid_charging:
                    ev_blocked_charge_t0 = True
                mode = BatteryMode.EV_PAUSE
                chg_w = 0
                dis_w = 0

        raw_modes.append(mode)
        raw_charge_w.append(chg_w)
        raw_discharge_w.append(dis_w)

    # Anti-fragmentation guard (`min_charge_block_quarters`, default 2):
    # Suppress isolated 1-quarter CHARGE noise spikes (e.g. 02:30 dip) UNLESS:
    #   - already continuing an active CHARGE block (`prev_mode == CHARGE` at t=0),
    #   - balancing_hard, balancing_soft taper, or 1-quarter balancing_soft completion is active, or
    #   - buy price is genuinely negative spot (`p_buy < fixed_buy_floor`).
    # Never merges contiguous CHARGE runs across forward-filled EPEX gaps.
    suppressed_charge_slots: set[int] = set()
    min_chg_q = planner_cfg.min_charge_block_quarters
    if min_chg_q > 1 and not balancing_hard:
        # Snapshot Pass-1 CHARGE indices so a sawtooth night series (e.g. :00 dips 4 quarters apart)
        # is recognized as a multi-quarter charge window rather than erased quarter by quarter.
        initial_charge_slots = {idx for idx, m in enumerate(raw_modes) if m == BatteryMode.CHARGE}
        t = 0
        while t < n:
            if raw_modes[t] != BatteryMode.CHARGE:
                t += 1
                continue
            end_t = t
            while (
                end_t + 1 < n
                and raw_modes[end_t + 1] == BatteryMode.CHARGE
                and end_t not in gap_filled_indices
                and (end_t + 1) not in gap_filled_indices
            ):
                end_t += 1
            run_len = end_t - t + 1
            is_continuing_charge = (t == 0 and prev_mode == BatteryMode.CHARGE)
            is_soft_taper = (t == 0 and soft_taper_active_t0)
            is_soft_completion = balancing_soft and (
                expected_socs[end_t] >= battery_cfg.max_soc_pct - 2.0
                or (soft_balance_target_slot is not None and end_t <= soft_balance_target_slot)
            )
            has_negative_spot = any(slots[k].spot_eur_kwh < 0.0 for k in range(t, end_t + 1))
            saw_win = planner_cfg.charge_sawtooth_window_quarters
            has_nearby_charge = saw_win > 0 and any(
                k in initial_charge_slots and not (t <= k <= end_t)
                for k in range(max(0, t - saw_win), min(n, end_t + saw_win + 1))
            )
            # PLAN-9: Scope `future_peak_after` to the current charge/discharge cycle (stop at full/empty reset)
            cycle_buy_prices: list[float] = []
            for k in range(end_t + 1, n):
                cycle_buy_prices.append(buy_prices[k])
                if (
                    expected_socs[k] >= battery_cfg.max_soc_pct - 0.5
                    or expected_socs[k] <= battery_cfg.min_soc_pct + 0.5
                ):
                    break
            future_peak_after = max(cycle_buy_prices, default=terminal_value + deg)
            has_high_spread = any(
                ((future_peak_after - deg) - (slots[k].buy_eur_kwh / rte))
                >= planner_cfg.single_quarter_charge_min_spread_eur
                for k in range(t, end_t + 1)
            )
            if (
                run_len < min_chg_q
                and not is_continuing_charge
                and not is_soft_taper
                and not is_soft_completion
                and not has_negative_spot
                and not has_nearby_charge
                and not has_high_spread
            ):
                for k in range(t, end_t + 1):
                    # PLAN-8 / PLAN-13: keep EV_PAUSE on suppressed EV-lookahead slots (not HOLD)
                    raw_modes[k] = BatteryMode.EV_PAUSE if (ev_charging and k < ev_horizon_len) else BatteryMode.HOLD
                    raw_charge_w[k] = 0
                    suppressed_charge_slots.add(k)
            t = end_t + 1

    # Helper: forward physical simulation over `raw_modes` so `expected_socs` and per-slot flows
    # stay 100% consistent after each post-processing pass (Pass 1.5, Pass 1.75, Pass 2, Pass 2.5).
    block_pv_charge_slots: set[int] = set()

    def _run_forward_sim() -> tuple[list[float], list[float], list[float], list[float], list[float]]:
        f_c_grid: list[float] = []
        f_c_pv: list[float] = []
        f_d_house: list[float] = []
        f_d_export: list[float] = []
        f_socs: list[float] = []
        e_cur_sim = e_init
        for idx_t in range(n):
            m_t = raw_modes[idx_t]
            headroom_ac_t = max(0.0, e_max - e_cur_sim)
            if headroom_ac_t <= 0.0 or eta_c_low <= 0.0:
                max_ac_in_t = 0.0
            elif headroom_ac_t <= eta_c_low * p_chg_low_sim:
                max_ac_in_t = headroom_ac_t / eta_c_low
            else:
                max_ac_in_t = p_chg_low_sim + (headroom_ac_t - eta_c_low * p_chg_low_sim) / eta_c_high
            if m_t == BatteryMode.CHARGE:
                cap_in_t = min(max_chg_kwh, max_ac_in_t)
                cpv_t = min(lp_pv_surpluses_kwh[idx_t], cap_in_t)
                lp_cg_t = float(c_grid[idx_t])
                setpoint_kwh_t = (raw_charge_w[idx_t] / 1000.0) * _QUARTER_HOURS
                if lp_cg_t > 0.0:
                    # PLAN-10: cap simulated grid charge to rounded Modbus setpoint to eliminate drift
                    cg_t = min(lp_cg_t, max(0.0, setpoint_kwh_t - cpv_t), max(0.0, cap_in_t - cpv_t))
                else:
                    cg_t = min(max(0.0, setpoint_kwh_t - cpv_t), max(0.0, cap_in_t - cpv_t))
                dh_t = 0.0
                de_t = 0.0
            elif m_t == BatteryMode.EXPORT:
                cpv_t = 0.0
                cg_t = 0.0
                max_ac_out_t = (
                    e_cur_sim
                    if e_cur_sim <= p_dis_low_sim
                    else p_dis_low_sim + (e_cur_sim - p_dis_low_sim) / dis_high_factor
                )
                cap_out_t = min(max_dis_kwh, max_ac_out_t)
                dh_t = min(lp_net_loads_kwh[idx_t], cap_out_t)
                lp_exp_t = float(d_exp[idx_t])
                want_exp_t = (
                    lp_exp_t
                    if lp_exp_t > 0.0
                    else max(0.0, (raw_discharge_w[idx_t] / 1000.0) * _QUARTER_HOURS - dh_t)
                )
                de_t = min(want_exp_t, max(0.0, cap_out_t - dh_t))
            elif m_t == BatteryMode.DISCHARGE:
                cg_t = 0.0
                de_t = 0.0
                cpv_t = min(lp_pv_surpluses_kwh[idx_t], max_chg_kwh, max_ac_in_t)
                max_ac_out_t = (
                    e_cur_sim
                    if e_cur_sim <= p_dis_low_sim
                    else p_dis_low_sim + (e_cur_sim - p_dis_low_sim) / dis_high_factor
                )
                dh_t = min(lp_net_loads_kwh[idx_t], max_dis_kwh, max_ac_out_t)
            else:
                # HOLD or EV_PAUSE
                cg_t = 0.0
                dh_t = 0.0
                de_t = 0.0
                allow_pv_t = absorbs_pv_in_hold and (idx_t not in block_pv_charge_slots)
                cpv_t = min(lp_pv_surpluses_kwh[idx_t], max_chg_kwh, max_ac_in_t) if allow_pv_t else 0.0

            c_tot_t = cg_t + cpv_t
            c_lo_t = min(c_tot_t, p_chg_low_sim)
            c_hi_t = max(0.0, c_tot_t - c_lo_t)
            d_tot_t = dh_t + de_t
            d_lo_t = min(d_tot_t, p_dis_low_sim)
            d_hi_t = max(0.0, d_tot_t - d_lo_t)
            e_cur_sim = max(
                0.0,
                min(e_max, e_cur_sim + eta_c_low * c_lo_t + eta_c_high * c_hi_t - d_lo_t - dis_high_factor * d_hi_t),
            )
            f_c_grid.append(cg_t)
            f_c_pv.append(cpv_t)
            f_d_house.append(dh_t)
            f_d_export.append(de_t)
            f_socs.append(battery_cfg.usable_kwh_to_soc(e_cur_sim))
        return f_c_grid, f_c_pv, f_d_house, f_d_export, f_socs

    # PLAN-6: Refresh `expected_socs` BEFORE Pass 1.75 whenever Pass 1.5 suppressed grid-charge slots
    if suppressed_charge_slots:
        _, _, _, _, expected_socs = _run_forward_sim()

    # Pass 1.75: LP-guided PV passthrough (`block_pv_charge` in HOLD via RAM Standby).
    # When the LP explicitly rejected forecasted PV surplus (`c_pv[t] < 0.005`) while headroom exists,
    # block passive PV absorption ONLY when waiting saves >= `pv_passthrough_min_spread_eur` (e.g.
    # morning +€0.12 export before negative midday EPEX, or RTE loss > future buy benefit).
    # For `will_fill_cheaper`, also require a cloud-uncertainty safety buffer (`>= 1.5x` needed AC-in)
    # of cheaper same-day PV surplus so borderline cloudy days keep certain morning solar.
    if (
        planner_cfg.allow_pv_passthrough_hold
        and supports_pv_block_in_hold
        and not balancing_hard
        and not balancing_soft
    ):
        min_pv_spread = planner_cfg.pv_passthrough_min_spread_eur
        min_surplus_ratio = planner_cfg.pv_passthrough_min_surplus_ratio
        min_pv_headroom_kwh = max(0.05, battery_cfg.delta_soc_to_usable_kwh(2.0))
        min_lp_pv_reject_kwh = max(0.002, 0.2 * thresh)
        for t in range(n):
            if raw_modes[t] != BatteryMode.HOLD or t in suppressed_charge_slots:
                continue
            if pv_surpluses_kwh[t] < thresh or float(c_pv[t]) >= min_lp_pv_reject_kwh:
                continue
            e_before_t = e_init if t == 0 else battery_cfg.soc_to_usable_kwh(expected_socs[t - 1])
            headroom_kwh = e_max - e_before_t
            if headroom_kwh < min_pv_headroom_kwh:
                continue
            future_max_buy_t = max(buy_prices[t:], default=buy_prices[t])
            rte_unprofitable = (sell_prices[t] / rte + deg) >= (future_max_buy_t + min_pv_spread)
            needed_ac_in = headroom_kwh / rte
            cheaper_pv_surplus_kwh = sum(
                pv_surpluses_kwh[k]
                for k in range(t + 1, n)
                if local_days[k] == local_days[t]
                and pv_surpluses_kwh[k] >= thresh
                and sell_prices[k] <= (sell_prices[t] - min_pv_spread)
            )
            # PLAN-6: Scope `max_same_day_soc` to the same local day (ignore tomorrow's night charge)
            max_same_day_soc = max(
                (expected_socs[k] for k in range(t, n) if local_days[k] == local_days[t]),
                default=0.0,
            )
            will_fill_cheaper = (
                max_same_day_soc >= battery_cfg.max_soc_pct - 3.0
                and cheaper_pv_surplus_kwh >= (min_surplus_ratio * needed_ac_in)
            )
            if rte_unprofitable or will_fill_cheaper:
                block_pv_charge_slots.add(t)

    # Refresh `expected_socs` via forward simulation BEFORE Pass 2 & Pass 2.5 if Pass 1.75 added PV blocks
    if block_pv_charge_slots:
        _, _, _, _, expected_socs = _run_forward_sim()

    # Second pass: unmask PV-masked HOLD quarters (`net_load < mode_threshold_kwh` and `pv_pred > 0`,
    # or upper-quartile P75 load exceeding PV on a busy day). Never flips suppressed CHARGE spikes,
    # LP-rejected PV passthrough slots, or EXPORT.
    pv_unmasked_slots: set[int] = set()
    extra_unmasked_dis_kwh = 0.0
    for t in range(n):
        if (
            raw_modes[t] == BatteryMode.CHARGE
            or expected_socs[t] >= battery_cfg.max_soc_pct - 0.5
            or expected_socs[t] <= battery_cfg.min_soc_pct + 0.2
        ):
            extra_unmasked_dis_kwh = 0.0
        if raw_modes[t] != BatteryMode.HOLD:
            continue
        if t in suppressed_charge_slots or t in block_pv_charge_slots:
            continue
        p75_can_exceed_pv = (
            slot_load_p75_w_list[t] > slot_load_w_list[t]
            and pv_pred_w_list[t] < slot_load_p75_w_list[t]
            and net_loads_kwh[t] < thresh
        )
        if not ((net_loads_kwh[t] < thresh and pv_pred_w_list[t] > 0.0) or p75_can_exceed_pv):
            continue
        # If battery cannot absorb PV in HOLD (e.g. FORCE_STANDBY), keep sunny PV-surplus quarters in DISCHARGE
        # even when starting from an empty battery (min_soc_pct) or during balancing when PV >= Load (`net_load == 0`).
        force_standby_pv_keep = (not absorbs_pv_in_hold) and (float(c_pv[t]) >= thresh)
        if balancing_hard and t <= hard_balance_end_idx and not (force_standby_pv_keep and lp_net_loads_kwh[t] <= 1e-6):
            continue
        # PLAN-12: Protect soft-balance trajectory up to target slot from cloud-unmask discharge
        if (
            soft_balance_target_slot is not None
            and t <= soft_balance_target_slot
            and not (force_standby_pv_keep and lp_net_loads_kwh[t] <= 1e-6)
        ):
            continue
        # PLAN-13: Never unmask HOLD -> DISCHARGE inside active EV lookahead horizon
        if ev_charging and t < ev_horizon_len:
            continue

        soc_start_t = current_soc_pct if t == 0 else expected_socs[t - 1]
        # PLAN-5: Track cumulative extra discharge from earlier Pass-2 unmasks so we stop at empty battery
        eff_e_start = max(0.0, battery_cfg.soc_to_usable_kwh(soc_start_t) - extra_unmasked_dis_kwh)
        eff_soc_start_t = battery_cfg.usable_kwh_to_soc(eff_e_start)
        if not force_standby_pv_keep and eff_soc_start_t <= battery_cfg.min_soc_pct + 0.5:
            continue

        # Lowest opportunity price of any planned DISCHARGE/EXPORT slot before next CHARGE or empty battery
        future_dis_prices: list[float] = []
        for k in range(t + 1, n):
            if raw_modes[k] == BatteryMode.CHARGE:
                break
            if raw_modes[k] == BatteryMode.DISCHARGE:
                future_dis_prices.append(buy_prices[k])
            elif raw_modes[k] == BatteryMode.EXPORT:
                future_dis_prices.append(sell_prices[k] - planner_cfg.min_arbitrage_margin_eur)
            if expected_socs[k] <= battery_cfg.min_soc_pct + 0.5:
                break

        min_discharge_price = min(future_dis_prices) if future_dis_prices else (terminal_value + deg)
        # Only allow high-SoC opportunistic unmasking when real PV surplus exists now (or follows today)
        # to refill the battery — never drain a 98% battery on a cheap winter noon (PV < Load) before an evening peak.
        has_pv_surplus_refill = lp_pv_surpluses_kwh[t] >= thresh or any(
            lp_pv_surpluses_kwh[k] >= thresh
            for k in range(t + 1, n)
            if local_days[k] == local_days[t]
        )
        high_soc_profitable = (
            eff_soc_start_t >= max(battery_cfg.min_soc_pct, battery_cfg.max_soc_pct - 5.0)
            and has_pv_surplus_refill
            and buy_prices[t] > (sell_prices[t] / rte + deg)
        )
        if buy_prices[t] >= min_discharge_price or high_soc_profitable or force_standby_pv_keep:
            raw_modes[t] = BatteryMode.DISCHARGE
            pv_unmasked_slots.add(t)
            if net_loads_kwh[t] > 0.0:
                extra_unmasked_dis_kwh += min(net_loads_kwh[t], max_dis_kwh)

    # PLAN-15: Refresh `expected_socs` before Pass 2.5 if Pass 2 unmasked any HOLD -> DISCHARGE slots
    if pv_unmasked_slots:
        _, _, _, _, expected_socs = _run_forward_sim()

    # Pass 2.5: Clean slot-0 cutoff hysteresis on HOLD <-> DISCHARGE.
    # Only compares genuine economic boundary slots strictly BEFORE the next CHARGE block or
    # empty battery (`expected_soc <= min_soc + 0.5`), excluding PV-unmasked, PV-surplus,
    # suppressed CHARGE, and EV_PAUSE slots. Skips hysteresis completely if inverted (`max(HOLD) >= min(DIS)`).
    hysteresis_held_t0 = False
    hyst = planner_cfg.mode_hysteresis_eur
    if (
        hyst > 0.0
        and prev_mode in {BatteryMode.HOLD, BatteryMode.DISCHARGE}
        and raw_modes[0] in {BatteryMode.HOLD, BatteryMode.DISCHARGE}
        and raw_modes[0] != prev_mode
        and 0 not in suppressed_charge_slots
        and 0 not in block_pv_charge_slots
        and not ev_charging
        and not balancing_hard
        and not (
            soft_balance_target_slot is not None
            and raw_modes[0] == BatteryMode.HOLD
            and prev_mode == BatteryMode.DISCHARGE
        )
        and not (not absorbs_pv_in_hold and 0 in pv_unmasked_slots)
        and current_soc_pct > battery_cfg.min_soc_pct + 0.5
    ):
        lookahead_end = min(n, 97)  # next 24 hours (naturally bounded by cycle reset below)
        dis_prices: list[float] = []
        hold_prices: list[float] = []
        for k in range(1, lookahead_end):
            if raw_modes[k] in {BatteryMode.CHARGE, BatteryMode.EXPORT}:
                break
            soc_before_k = expected_socs[k - 1]
            if soc_before_k <= battery_cfg.min_soc_pct + 0.5:
                break
            if (
                raw_modes[k] == BatteryMode.EV_PAUSE
                or k in pv_unmasked_slots
                or k in suppressed_charge_slots
                or float(c_pv[k]) >= thresh
            ):
                if expected_socs[k] <= battery_cfg.min_soc_pct + 0.5:
                    break
                continue
            if raw_modes[k] == BatteryMode.DISCHARGE:
                dis_prices.append(buy_prices[k])
            elif raw_modes[k] == BatteryMode.HOLD:
                hold_prices.append(buy_prices[k])
            if expected_socs[k] <= battery_cfg.min_soc_pct + 0.5:
                break

        if dis_prices and hold_prices and max(hold_prices) < min(dis_prices):
            cutoff = 0.5 * (min(dis_prices) + max(hold_prices))
            if abs(buy_prices[0] - cutoff) < hyst:
                raw_modes[0] = prev_mode
                pv_unmasked_slots.discard(0)
                hysteresis_held_t0 = True

    # Final forward physical simulation pass AFTER all post-processing filters (Pass 1.5, 1.75, 2, 2.5, EV_PAUSE)
    # so `expected_socs` and per-slot energy flows are 100% consistent with `raw_modes` (no phantom SoC jumps!).
    sim_c_grid, sim_c_pv, sim_d_house, sim_d_export, sim_expected_socs = _run_forward_sim()

    # PLAN-4 & PLAN-5: Demote orphaned DISCHARGE/EXPORT slots on an already-empty battery back to HOLD
    # (e.g. after Pass 1.5 suppressed an upstream 1q CHARGE or Pass 2 drained remaining SoC).
    demoted_empty = False
    for t in range(n):
        if raw_modes[t] not in {BatteryMode.DISCHARGE, BatteryMode.EXPORT}:
            continue
        soc_start_t = current_soc_pct if t == 0 else sim_expected_socs[t - 1]
        force_standby_pv_keep = (not absorbs_pv_in_hold) and (sim_c_pv[t] >= 1e-4)
        if (
            soc_start_t <= battery_cfg.min_soc_pct + 0.2
            and (sim_d_house[t] + sim_d_export[t]) < 1e-4
            and not force_standby_pv_keep
        ):
            raw_modes[t] = BatteryMode.EV_PAUSE if (ev_charging and t < ev_horizon_len) else BatteryMode.HOLD
            raw_discharge_w[t] = 0
            pv_unmasked_slots.discard(t)
            demoted_empty = True
    if demoted_empty:
        sim_c_grid, sim_c_pv, sim_d_house, sim_d_export, sim_expected_socs = _run_forward_sim()

    expected_socs = sim_expected_socs

    # Sanitize LP shadow prices (`lambda_t`, EUR/kWh AC-out stored in battery at slot t).
    # Suppresses artificial soft-balance slack penalties (e.g. €10/kWh -> None) so external consumers
    # never act on synthetic penalty values, and clamps normal values to `[0.0, max_buy + 0.50]`.
    shadow_cap = max(max(buy_prices, default=0.5), terminal_value) + 0.50
    marginal_values: list[float | None] = []
    for t in range(n):
        raw_v = float(shadow_values[t]) if (not hard_balance_lp_failed and t < len(shadow_values)) else float("nan")
        if math.isfinite(raw_v) and not (balancing_soft and raw_v >= _SOFT_BALANCE_PENALTY_EUR_KWH * 0.9):
            clamped_v = max(0.0, min(shadow_cap, raw_v))
            marginal_values.append(round(clamped_v, 4))
        else:
            marginal_values.append(None)

    # Third pass: compute end-of-contiguous-CHARGE-block target_soc_pct (for Modbus 42011)
    # and generate clear English reason strings for the /schedule widget.
    planned_slots: list[PlannedSlot] = []
    for t in range(n):
        mode = raw_modes[t]
        slot = slots[t]
        soc_start_t = current_soc_pct if t == 0 else expected_socs[t - 1]
        future_peak_buy = max(buy_prices[t:])

        if mode == BatteryMode.CHARGE:
            end_t = t
            while end_t + 1 < n and raw_modes[end_t + 1] == BatteryMode.CHARGE:
                end_t += 1
            block_reaches_full = expected_socs[end_t] >= battery_cfg.max_soc_pct - 2.0
            if (balancing_hard and t <= hard_balance_end_idx) or (t == 0 and soft_taper_active_t0) or block_reaches_full:
                target_soc = battery_cfg.max_soc_pct
            else:
                target_soc = min(battery_cfg.max_soc_pct, math.ceil(expected_socs[end_t]))
                target_soc = max(battery_cfg.min_soc_pct, float(target_soc))
        elif mode == BatteryMode.EXPORT:
            end_t = t
            while end_t + 1 < n and raw_modes[end_t + 1] == BatteryMode.EXPORT:
                end_t += 1
            target_soc = max(battery_cfg.min_soc_pct, float(math.floor(expected_socs[end_t])))
        else:
            target_soc = battery_cfg.max_soc_pct

        # Human-readable reason
        if mode == BatteryMode.EV_PAUSE:
            if (t < ev_horizon_len and planner_cfg.ev_block_grid_charging) or (t == 0 and ev_blocked_charge_t0):
                reason = "EV charging — charging and discharging paused"
            else:
                reason = "EV charging — discharging paused"
        elif mode == BatteryMode.CHARGE:
            if balancing_hard and t <= hard_balance_end_idx:
                reason = f"100% cell balancing active (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif balancing_active and target_soc >= battery_cfg.max_soc_pct - 0.5:
                reason = f"Cheap grid charge + 100% balance (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif balancing_active and soft_balance_target_slot is not None and t <= soft_balance_target_slot:
                reason = f"Cheap grid charge (€ {slot.buy_eur_kwh:.2f}) + 100% balance target"
            elif slot.spot_eur_kwh < 0.0:
                reason = f"Negative EPEX price (€ {slot.buy_eur_kwh:.2f}/kWh) — charging"
            else:
                reason = f"Cheap grid charge (€ {slot.buy_eur_kwh:.2f}) for peak (€ {future_peak_buy:.2f})"
            if two_tier_chg and raw_charge_w[t] > 0:
                reason = f"{reason} @ {raw_charge_w[t]} W"
        elif mode == BatteryMode.EXPORT:
            reason = f"Grid export trading (€ {slot.sell_eur_kwh:.2f}/kWh export)"
            if two_tier_dis and raw_discharge_w[t] > 0:
                reason = f"{reason} @ {raw_discharge_w[t]} W"
        elif mode == BatteryMode.DISCHARGE:
            if t == 0 and hysteresis_held_t0:
                reason = f"Self-consumption — hysteresis (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif t in pv_unmasked_slots:
                if pv_surpluses_kwh[t] > 0.0:
                    reason = f"Self-consumption — PV charging + standby for peak demand (€ {slot.buy_eur_kwh:.2f}/kWh)"
                else:
                    reason = f"Self-consumption — covering peak demand with solar (€ {slot.buy_eur_kwh:.2f}/kWh)"
            else:
                reason = f"Self-consumption — expensive quarter (€ {slot.buy_eur_kwh:.2f}/kWh)"
        else:
            if t == 0 and hysteresis_held_t0:
                reason = f"Hold — hysteresis (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif balancing_hard and t <= hard_balance_end_idx and t in peak_slots:
                reason = f"100% balancing paused — price peak (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif t in block_pv_charge_slots:
                reason = (
                    f"Hold (PV passthrough) — exporting solar (€ {slot.sell_eur_kwh:.2f}/kWh) "
                    "to save room for cheaper hours"
                )
            elif t in suppressed_charge_slots:
                reason = f"Hold — isolated 15m dip suppressed (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif t in gap_filled_indices:
                reason = f"Hold — EPEX price gap (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif sim_c_pv[t] >= thresh:
                reason = "Hold — absorbing free PV surplus"
            elif soc_start_t <= battery_cfg.min_soc_pct + 0.5:
                reason = "Hold — minimum SoC reached"
            else:
                lam_t = marginal_values[t]
                if lam_t is not None:
                    chg_th = max(0.0, rte * lam_t - planner_cfg.min_arbitrage_margin_eur)
                    dis_th = lam_t + deg
                    reason = (
                        f"Hold — value € {lam_t:.2f}/kWh "
                        f"(charge < € {chg_th:.2f}, dis > € {dis_th:.2f})"
                    )
                else:
                    reason = f"Hold — saving battery for pricier hours (€ {future_peak_buy:.2f})"

        planned_slots.append(
            PlannedSlot(
                start_utc=slot.start_utc,
                end_utc=slot.end_utc,
                mode=mode,
                target_charge_w=raw_charge_w[t],
                target_discharge_w=raw_discharge_w[t],
                target_soc_pct=target_soc,
                expected_soc_pct=expected_socs[t],
                price_spot_eur=slot.spot_eur_kwh,
                price_buy_eur=slot.buy_eur_kwh,
                price_sell_eur=slot.sell_eur_kwh,
                pv_pred_w=pv_pred_w_list[t],
                base_load_w=slot_load_w_list[t],
                charge_grid_kwh=sim_c_grid[t],
                charge_pv_kwh=sim_c_pv[t],
                discharge_kwh=sim_d_house[t],
                export_kwh=sim_d_export[t],
                block_pv_charge=(t in block_pv_charge_slots),
                marginal_energy_value_eur_kwh=marginal_values[t],
                is_predicted=slot.is_predicted,
                reason=reason,
            )
        )

    today_local = slots[0].start_utc.astimezone(tz).date()
    expected_solar_spill_today_kwh = sum(
        max(0.0, lp_pv_surpluses_kwh[t] - sim_c_pv[t])
        for t in range(n)
        if slots[t].start_utc.astimezone(tz).date() == today_local
    )

    return PlanResult(
        generated_at=ts_now,
        current_soc_pct=current_soc_pct,
        horizon_quarters=n,
        predicted_quarters=len(predicted_indices),
        tomorrow_available=tomorrow_available,
        terminal_value_eur_kwh=terminal_value,
        balancing_active=balancing_active,
        ev_charging=ev_charging,
        slots=planned_slots,
        marginal_energy_value_eur_kwh=marginal_values[0] if marginal_values else None,
        expected_solar_spill_today_kwh=round(expected_solar_spill_today_kwh, 2),
    )
