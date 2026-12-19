"""Module 2: 36-hour 3-mode Linear Programming planner (SciPy HiGHS).

Models battery energy `e_t` directly in AC-dischargeable kWh over
`[0.0, battery.usable_capacity_kwh]` (default 0..4.70 kWh across 12%..100% SoC):
    e_{t+1} = e_t + RTE * (c_grid_t + c_pv_t) - d_t
This avoids double-counting DoD or `sqrt(RTE)` against `usable_capacity_kwh`.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
from scipy.optimize import linprog
from scipy.sparse import lil_matrix

from venuspilot.config import BatteryConfig, PlannerConfig
from venuspilot.models import (
    BatteryMode,
    CalibrationSnapshot,
    PlannedSlot,
    PlanResult,
    PriceSlot,
    PvForecastSlot,
)

logger = logging.getLogger("venuspilot.planner")

_QUARTER_HOURS = 0.25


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
    allow_grid_export_arbitrage: bool,
    force_full_at_slot: int | None = None,
    soft_full_at_slot: int | None = None,
    soft_balance_penalty: float = 10.0,
    blocked_grid_charge_slots: set[int] | None = None,
    blocked_discharge_slots: set[int] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Solve the quarter-hourly battery dispatch LP via SciPy HiGHS.

    Variables per slot t in 0..N-1 (4*N total, plus optional slack s >= 0 at index 4*N):
      4*t + 0 : c_grid_t  (AC kWh charged from grid)
      4*t + 1 : c_pv_t    (AC kWh charged from own PV surplus)
      4*t + 2 : d_t       (AC kWh discharged to house)
      4*t + 3 : e_{t+1}   (AC-dischargeable kWh in battery at end of slot t)
    """
    n = len(buy_prices)
    has_soft_slack = soft_full_at_slot is not None and 0 <= soft_full_at_slot < n
    num_vars = 4 * n + (1 if has_soft_slack else 0)

    c = np.zeros(num_vars, dtype=float)
    bounds: list[tuple[float, float]] = []
    blocked_chg = blocked_grid_charge_slots or set()
    blocked_dis = blocked_discharge_slots or set()

    for t in range(n):
        idx = 4 * t
        # Objective coefficients (derived by exact substitution of g_imp and g_exp):
        #   g_imp_t = net_load_t - d_t + c_grid_t
        #   g_exp_t = pv_surplus_t - c_pv_t
        # Extra arbitrage safety margin applies ONLY to grid charging (`c_grid`), NOT PV storage.
        c[idx + 0] = buy_prices[t] + min_arbitrage_margin + tie_breaker
        c[idx + 1] = sell_prices[t] + tie_breaker
        c[idx + 2] = degradation - buy_prices[t] + tie_breaker
        c[idx + 3] = 0.0

        c_grid_ub = 0.0 if t in blocked_chg else max_chg_kwh
        # Guard against simultaneous charge + discharge becoming profitable at extreme negative buy prices
        simultaneous_profitable = (
            rte < 1.0
            and (
                (buy_prices[t] + min_arbitrage_margin + tie_breaker) / rte
                + (degradation - buy_prices[t] + tie_breaker)
                <= 0.0
            )
        )
        d_ub = (
            0.0
            if (t in blocked_dis or simultaneous_profitable)
            else (max_dis_kwh if allow_grid_export_arbitrage else min(max_dis_kwh, net_loads_kwh[t]))
        )
        pv_ub = min(max_chg_kwh, pv_surpluses_kwh[t])

        e_lb = 0.0
        if force_full_at_slot is not None and t == force_full_at_slot:
            e_lb = max(0.0, e_max - 0.01)

        bounds.append((0.0, c_grid_ub))    # c_grid_t
        bounds.append((0.0, pv_ub))        # c_pv_t
        bounds.append((0.0, d_ub))         # d_t
        bounds.append((e_lb, e_max))       # e_{t+1}

    # Terminal value on final AC-dischargeable energy e_N
    c[4 * (n - 1) + 3] = -terminal_value

    if has_soft_slack:
        c[4 * n] = soft_balance_penalty
        bounds.append((0.0, e_max))

    # Equality constraints: energy balance per slot t
    #   e_{t+1} - e_t - rte * c_grid_t - rte * c_pv_t + d_t = 0
    a_eq = lil_matrix((n, num_vars), dtype=float)
    b_eq = np.zeros(n, dtype=float)
    for t in range(n):
        idx = 4 * t
        a_eq[t, idx + 0] = -rte
        a_eq[t, idx + 1] = -rte
        a_eq[t, idx + 2] = 1.0
        a_eq[t, idx + 3] = 1.0
        if t == 0:
            b_eq[t] = e_init
        else:
            a_eq[t, 4 * (t - 1) + 3] = -1.0
            b_eq[t] = 0.0

    # Inequality constraints:
    #   Rows 0..n-1: c_grid_t + c_pv_t <= max_chg_kwh
    #   Row n (if soft balance): -e_{t*+1} - s <= -(e_max - 0.01)  <=>  e_{t*+1} + s >= e_max - 0.01
    num_ub = n + (1 if has_soft_slack else 0)
    a_ub = lil_matrix((num_ub, num_vars), dtype=float)
    b_ub = np.zeros(num_ub, dtype=float)
    for t in range(n):
        idx = 4 * t
        a_ub[t, idx + 0] = 1.0
        a_ub[t, idx + 1] = 1.0
        b_ub[t] = max_chg_kwh
    if has_soft_slack and soft_full_at_slot is not None:
        a_ub[n, 4 * soft_full_at_slot + 3] = -1.0
        a_ub[n, 4 * n] = -1.0
        b_ub[n] = -max(0.0, e_max - 0.01)

    res = linprog(
        c,
        A_ub=a_ub.tocsc(),
        b_ub=b_ub,
        A_eq=a_eq.tocsc(),
        b_eq=b_eq,
        bounds=bounds,
        method="highs",
    )
    if not res.success or res.x is None:
        raise RuntimeError(f"LP solver failed: {res.message}")

    x = res.x[: 4 * n]
    c_grid = x[0::4]
    c_pv = x[1::4]
    d = x[2::4]
    e_next = x[3::4]
    return c_grid, c_pv, d, e_next


def _pick_soft_balance_slot(
    buy_prices: list[float],
    pv_surpluses_kwh: list[float],
    e_init: float,
    e_max: float,
    max_chg_kwh: float,
    rte: float,
) -> int | None:
    """Choose the optimal target slot index for soft 100% balance (using slack if horizon is short)."""
    n = len(buy_prices)
    if n == 0:
        return None
    needed_ac_kwh = max(0.0, e_max - e_init)
    if needed_ac_kwh <= 0.02:
        return 0

    max_gain_per_slot = max_chg_kwh * rte
    if max_gain_per_slot <= 0.0:
        return None

    min_slots = math.ceil(needed_ac_kwh / max_gain_per_slot)
    if min_slots > n:
        # Short horizon: aim as close to 100% as possible at end-of-horizon via slack `s >= 0`
        return n - 1

    # Prefer balancing right after the cheapest slots (solar surplus treated as cheap)
    effective_costs = [
        (buy_prices[t] * 0.5 if pv_surpluses_kwh[t] >= 0.05 else buy_prices[t], t)
        for t in range(n)
    ]
    cheapest = sorted(effective_costs)[:min_slots]
    last_cheap_idx = max(idx for _, idx in cheapest)
    return max(min_slots - 1, last_cheap_idx)


def _identify_peak_slots(
    slots: list[PriceSlot],
    *,
    tz_name: str = "Europe/Amsterdam",
) -> set[int]:
    """Identify expensive peak quarters (top quartile of the local day, strictly above mean).

    Flat-price days return an empty set so hard 14-day balancing is never stuck paused.
    """
    if len(slots) < 2:
        return set()

    tz = ZoneInfo(tz_name)
    day_groups: dict[str, list[int]] = {}
    for idx, slot in enumerate(slots):
        day_key = slot.start_utc.astimezone(tz).strftime("%Y-%m-%d")
        day_groups.setdefault(day_key, []).append(idx)

    all_prices = [s.buy_eur_kwh for s in slots]
    peaks: set[int] = set()
    for indices in day_groups.values():
        ref_prices = [slots[i].buy_eur_kwh for i in indices] if len(indices) >= 8 else all_prices
        p75 = float(np.percentile(ref_prices, 75))
        avg = float(np.mean(ref_prices))
        for i in indices:
            price = slots[i].buy_eur_kwh
            if price >= p75 and price > avg + 0.005:
                peaks.add(i)
    return peaks


def build_plan(
    *,
    price_slots: list[PriceSlot],
    pv_forecast: dict[datetime, PvForecastSlot],
    current_soc_pct: float,
    calibration: CalibrationSnapshot,
    battery_cfg: BatteryConfig,
    planner_cfg: PlannerConfig,
    ev_charging: bool = False,
    balancing_soft: bool = False,
    balancing_hard: bool = False,
    tomorrow_available: bool = True,
    tz_name: str = "Europe/Amsterdam",
    now_utc: datetime | None = None,
) -> PlanResult:
    """Compute the optimal 3-mode strategic schedule over available quarter-hours.

    - Before ~13:05 CET (`tomorrow_available=False`), plans strictly over remaining
      slots of today + conservative terminal value based on today's average buy price.
    - Applies `EV-PAUZE` on the current active period when `ev_charging=True` and the
      slot is not `LADEN`.
    - Sets per-slot `target_soc_pct` to the end-of-block target SoC for `LADEN`
      (and 100% during balancing) so Modbus `42011` acts as a crash safety net.
    """
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    slots = price_slots[: planner_cfg.horizon_quarters]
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

    base_load_w = calibration.base_load_w
    base_load_kwh = (base_load_w / 1000.0) * _QUARTER_HOURS
    pv_pred_w_list: list[float] = []
    net_loads_kwh: list[float] = []
    pv_surpluses_kwh: list[float] = []

    for s in slots:
        raw_pv = pv_forecast[s.start_utc].raw_w if s.start_utc in pv_forecast else 0.0
        pv_w = max(0.0, raw_pv * calibration.pv_factor)
        pv_kwh = (pv_w / 1000.0) * _QUARTER_HOURS
        pv_pred_w_list.append(pv_w)
        net_loads_kwh.append(max(0.0, base_load_kwh - pv_kwh))
        pv_surpluses_kwh.append(max(0.0, pv_kwh - base_load_kwh))

    e_max = battery_cfg.usable_capacity_kwh
    e_init = battery_cfg.soc_to_usable_kwh(current_soc_pct)
    max_chg_kwh = (battery_cfg.max_charge_w / 1000.0) * _QUARTER_HOURS
    max_dis_kwh = (battery_cfg.max_discharge_w / 1000.0) * _QUARTER_HOURS
    rte = calibration.measured_rte
    deg = battery_cfg.degradation_eur_per_kwh

    # Conservative terminal value based on average all-in buy price minus wear cost.
    # Prevents dumping energy at end-of-horizon without triggering spurious grid charging.
    avg_buy = float(np.mean(buy_prices))
    terminal_value = max(0.0, avg_buy - deg)

    # Solve unconstrained base LP first
    c_grid, c_pv, d, e_next = _solve_lp(
        buy_prices=buy_prices,
        sell_prices=sell_prices,
        net_loads_kwh=net_loads_kwh,
        pv_surpluses_kwh=pv_surpluses_kwh,
        e_init=e_init,
        e_max=e_max,
        max_chg_kwh=max_chg_kwh,
        max_dis_kwh=max_dis_kwh,
        rte=rte,
        degradation=deg,
        min_arbitrage_margin=planner_cfg.min_arbitrage_margin_eur,
        tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
        terminal_value=terminal_value,
        allow_grid_export_arbitrage=planner_cfg.allow_grid_export_arbitrage,
    )

    balancing_active = False
    peak_slots: set[int] = set()
    hard_balance_end_idx: int = -1

    if balancing_hard:
        # Hard balance (>=14d): charge to 100%, but pause in NEUTRAAL during price peaks
        # (no grid-charging and no discharging on peaks so progress toward 100% is kept).
        balancing_active = True
        peak_slots = _identify_peak_slots(slots, tz_name=tz_name)
        non_peak_indices = [i for i in range(n) if i not in peak_slots]
        min_slots = (
            math.ceil(max(0.0, e_max - e_init) / (max_chg_kwh * rte))
            if max_chg_kwh * rte > 0
            else 0
        )
        if min_slots == 0:
            hard_balance_end_idx = 0
        elif len(non_peak_indices) >= min_slots:
            hard_balance_end_idx = non_peak_indices[min_slots - 1]
            # Block discharging up through balance completion & block grid-charging on peaks
            blocked_dis = set(range(hard_balance_end_idx + 1)) | peak_slots
            try:
                c_grid, c_pv, d, e_next = _solve_lp(
                    buy_prices=buy_prices,
                    sell_prices=sell_prices,
                    net_loads_kwh=net_loads_kwh,
                    pv_surpluses_kwh=pv_surpluses_kwh,
                    e_init=e_init,
                    e_max=e_max,
                    max_chg_kwh=max_chg_kwh,
                    max_dis_kwh=max_dis_kwh,
                    rte=rte,
                    degradation=deg,
                    min_arbitrage_margin=planner_cfg.min_arbitrage_margin_eur,
                    tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
                    terminal_value=terminal_value,
                    allow_grid_export_arbitrage=planner_cfg.allow_grid_export_arbitrage,
                    force_full_at_slot=hard_balance_end_idx,
                    blocked_grid_charge_slots=peak_slots,
                    blocked_discharge_slots=blocked_dis,
                )
            except RuntimeError as exc:
                logger.warning("Hard-balance constrained LP failed (%s); applying direct peak-aware balance", exc)
        else:
            # Horizon shorter than needed to finish 100%: charge on all non-peak slots, hold on peaks
            hard_balance_end_idx = n - 1
            try:
                c_grid, c_pv, d, e_next = _solve_lp(
                    buy_prices=buy_prices,
                    sell_prices=sell_prices,
                    net_loads_kwh=net_loads_kwh,
                    pv_surpluses_kwh=pv_surpluses_kwh,
                    e_init=e_init,
                    e_max=e_max,
                    max_chg_kwh=max_chg_kwh,
                    max_dis_kwh=max_dis_kwh,
                    rte=rte,
                    degradation=deg,
                    min_arbitrage_margin=0.0,
                    tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
                    terminal_value=max(buy_prices) / max(rte, 0.5) + 1.0,
                    allow_grid_export_arbitrage=planner_cfg.allow_grid_export_arbitrage,
                    blocked_grid_charge_slots=peak_slots,
                    blocked_discharge_slots=set(range(n)),
                )
            except RuntimeError as exc:
                logger.warning("Short-horizon hard-balance LP failed (%s); keeping base plan", exc)
    elif balancing_soft:
        # Soft balance (7..13d): only constrain if base plan does not already reach 99.5% SoC
        max_planned_soc = max(battery_cfg.usable_kwh_to_soc(float(e)) for e in e_next)
        if max_planned_soc < battery_cfg.max_soc_pct - 0.5:
            bal_slot = _pick_soft_balance_slot(
                buy_prices, pv_surpluses_kwh, e_init, e_max, max_chg_kwh, rte
            )
            if bal_slot is not None:
                needed_ac = max(0.0, e_max - e_init)
                short_horizon = (max_chg_kwh * rte > 0) and (math.ceil(needed_ac / (max_chg_kwh * rte)) > n)
                soft_blocked_chg = _identify_peak_slots(slots, tz_name=tz_name) if short_horizon else None
                try:
                    c_grid, c_pv, d, e_next = _solve_lp(
                        buy_prices=buy_prices,
                        sell_prices=sell_prices,
                        net_loads_kwh=net_loads_kwh,
                        pv_surpluses_kwh=pv_surpluses_kwh,
                        e_init=e_init,
                        e_max=e_max,
                        max_chg_kwh=max_chg_kwh,
                        max_dis_kwh=max_dis_kwh,
                        rte=rte,
                        degradation=deg,
                        min_arbitrage_margin=planner_cfg.min_arbitrage_margin_eur,
                        tie_breaker=planner_cfg.tie_breaker_eur_per_kwh,
                        terminal_value=terminal_value,
                        allow_grid_export_arbitrage=planner_cfg.allow_grid_export_arbitrage,
                        soft_full_at_slot=bal_slot,
                        soft_balance_penalty=10.0,
                        blocked_grid_charge_slots=soft_blocked_chg,
                    )
                    balancing_active = True
                except RuntimeError as exc:
                    logger.warning("Soft-balance LP failed (%s); keeping base plan", exc)
        else:
            balancing_active = True

    # First pass: classify each quarter into raw mode + charge power
    thresh = planner_cfg.mode_threshold_kwh
    peak_buy = max(buy_prices)
    raw_modes: list[BatteryMode] = []
    raw_charge_w: list[int] = []
    expected_socs: list[float] = [battery_cfg.usable_kwh_to_soc(float(e)) for e in e_next]

    for t in range(n):
        cg = float(c_grid[t])
        cpv = float(c_pv[t])
        dis = float(d[t])

        if balancing_hard and t == 0:
            if t in peak_slots:
                mode = BatteryMode.NEUTRAAL
                chg_w = 0
            else:
                mode = BatteryMode.LADEN
                chg_w = battery_cfg.round_power_w(battery_cfg.max_charge_w, battery_cfg.max_charge_w)
        elif (
            balancing_soft
            and t == 0
            and current_soc_pct >= 99.0
            and pv_surpluses_kwh[0] * 4000.0 <= 100.0
            and 0 not in _identify_peak_slots(slots, tz_name=tz_name)
        ):
            # Hold LADEN at >=99% SoC so BalanceMonitor can finish its 10-min CV taper
            mode = BatteryMode.LADEN
            chg_w = battery_cfg.round_power_w(battery_cfg.max_charge_w, battery_cfg.max_charge_w)
        elif balancing_hard and t <= hard_balance_end_idx and t in peak_slots:
            mode = BatteryMode.NEUTRAAL
            chg_w = 0
        elif cg >= thresh:
            mode = BatteryMode.LADEN
            needed_w = (cg + cpv) / _QUARTER_HOURS * 1000.0
            chg_w = battery_cfg.round_power_w(needed_w, battery_cfg.max_charge_w)
            chg_w = max(battery_cfg.power_step_w, chg_w)
        elif dis >= thresh:
            mode = BatteryMode.ONTLADEN
            chg_w = 0
        else:
            mode = BatteryMode.NEUTRAAL
            chg_w = 0

        # EV-PAUZE overrides current non-LADEN slot when EV charger is active
        if ev_charging and t == 0 and mode != BatteryMode.LADEN:
            mode = BatteryMode.EV_PAUZE

        raw_modes.append(mode)
        raw_charge_w.append(chg_w)

    # Second pass: unmask PV-masked NEUTRAAL quarters (`net_load < mode_threshold_kwh` and `pv_pred > 0`).
    # In ONTLADEN (self-consumption + AstraMeter), excess PV is STILL absorbed for free, while real
    # evening/appliance spikes above flat P25 base_load get covered instead of drawing expensive grid power.
    pv_unmasked_slots: set[int] = set()
    for t in range(n):
        if raw_modes[t] != BatteryMode.NEUTRAAL:
            continue
        if not (net_loads_kwh[t] < thresh and pv_pred_w_list[t] > 0.0):
            continue
        if balancing_hard and t <= hard_balance_end_idx and t in peak_slots:
            continue
        if ev_charging and t == 0:
            continue

        soc_start_t = current_soc_pct if t == 0 else expected_socs[t - 1]
        if soc_start_t <= battery_cfg.min_soc_pct + 0.5:
            continue

        # Lowest buy price of any planned ONTLADEN slot before next LADEN or empty battery
        future_dis_prices: list[float] = []
        for k in range(t + 1, n):
            if raw_modes[k] == BatteryMode.LADEN:
                break
            if raw_modes[k] == BatteryMode.ONTLADEN:
                future_dis_prices.append(buy_prices[k])
            if expected_socs[k] <= battery_cfg.min_soc_pct + 0.5:
                break

        min_discharge_price = min(future_dis_prices) if future_dis_prices else (terminal_value + deg)
        high_soc_profitable = (
            soc_start_t >= 95.0
            and buy_prices[t] > (sell_prices[t] / rte + deg)
        )
        if buy_prices[t] >= min_discharge_price or high_soc_profitable:
            raw_modes[t] = BatteryMode.ONTLADEN
            pv_unmasked_slots.add(t)

    # Third pass: compute end-of-contiguous-LADEN-block target_soc_pct (for Modbus 42011)
    # and generate clear Dutch reason strings for the /schedule widget.
    planned_slots: list[PlannedSlot] = []
    for t in range(n):
        mode = raw_modes[t]
        slot = slots[t]

        if mode == BatteryMode.LADEN:
            if balancing_active:
                target_soc = battery_cfg.max_soc_pct
            else:
                end_t = t
                while end_t + 1 < n and raw_modes[end_t + 1] == BatteryMode.LADEN:
                    end_t += 1
                target_soc = min(battery_cfg.max_soc_pct, math.ceil(expected_socs[end_t]))
                target_soc = max(battery_cfg.min_soc_pct, float(target_soc))
        else:
            target_soc = battery_cfg.max_soc_pct

        # Human-readable reason
        if mode == BatteryMode.EV_PAUZE:
            reason = "EV laadt — ontladen gepauzeerd"
        elif mode == BatteryMode.LADEN:
            if balancing_hard:
                reason = f"100%-balancering actief (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif balancing_active and target_soc >= 99.5:
                reason = f"Goedkoop netladen + 100%-balans (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif slot.spot_eur_kwh < 0.0:
                reason = f"Negatieve EPEX-prijs (€ {slot.buy_eur_kwh:.2f}/kWh) — laden"
            else:
                reason = f"Goedkoop netladen (€ {slot.buy_eur_kwh:.2f}) voor piek (€ {peak_buy:.2f})"
        elif mode == BatteryMode.ONTLADEN:
            if t in pv_unmasked_slots:
                reason = f"Zelfconsumptie — piekvraag dekken bij zon (€ {slot.buy_eur_kwh:.2f}/kWh)"
            else:
                reason = f"Zelfconsumptie — duur kwartier (€ {slot.buy_eur_kwh:.2f}/kWh)"
        else:
            if balancing_hard and t <= hard_balance_end_idx and t in peak_slots:
                reason = f"100%-balancering gepauzeerd — prijspiek (€ {slot.buy_eur_kwh:.2f}/kWh)"
            elif float(c_pv[t]) >= thresh:
                reason = "Hold — PV-overschot gratis opvangen"
            elif current_soc_pct <= battery_cfg.min_soc_pct + 0.5 and t == 0:
                reason = "Hold — minimum SoC bereikt"
            else:
                reason = f"Hold — accu bewaren voor duurdere uren (€ {peak_buy:.2f})"

        planned_slots.append(
            PlannedSlot(
                start_utc=slot.start_utc,
                end_utc=slot.end_utc,
                mode=mode,
                target_charge_w=raw_charge_w[t],
                target_soc_pct=target_soc,
                expected_soc_pct=expected_socs[t],
                price_spot_eur=slot.spot_eur_kwh,
                price_buy_eur=slot.buy_eur_kwh,
                price_sell_eur=slot.sell_eur_kwh,
                pv_pred_w=pv_pred_w_list[t],
                base_load_w=base_load_w,
                charge_grid_kwh=float(c_grid[t]),
                charge_pv_kwh=float(c_pv[t]),
                discharge_kwh=float(d[t]),
                reason=reason,
            )
        )

    return PlanResult(
        generated_at=ts_now,
        current_soc_pct=current_soc_pct,
        horizon_quarters=n,
        tomorrow_available=tomorrow_available,
        terminal_value_eur_kwh=terminal_value,
        balancing_active=balancing_active,
        ev_charging=ev_charging,
        slots=planned_slots,
    )
