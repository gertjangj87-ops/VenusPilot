"""Offline regret analysis on real SQLite `telemetry_15m` data.

Compares what VenusPilot achieved (both simulated planned modes — useful already in
Shadow Mode — and actual metered `batt_ac_avg_w` when running live) against:
  1. Dumb 24/7 self-consumption (always DISCHARGE)
  2. Perfect-foresight LP oracle (`_solve_lp` with exact actual house load, actual PV,
     and actual EPEX prices over the full period, respecting EV_PAUSE discharge blocks)

Read-only diagnostic tool with zero impact on the 24/7 live controller.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from venuspilot.core.calibration import _finite_float
from venuspilot.adapters.prices.tariffs import is_daylight_utc
from venuspilot.core.config import BatteryConfig, CalibrationConfig, Settings
from venuspilot.core.models import BatteryMode
from venuspilot.core.planner import _solve_lp
from venuspilot.core.storage import Storage, _parse_iso

_QUARTER_HOURS = 0.25


@dataclass
class _QuarterPoint:
    slot_start_utc: datetime
    local_day: str
    local_hour: int
    buy_eur: float
    sell_eur: float
    house_load_w: float
    pv_actual_w: float
    pv_forecast_raw_w: float | None
    batt_ac_actual_w: float | None
    soc_start_pct: float | None
    soc_end_pct: float | None
    ev_charging: bool
    planned_mode: BatteryMode


@dataclass
class StrategyTotals:
    gross_savings_eur: float
    net_savings_eur: float
    charged_kwh: float
    discharged_kwh: float
    end_soc_pct: float


@dataclass
class RegretReport:
    days_requested: int
    days_analyzed: int
    days_skipped: int
    quarters_analyzed: int
    degradation_eur_per_kwh: float
    rte_used: float
    start_soc_pct: float
    terminal_value_eur_kwh: float
    dumb: StrategyTotals
    planned: StrategyTotals
    oracle: StrategyTotals
    live_actual: StrategyTotals | None
    regret_planned_net_eur: float
    regret_live_net_eur: float | None
    oracle_capture_pct: float | None
    pv_mae_w: float | None
    pv_bias_w: float | None
    block_load_actual_w: dict[str, float] = field(default_factory=dict)
    block_load_profile_w: dict[str, float] = field(default_factory=dict)


def _parse_mode(raw: str | None) -> BatteryMode:
    if not raw:
        return BatteryMode.DISCHARGE
    cleaned = raw.removeprefix("SHADOW:").strip().upper()
    try:
        return BatteryMode(cleaned)
    except ValueError:
        return BatteryMode.DISCHARGE


def _extract_quarter_points(
    rows: list[dict[str, Any]],
    *,
    tz: ZoneInfo,
    estimate_pv_from_forecast: bool = False,
    pv_factor: float = 0.85,
    latitude: float = 52.10,
    longitude: float = 5.10,
) -> tuple[list[_QuarterPoint], int, int]:
    """Reconstruct valid actual house load & PV per quarter grouped by local day.

    Keeps local days with >= 72 valid quarters (~75% coverage) so partial/outage days
    do not skew the regret comparison.
    """
    by_day: dict[str, list[_QuarterPoint]] = defaultdict(list)

    for row in rows:
        ts_str = row.get("slot_start")
        dt_utc = _parse_iso(ts_str) if isinstance(ts_str, str) else None
        if dt_utc is None:
            continue
        buy = _finite_float(row.get("price_buy_eur"))
        sell = _finite_float(row.get("price_sell_eur"))
        grid_w = _finite_float(row.get("grid_avg_w"))
        if buy is None or sell is None or grid_w is None:
            continue

        dt_local = dt_utc.astimezone(tz)
        local_day = dt_local.strftime("%Y-%m-%d")
        local_hr = dt_local.hour

        pv_raw = _finite_float(row.get("pv_forecast_raw_w"))
        pv_act = _finite_float(row.get("pv_actual_w"))
        if pv_act is None:
            # Treat missing PV as 0 W at night (astronomical night or raw forecast < 20 W)
            if (pv_raw is not None and pv_raw < 20.0) or not is_daylight_utc(
                dt_utc, latitude=latitude, longitude=longitude
            ):
                pv_act_eff = 0.0
            elif estimate_pv_from_forecast and pv_raw is not None:
                pv_act_eff = max(0.0, pv_raw * pv_factor)
            else:
                # Daytime missing pv_actual -> skip quarter (cannot reconstruct true house load)
                continue
        else:
            pv_act_eff = max(0.0, pv_act)

        batt_w = _finite_float(row.get("batt_ac_avg_w"))
        batt_eff = batt_w if batt_w is not None else 0.0
        house_w = max(0.0, grid_w + pv_act_eff - batt_eff)

        soc_start = _finite_float(row.get("soc_start_pct"))
        soc_end = _finite_float(row.get("soc_end_pct"))
        planned_raw = row.get("planned_mode") or row.get("actual_mode")
        mode = _parse_mode(planned_raw if isinstance(planned_raw, str) else None)

        by_day[local_day].append(
            _QuarterPoint(
                slot_start_utc=dt_utc,
                local_day=local_day,
                local_hour=local_hr,
                buy_eur=buy,
                sell_eur=sell,
                house_load_w=house_w,
                pv_actual_w=pv_act_eff,
                pv_forecast_raw_w=pv_raw,
                batt_ac_actual_w=batt_w,
                soc_start_pct=soc_start,
                soc_end_pct=soc_end,
                ev_charging=bool(row.get("ev_charging")),
                planned_mode=mode,
            )
        )

    valid_points: list[_QuarterPoint] = []
    days_analyzed = 0
    days_skipped = 0
    for day in sorted(by_day.keys()):
        pts = sorted(by_day[day], key=lambda p: p.slot_start_utc)
        y, m, d = (int(x) for x in day.split("-"))
        d_start = datetime(y, m, d, 0, 0, tzinfo=tz).astimezone(timezone.utc)
        d_end = (datetime(y, m, d, 0, 0, tzinfo=tz) + timedelta(days=1)).astimezone(timezone.utc)
        expected_q = max(1, int(round((d_end - d_start).total_seconds() / 900.0)))
        min_day_q = int(0.75 * expected_q)
        if len(pts) >= min_day_q:
            days_analyzed += 1
            valid_points.extend(pts)
        else:
            days_skipped += 1

    return valid_points, days_analyzed, days_skipped


def _simulate_modes(
    points: list[_QuarterPoint],
    *,
    modes: list[BatteryMode],
    battery_cfg: BatteryConfig,
    rte: float,
    degradation: float,
    start_soc_pct: float,
    terminal_value: float,
) -> StrategyTotals:
    """Replay a sequence of BatteryMode commands on actual house load & PV."""
    e_max = battery_cfg.usable_capacity_kwh
    e_init = battery_cfg.soc_to_usable_kwh(start_soc_pct)
    e = e_init
    max_chg_kwh = (battery_cfg.max_charge_w / 1000.0) * _QUARTER_HOURS
    max_dis_kwh = (battery_cfg.max_discharge_w / 1000.0) * _QUARTER_HOURS
    chg_low_kwh = min(battery_cfg.charge_low_tier_w, battery_cfg.max_charge_w) / 1000.0 * _QUARTER_HOURS
    dis_low_kwh = min(battery_cfg.discharge_low_tier_w, battery_cfg.max_discharge_w) / 1000.0 * _QUARTER_HOURS
    eta_c_low = rte
    eta_c_high = max(0.50, rte - battery_cfg.charge_high_tier_rte_penalty)
    dis_high_factor = 1.0 / max(0.50, 1.0 - battery_cfg.discharge_high_tier_rte_penalty)

    gross_savings = 0.0
    total_chg = 0.0
    total_dis = 0.0

    for pt, mode in zip(points, modes, strict=True):
        load_kwh = (pt.house_load_w / 1000.0) * _QUARTER_HOURS
        pv_kwh = (pt.pv_actual_w / 1000.0) * _QUARTER_HOURS
        net_load = max(0.0, load_kwh - pv_kwh)
        pv_surplus = max(0.0, pv_kwh - load_kwh)

        c_grid = 0.0
        c_pv = 0.0
        dis_house = 0.0
        dis_export = 0.0
        room_e = max(0.0, e_max - e)
        in_low_cap = min(chg_low_kwh, room_e / eta_c_low)
        rem_room_e = max(0.0, room_e - in_low_cap * eta_c_low)
        in_high_cap = min(max(0.0, max_chg_kwh - chg_low_kwh), rem_room_e / eta_c_high)
        room_ac_in = in_low_cap + in_high_cap

        out_low_cap = min(dis_low_kwh, e)
        rem_e = max(0.0, e - out_low_cap)
        out_high_cap = min(max(0.0, max_dis_kwh - dis_low_kwh), rem_e / dis_high_factor)
        avail_ac_out = out_low_cap + out_high_cap

        if mode == BatteryMode.CHARGE:
            total_in = min(max_chg_kwh, room_ac_in)
            c_pv = min(pv_surplus, total_in)
            c_grid = max(0.0, total_in - c_pv)
        elif mode == BatteryMode.EXPORT:
            total_out = min(max_dis_kwh, avail_ac_out)
            dis_house = min(net_load, total_out)
            dis_export = max(0.0, total_out - dis_house)
        elif mode == BatteryMode.DISCHARGE:
            if pv_surplus > 0.0:
                c_pv = min(pv_surplus, max_chg_kwh, room_ac_in)
            elif net_load > 0.0:
                dis_house = min(net_load, max_dis_kwh, avail_ac_out)
        else:
            # HOLD or EV_PAUSE: blocks discharging, still absorbs PV surplus
            if pv_surplus > 0.0:
                c_pv = min(pv_surplus, max_chg_kwh, room_ac_in)

        chg_tot = c_grid + c_pv
        dis_tot = dis_house + dis_export
        chg_low = min(chg_tot, chg_low_kwh)
        chg_high = max(0.0, chg_tot - chg_low)
        dis_low = min(dis_tot, dis_low_kwh)
        dis_high = max(0.0, dis_tot - dis_low)
        e = max(
            0.0,
            min(
                e_max,
                e + chg_low * eta_c_low + chg_high * eta_c_high - (dis_low + dis_high * dis_high_factor),
            ),
        )
        total_chg += chg_tot
        total_dis += dis_tot
        # Exact bill savings vs no battery (same convention as planner LP objective)
        gross_savings += (
            dis_house * pt.buy_eur
            + dis_export * pt.sell_eur
            - c_grid * pt.buy_eur
            - c_pv * pt.sell_eur
        )

    # Value change in stored energy at identical terminal value for fair comparison
    gross_adj = gross_savings + (e - e_init) * terminal_value
    net_adj = gross_adj - total_dis * degradation
    return StrategyTotals(
        gross_savings_eur=round(gross_adj, 2),
        net_savings_eur=round(net_adj, 2),
        charged_kwh=round(total_chg, 2),
        discharged_kwh=round(total_dis, 2),
        end_soc_pct=round(battery_cfg.usable_kwh_to_soc(e), 1),
    )


def _compute_live_actual_totals(
    points: list[_QuarterPoint],
    *,
    battery_cfg: BatteryConfig,
    degradation: float,
    start_soc_pct: float,
    terminal_value: float,
) -> StrategyTotals | None:
    """Compute actual realized savings directly from metered `batt_ac_avg_w` (live mode only)."""
    if not points:
        return None
    active_samples = [p for p in points if p.batt_ac_actual_w is not None and abs(p.batt_ac_actual_w) >= 25.0]
    if not active_samples:
        return None

    gross = 0.0
    total_chg = 0.0
    total_dis = 0.0
    last_soc = start_soc_pct

    for pt in points:
        if pt.soc_end_pct is not None:
            last_soc = pt.soc_end_pct
        if pt.batt_ac_actual_w is None:
            continue
        batt_w = pt.batt_ac_actual_w
        if batt_w < 0.0:
            dis = abs(batt_w) * _QUARTER_HOURS / 1000.0
            total_dis += dis
            net_load_kwh = max(0.0, (pt.house_load_w - pt.pv_actual_w) * _QUARTER_HOURS / 1000.0)
            dis_house = min(dis, net_load_kwh)
            dis_export = max(0.0, dis - dis_house)
            gross += dis_house * pt.buy_eur + dis_export * pt.sell_eur
        elif batt_w > 0.0:
            chg = batt_w * _QUARTER_HOURS / 1000.0
            total_chg += chg
            pv_surplus_kwh = max(0.0, (pt.pv_actual_w - pt.house_load_w) * _QUARTER_HOURS / 1000.0)
            c_pv = min(chg, pv_surplus_kwh)
            c_grid = max(0.0, chg - c_pv)
            gross -= c_grid * pt.buy_eur + c_pv * pt.sell_eur

    e_init = battery_cfg.soc_to_usable_kwh(start_soc_pct)
    e_end = battery_cfg.soc_to_usable_kwh(last_soc)
    gross_adj = gross + (e_end - e_init) * terminal_value
    net_adj = gross_adj - total_dis * degradation
    return StrategyTotals(
        gross_savings_eur=round(gross_adj, 2),
        net_savings_eur=round(net_adj, 2),
        charged_kwh=round(total_chg, 2),
        discharged_kwh=round(total_dis, 2),
        end_soc_pct=round(last_soc, 1),
    )


def _split_contiguous_day_segments(points: list[_QuarterPoint]) -> list[list[_QuarterPoint]]:
    """Split quarter points into contiguous local-day segments so skipped outage days do not teleport SoC."""
    if not points:
        return []
    segments: list[list[_QuarterPoint]] = [[points[0]]]
    for pt in points[1:]:
        prev_day = datetime.strptime(segments[-1][-1].local_day, "%Y-%m-%d").date()
        cur_day = datetime.strptime(pt.local_day, "%Y-%m-%d").date()
        if (cur_day - prev_day).days > 1:
            segments.append([pt])
        else:
            segments[-1].append(pt)
    return segments


def _sum_totals(parts: list[StrategyTotals]) -> StrategyTotals:
    return StrategyTotals(
        gross_savings_eur=round(sum(p.gross_savings_eur for p in parts), 2),
        net_savings_eur=round(sum(p.net_savings_eur for p in parts), 2),
        charged_kwh=round(sum(p.charged_kwh for p in parts), 2),
        discharged_kwh=round(sum(p.discharged_kwh for p in parts), 2),
        end_soc_pct=parts[-1].end_soc_pct,
    )


def run_regret_analysis(
    storage: Storage,
    settings: Settings,
    *,
    days: int = 14,
    degradation_override: float | None = None,
    estimate_pv_from_forecast: bool = False,
    now_utc: datetime | None = None,
) -> RegretReport | None:
    """Run offline regret analysis against a perfect-foresight LP oracle over recent completed days."""
    tz = ZoneInfo(settings.location.timezone)
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local_today = ts_now.astimezone(tz).date()
    end_local = datetime(local_today.year, local_today.month, local_today.day, 0, 0, 0, tzinfo=tz)
    start_local = end_local - timedelta(days=max(1, days))

    cal = storage.load_calibration(settings.calibration)
    rows = storage.get_telemetry_range(
        start_local.astimezone(timezone.utc),
        end_local.astimezone(timezone.utc),
    )
    points, days_analyzed, days_skipped = _extract_quarter_points(
        rows,
        tz=tz,
        estimate_pv_from_forecast=estimate_pv_from_forecast,
        pv_factor=cal.pv_factor,
        latitude=settings.location.latitude,
        longitude=settings.location.longitude,
    )
    if not points:
        return None

    batt = settings.battery
    rte = cal.measured_rte
    if degradation_override is not None:
        deg = float(degradation_override)
        if not math.isfinite(deg) or deg < 0.0:
            raise ValueError("degradation_override must be a finite number >= 0.0")
    else:
        deg = float(batt.degradation_eur_per_kwh)

    first_soc = next((p.soc_start_pct for p in points if p.soc_start_pct is not None), 50.0)
    start_soc_pct = max(batt.min_soc_pct, min(batt.max_soc_pct, first_soc))
    avg_buy = float(np.mean([p.buy_eur for p in points]))
    terminal_value = max(0.0, avg_buy - deg)

    segments = _split_contiguous_day_segments(points)

    # 1 & 2. Dumb 24/7 self-consumption and logged planned modes simulated per contiguous segment (M7)
    dumb_parts: list[StrategyTotals] = []
    planned_parts: list[StrategyTotals] = []
    oracle_parts: list[StrategyTotals] = []
    for seg in segments:
        seg_first_soc = next((p.soc_start_pct for p in seg if p.soc_start_pct is not None), 50.0)
        seg_start_soc = max(batt.min_soc_pct, min(batt.max_soc_pct, seg_first_soc))
        dumb_parts.append(
            _simulate_modes(
                seg,
                modes=[BatteryMode.DISCHARGE] * len(seg),
                battery_cfg=batt,
                rte=rte,
                degradation=deg,
                start_soc_pct=seg_start_soc,
                terminal_value=terminal_value,
            )
        )
        planned_parts.append(
            _simulate_modes(
                seg,
                modes=[p.planned_mode for p in seg],
                battery_cfg=batt,
                rte=rte,
                degradation=deg,
                start_soc_pct=seg_start_soc,
                terminal_value=terminal_value,
            )
        )
        seg_buy = [p.buy_eur for p in seg]
        seg_sell = [p.sell_eur for p in seg]
        seg_net = [max(0.0, (p.house_load_w - p.pv_actual_w) * _QUARTER_HOURS / 1000.0) for p in seg]
        seg_pv = [max(0.0, (p.pv_actual_w - p.house_load_w) * _QUARTER_HOURS / 1000.0) for p in seg]
        seg_ev_dis = {idx for idx, p in enumerate(seg) if p.ev_charging}
        seg_ev_chg = seg_ev_dis if settings.planner.ev_block_grid_charging else None
        seg_e_init = batt.soc_to_usable_kwh(seg_start_soc)
        c_grid, c_pv, dis_house, dis_export, e_next, _ = _solve_lp(
            buy_prices=seg_buy,
            sell_prices=seg_sell,
            net_loads_kwh=seg_net,
            pv_surpluses_kwh=seg_pv,
            e_init=seg_e_init,
            e_max=batt.usable_capacity_kwh,
            max_chg_kwh=(batt.max_charge_w / 1000.0) * _QUARTER_HOURS,
            max_dis_kwh=(batt.max_discharge_w / 1000.0) * _QUARTER_HOURS,
            rte=rte,
            degradation=deg,
            min_arbitrage_margin=0.0,
            tie_breaker=1e-6,
            terminal_value=terminal_value,
            chg_low_kwh=min(batt.charge_low_tier_w, batt.max_charge_w) / 1000.0 * _QUARTER_HOURS,
            chg_high_rte_penalty=batt.charge_high_tier_rte_penalty,
            dis_low_kwh=min(batt.discharge_low_tier_w, batt.max_discharge_w) / 1000.0 * _QUARTER_HOURS,
            dis_high_rte_penalty=batt.discharge_high_tier_rte_penalty,
            blocked_grid_charge_slots=seg_ev_chg,
            blocked_discharge_slots=seg_ev_dis or None,
            allow_export=settings.planner.allow_grid_export_arbitrage,
        )
        o_gross_raw = float(
            np.sum(
                dis_house * np.array(seg_buy)
                + dis_export * np.array(seg_sell)
                - c_grid * np.array(seg_buy)
                - c_pv * np.array(seg_sell)
            )
        )
        o_end_e = float(e_next[-1])
        o_chg = float(np.sum(c_grid + c_pv))
        o_dis = float(np.sum(dis_house + dis_export))
        o_gross = o_gross_raw + (o_end_e - seg_e_init) * terminal_value
        o_net = o_gross - o_dis * deg
        oracle_parts.append(
            StrategyTotals(
                gross_savings_eur=round(o_gross, 2),
                net_savings_eur=round(o_net, 2),
                charged_kwh=round(o_chg, 2),
                discharged_kwh=round(o_dis, 2),
                end_soc_pct=round(batt.usable_kwh_to_soc(o_end_e), 1),
            )
        )

    dumb_totals = _sum_totals(dumb_parts)
    planned_totals = _sum_totals(planned_parts)
    oracle_totals = _sum_totals(oracle_parts)

    # 3. Live metered battery savings (only populated when real batt_ac_avg_w != 0)
    live_totals = _compute_live_actual_totals(
        points,
        battery_cfg=batt,
        degradation=deg,
        start_soc_pct=start_soc_pct,
        terminal_value=terminal_value,
    )

    # Diagnostic breakdown: PV forecast accuracy & actual vs profile load per block (excl. EV)
    pv_errs: list[float] = []
    for p in points:
        if p.pv_forecast_raw_w is not None and (p.pv_forecast_raw_w > 20.0 or p.pv_actual_w > 20.0):
            pred_w = max(0.0, p.pv_forecast_raw_w * cal.pv_factor)
            pv_errs.append(p.pv_actual_w - pred_w)
    pv_mae_w = round(float(np.mean(np.abs(pv_errs))), 1) if pv_errs else None
    pv_bias_w = round(float(np.mean(pv_errs)), 1) if pv_errs else None

    cal_cfg: CalibrationConfig = settings.calibration
    by_block: dict[str, list[float]] = defaultdict(list)
    for p in points:
        if p.ev_charging:
            continue
        blk = cal_cfg.block_for_hour(p.local_hour)
        by_block[blk.name].append(p.house_load_w)
    block_actual = {
        blk.name: round(float(np.mean(by_block[blk.name])), 0)
        for blk in cal_cfg.load_profile_blocks
        if by_block.get(blk.name)
    }
    block_profile = {
        blk.name: round(float(cal.load_profile_w.get(blk.name, blk.default_w)), 0)
        for blk in cal_cfg.load_profile_blocks
    }

    regret_planned = round(oracle_totals.net_savings_eur - planned_totals.net_savings_eur, 2)
    regret_live = (
        round(oracle_totals.net_savings_eur - live_totals.net_savings_eur, 2)
        if live_totals is not None
        else None
    )
    capture_pct = (
        round((planned_totals.net_savings_eur / oracle_totals.net_savings_eur) * 100.0, 1)
        if oracle_totals.net_savings_eur > 0.05
        else None
    )

    return RegretReport(
        days_requested=days,
        days_analyzed=days_analyzed,
        days_skipped=days_skipped,
        quarters_analyzed=len(points),
        degradation_eur_per_kwh=deg,
        rte_used=rte,
        start_soc_pct=round(start_soc_pct, 1),
        terminal_value_eur_kwh=round(terminal_value, 4),
        dumb=dumb_totals,
        planned=planned_totals,
        oracle=oracle_totals,
        live_actual=live_totals,
        regret_planned_net_eur=regret_planned,
        regret_live_net_eur=regret_live,
        oracle_capture_pct=capture_pct,
        pv_mae_w=pv_mae_w,
        pv_bias_w=pv_bias_w,
        block_load_actual_w=block_actual,
        block_load_profile_w=block_profile,
    )


def render_regret_report(report: RegretReport | None, *, days: int = 14) -> str:
    """Format a RegretReport as a crisp English ASCII diagnostic table."""
    if report is None:
        return (
            f"=== VenusPilot Regret Analysis (last {days} days) ===\n"
            "  Insufficient complete days in telemetry_15m (requires at least 1 day with >= 72 valid\n"
            "  quarters containing grid_avg_w, prices, and PV data). Run Shadow Mode or live first."
        )

    lines: list[str] = [
        f"=== VenusPilot Offline Regret Analysis ({report.days_analyzed} complete days / "
        f"{report.quarters_analyzed} quarters; skipped: {report.days_skipped} d) ===",
        f"  Parameters: degradation € {report.degradation_eur_per_kwh:.2f}/kWh | "
        f"RTE {report.rte_used * 100.0:.1f}% | start SoC {report.start_soc_pct:.0f}% | "
        f"v_end € {report.terminal_value_eur_kwh:.3f}/kWh",
        "",
        f"{'Strategy':<34} | {'Gross (€)':>9} | {'Net (€)':>9} | {'Chg kWh':>7} | {'Dis kWh':>7} | {'End SoC':>8}",
        "-" * 88,
    ]

    def _row(label: str, st: StrategyTotals) -> str:
        return (
            f"{label:<34} | {st.gross_savings_eur:>+9.2f} | {st.net_savings_eur:>+9.2f} | "
            f"{st.charged_kwh:>7.1f} | {st.discharged_kwh:>7.1f} | {st.end_soc_pct:>7.1f}%"
        )

    lines.append(_row("1. Self-consumption only (dumb 24/7)", report.dumb))
    lines.append(_row("2. VenusPilot (planned modes)", report.planned))
    if report.live_actual is not None:
        lines.append(_row("3. VenusPilot (live metered)", report.live_actual))
    lines.append(_row("4. Perfect-foresight LP oracle", report.oracle))
    lines.append("-" * 88)

    per_day_regret = report.regret_planned_net_eur / max(1, report.days_analyzed)
    vp_vs_dumb = report.planned.net_savings_eur - report.dumb.net_savings_eur
    cap_str = f" ({report.oracle_capture_pct:.1f}% of oracle)" if report.oracle_capture_pct is not None else ""
    lines.append(
        f"  Net gain vs. dumb 24/7     : € {vp_vs_dumb:+.2f} over {report.days_analyzed}d "
        f"(€ {vp_vs_dumb / max(1, report.days_analyzed):+.2f}/day)"
    )
    lines.append(
        f"  Net regret vs. oracle      : € {report.regret_planned_net_eur:.2f} over {report.days_analyzed}d "
        f"(€ {per_day_regret:.2f}/day){cap_str}"
    )
    if report.regret_live_net_eur is not None:
        lines.append(
            f"  Live metered regret        : € {report.regret_live_net_eur:.2f} over {report.days_analyzed}d "
            f"(€ {report.regret_live_net_eur / max(1, report.days_analyzed):.2f}/day)"
        )

    lines.append("")
    lines.append("Diagnostics (sources of remaining regret):")
    if report.pv_mae_w is not None and report.pv_bias_w is not None:
        lines.append(
            f"  PV forecast (daylight)     : MAE {report.pv_mae_w:.0f} W | bias {report.pv_bias_w:+.0f} W "
            "(+ = more actual sun than predicted)"
        )
    else:
        lines.append("  PV forecast (daylight)     : insufficient paired daylight quarters")

    if report.block_load_actual_w:
        parts = [
            f"{name}: actual {actual:.0f}W vs profile {report.block_load_profile_w.get(name, 0.0):.0f}W"
            for name, actual in report.block_load_actual_w.items()
        ]
        lines.append("  House load per block       : " + " | ".join(parts))

    if math.isfinite(per_day_regret) and per_day_regret <= 0.10:
        lines.append(
            "  Summary                    : Regret <= € 0.10/day — the 5-block LP is already close to its ceiling."
        )
    else:
        lines.append(
            "  Summary                    : Regret > € 0.10/day — inspect PV bias and block-load deviations above."
        )
    return "\n".join(lines)
