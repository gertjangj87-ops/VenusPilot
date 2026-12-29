"""CLI diagnostics for VenusPilot (`list-adapters`, `probe-battery`, `plan-once`, `report`, `regret`)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from venuspilot import __version__
from venuspilot.adapters.registry import (
    create_price_provider,
    create_solar_provider,
    list_adapters,
)
from venuspilot.core.config import Settings, load_settings
from venuspilot.adapters.batteries.marstek_venus_e3.driver import (
    FORCE_MODE_CHARGE,
    FORCE_MODE_STOP,
    REG_BATT_SOC,
    REG_BATT_SOC_GEN3,
    REG_BATT_VOLTAGE_LEGACY,
    REG_BMS_VERSION,
    REG_EMS_VERSION,
    REG_FORCE_CHARGE_W,
    REG_FORCE_MODE,
    REG_MAX_DISCHARGE_W,
    REG_RS485_CONTROL,
    REG_TARGET_SOC,
    REG_TOTAL_CHARGE_KWH,
    REG_USER_WORK_MODE,
    REG_VMS_VERSION,
    RS485_DISABLE,
    RS485_ENABLE,
    WORK_MODE_SELF_CONSUMPTION,
    MarstekModbusDriver,
    _to_uint32,
)
from venuspilot.core.models import CalibrationSnapshot
from venuspilot.core.planner import build_plan
from venuspilot.core.regret import render_regret_report, run_regret_analysis
from venuspilot.core.scheduler import floor_quarter
from venuspilot.core.storage import Storage


async def _cmd_probe_modbus(
    *,
    config_path: str | None,
    test_neutral: bool,
    test_charge_order: bool,
) -> int:
    settings = load_settings(config_path)
    driver = MarstekModbusDriver(settings.modbus, settings.battery)
    try:
        print(
            f"Connecting to Marstek Venus E 3.0 at {settings.modbus.host}:{settings.modbus.port} "
            f"(unit={settings.modbus.unit_id})..."
        )
        try:
            tel = await driver.poll()
        except Exception as exc:
            print(
                f"\n[ERROR] Modbus TCP poll failed ({exc}).\n"
                "  Hint: Marstek Venus E 3.0 allows ONLY ONE active TCP client on port 502 and requires wired Ethernet.\n"
                "  If the live `venuspilot` container (or Home Assistant / evcc) is running, pause it first:\n"
                "    docker compose stop venuspilot"
            )
            return 1
        async with driver._lock:
            await driver._ensure_connected()
            raw_energy = await driver._read_regs(REG_TOTAL_CHARGE_KWH, 4)
            soc_32104_raw: int | None = None
            soc_34002_raw: int | None = None
            batt_v_32100_raw: int | None = None
            fw_ems: int | None = None
            fw_vms: int | None = None
            fw_bms: int | None = None
            for label, addr, target in (
                ("legacy SoC reg 32104", REG_BATT_SOC, "soc_32104"),
                ("Gen 3 SoC reg 34002", REG_BATT_SOC_GEN3, "soc_34002"),
                ("legacy voltage reg 32100", REG_BATT_VOLTAGE_LEGACY, "v_32100"),
                ("EMS firmware reg 30200", REG_EMS_VERSION, "ems"),
                ("VMS firmware reg 30202", REG_VMS_VERSION, "vms"),
                ("BMS firmware reg 30204", REG_BMS_VERSION, "bms"),
            ):
                try:
                    val = (await driver._read_regs(addr, 1))[0]
                    if target == "soc_32104":
                        soc_32104_raw = val
                    elif target == "soc_34002":
                        soc_34002_raw = val
                    elif target == "v_32100":
                        batt_v_32100_raw = val
                    elif target == "ems":
                        fw_ems = val
                    elif target == "vms":
                        fw_vms = val
                    elif target == "bms":
                        fw_bms = val
                except Exception as exc:
                    print(f"  [WARN] Could not read {label}: {exc}")
        raw_chg_u32 = _to_uint32(raw_energy[0], raw_energy[1])
        raw_dis_u32 = _to_uint32(raw_energy[2], raw_energy[3])
        ems_str = (
            f"{fw_ems * 0.1:.1f} (raw={fw_ems})"
            if (fw_ems is not None and fw_ems >= 1000)
            else (str(fw_ems) if fw_ems is not None else "(unreadable)")
        )

        print("\n=== Live Modbus Registers (Marstek Venus E 3.0 / Gen 3, read-only) ===")
        print("  Decode order          : byteorder=big, wordorder=big (MSW-first, standard Modbus)")
        print(f"  30200/02/04 Firmware  : EMS={ems_str}, VMS={fw_vms}, BMS={fw_bms}")
        print(f"  Active SoC mode       : {settings.modbus.soc_register_mode} -> {tel.soc_raw_pct:.1f} %")
        print(f"  30001 DC Power        : {tel.battery_power_dc_w:+d} W (int16)")
        print(
            f"  30006 AC Power        : {tel.ac_power_w:+d} W (int16; expected: + charging, - discharging; "
            "set ac_power_invert_sign=true if 30006 reports + discharging / - charging)"
        )
        print(f"  30100 Battery Voltage : {tel.battery_voltage_v:.2f} V (x0.01 V)")
        if batt_v_32100_raw is not None:
            print(f"  32100 Legacy Voltage  : {batt_v_32100_raw * 0.01:.2f} V (raw={batt_v_32100_raw}; compare on V148)")
        print(f"  30101 Battery Current : {tel.battery_current_a:+.1f} A (int16 x0.1 A)")
        print(
            f"  32104 SoC (legacy x1%): {soc_32104_raw} %"
            if soc_32104_raw is not None
            else "  32104 SoC (legacy x1%): (unreadable)"
        )
        print(
            f"  34002 SoC (Gen3 x0.1%): {soc_34002_raw * 0.1:.1f} % (raw={soc_34002_raw})"
            if soc_34002_raw is not None
            else "  34002 SoC (Gen3 x0.1%): (unreadable)"
        )
        print(f"  32200 AC Voltage      : {tel.ac_voltage_v:.1f} V (x0.1 V)")
        print(
            f"  33000-33001 Total chg : raw_u32={raw_chg_u32} (words=[{raw_energy[0]}, {raw_energy[1]}]) "
            f"| x0.01 = {raw_chg_u32 * 0.01:.2f} kWh | x0.1 = {raw_chg_u32 * 0.1:.1f} kWh"
        )
        print(
            f"  33002-33003 Total dis : raw_u32={raw_dis_u32} (words=[{raw_energy[2]}, {raw_energy[3]}]) "
            f"| x0.01 = {raw_dis_u32 * 0.01:.2f} kWh | x0.1 = {raw_dis_u32 * 0.1:.1f} kWh"
        )
        print("  (Tip: compare 33000-33003 increments during short charge/discharge against 30001 DC vs 30006 AC)")
        print(f"  35100 Inverter State  : {tel.inverter_state}")
        print(f"  42000 RS485 Control   : {tel.rs485_control_reg} ({tel.rs485_control_reg:#06x})")
        print(f"  42010 Force Mode      : {tel.force_mode_reg}")
        print(f"  42011 Target SoC      : {tel.target_soc_reg} %")
        print(f"  42020 Force Charge W  : {tel.force_charge_power_reg} W")
        print(f"  42021 Force Disch. W  : {tel.force_discharge_power_reg} W")
        print(f"  43000 User Work Mode  : {tel.user_work_mode_reg}")
        print(f"  44002 Max Charge W    : {tel.max_charge_reg} W")
        print(f"  44003 Max Discharge W : {tel.max_discharge_reg} W")

        if test_neutral:
            orig_rs485 = tel.rs485_control_reg
            orig_force = tel.force_mode_reg
            orig_work = tel.user_work_mode_reg
            orig_max_dis = tel.max_discharge_reg
            print("\n=== Live test: HOLD via 44003 = 0 in Self-Consumption ===")
            try:
                async with driver._lock:
                    await driver._ensure_connected()
                    await driver._write_reg(REG_FORCE_MODE, FORCE_MODE_STOP)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_RS485_CONTROL, RS485_DISABLE)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_USER_WORK_MODE, WORK_MODE_SELF_CONSUMPTION)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_MAX_DISCHARGE_W, 0)
                settle_s = max(0.5, float(settings.modbus.readback_delay_s))
                await asyncio.sleep(settle_s)
                check = await driver.poll()
                print(
                    f"  After {settle_s:.1f}s: 43000={check.user_work_mode_reg}, 44003={check.max_discharge_reg} W, "
                    f"AC={check.ac_power_w:+d} W"
                )
                await asyncio.sleep(5.0)
                check2 = await driver.poll()
                print(f"  After 8s: AC={check2.ac_power_w:+d} W (expected >= -20 W, no discharging)")
                if check2.max_discharge_reg == 0 and check2.ac_power_w >= -20:
                    print("  RESULT: OK -> use `neutral_strategy: max_discharge_zero`")
                else:
                    print("  RESULT: 44003=0 appears ignored -> consider `neutral_strategy: force_standby`")
            finally:
                print("  Restoring original registers...")
                async with driver._lock:
                    await driver._ensure_connected()
                    await driver._write_reg(REG_MAX_DISCHARGE_W, orig_max_dis)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_USER_WORK_MODE, orig_work)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_RS485_CONTROL, orig_rs485)
                    if orig_force != FORCE_MODE_STOP and orig_rs485 == RS485_ENABLE:
                        await driver._inter_request_pause()
                        await driver._write_reg(REG_FORCE_MODE, orig_force)

        if test_charge_order:
            orig_rs485 = tel.rs485_control_reg
            orig_force = tel.force_mode_reg
            orig_target = tel.target_soc_reg
            orig_chg_w = tel.force_charge_power_reg
            max_soc_int = int(round(settings.battery.max_soc_pct))
            safe_target_soc = min(max_soc_int, int(tel.soc_raw_pct) + 2)
            test_charge_w = max(50, min(100, int(settings.battery.max_charge_w)))
            settle_s = max(0.5, float(settings.modbus.readback_delay_s))
            print(
                f"\n=== Live test: CHARGE write sequence ({test_charge_w} W, target_soc={safe_target_soc}%, restored immediately) ==="
            )
            try:
                # Test A (MOD-05): 42000=0x55AA -> 42020 -> 42011 -> 42010=1 (default: enable_rs485_before_force_mode=true)
                print("  Test A: 42000=0x55AA -> 42020 -> 42011 -> 42010=1 ...")
                async with driver._lock:
                    await driver._ensure_connected()
                    await driver._write_reg(REG_RS485_CONTROL, RS485_ENABLE)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_FORCE_CHARGE_W, test_charge_w)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_TARGET_SOC, safe_target_soc)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_FORCE_MODE, FORCE_MODE_CHARGE)
                await asyncio.sleep(settle_s)
                chk_a = await driver.poll()
                print(
                    f"    Read-back A: 42000={chk_a.rs485_control_reg:#06x}, 42010={chk_a.force_mode_reg}, "
                    f"42011={chk_a.target_soc_reg}%, 42020={chk_a.force_charge_power_reg}W, AC={chk_a.ac_power_w:+d}W"
                )
                if chk_a.rs485_control_reg == RS485_ENABLE and chk_a.force_mode_reg == FORCE_MODE_CHARGE:
                    print("  RESULT: Test A passed -> use `enable_rs485_before_force_mode: true`")
                else:
                    # Reset briefly then test B: 42020, 42011 -> 42010=1 -> 42000=0x55AA
                    print("  Test B: 42020 -> 42011 -> 42010=1 -> 42000=0x55AA ...")
                    async with driver._lock:
                        await driver._ensure_connected()
                        await driver._write_reg(REG_FORCE_MODE, FORCE_MODE_STOP)
                        await driver._inter_request_pause()
                        await driver._write_reg(REG_RS485_CONTROL, RS485_DISABLE)
                        await driver._inter_request_pause()
                        await driver._write_reg(REG_FORCE_CHARGE_W, test_charge_w)
                        await driver._inter_request_pause()
                        await driver._write_reg(REG_TARGET_SOC, safe_target_soc)
                        await driver._inter_request_pause()
                        await driver._write_reg(REG_FORCE_MODE, FORCE_MODE_CHARGE)
                        await driver._inter_request_pause()
                        await driver._write_reg(REG_RS485_CONTROL, RS485_ENABLE)
                    await asyncio.sleep(settle_s)
                    chk_b = await driver.poll()
                    print(
                        f"    Read-back B: 42000={chk_b.rs485_control_reg:#06x}, 42010={chk_b.force_mode_reg}, "
                        f"42011={chk_b.target_soc_reg}%, 42020={chk_b.force_charge_power_reg}W, AC={chk_b.ac_power_w:+d}W"
                    )
                    if chk_b.rs485_control_reg == RS485_ENABLE and chk_b.force_mode_reg == FORCE_MODE_CHARGE:
                        print("  RESULT: Test B passed -> set `enable_rs485_before_force_mode: false`")
                    else:
                        print("  RESULT: Neither test produced 42010=1 (check whether SoC is already 100% or firmware version)")
            finally:
                print("  Restoring original registers...")
                async with driver._lock:
                    await driver._ensure_connected()
                    await driver._write_reg(REG_FORCE_MODE, FORCE_MODE_STOP)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_TARGET_SOC, orig_target)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_FORCE_CHARGE_W, orig_chg_w)
                    await driver._inter_request_pause()
                    await driver._write_reg(REG_RS485_CONTROL, orig_rs485)
                    if orig_force != FORCE_MODE_STOP and orig_rs485 == RS485_ENABLE:
                        await driver._inter_request_pause()
                        await driver._write_reg(REG_FORCE_MODE, orig_force)

        return 0
    finally:
        await driver.close()


async def _cmd_plan_once(
    *,
    config_path: str | None,
    soc_pct: float,
    ev: bool,
    limit: int = 32,
    show_all: bool = False,
    use_db: bool = False,
) -> int:
    settings = load_settings(config_path)
    tz = ZoneInfo(settings.location.timezone)
    now_utc = datetime.now(timezone.utc)

    price_provider = create_price_provider(settings)
    solar_provider = create_solar_provider(settings)
    all_prices, tomorrow_ok = await price_provider.fetch_prices(
        now_utc=now_utc,
        include_past_today=True,
    )
    current_q = floor_quarter(now_utc)
    active_prices = [s for s in all_prices if s.start_utc >= current_q]
    pv_days = min(7, max(3, math.ceil(settings.planner.horizon_quarters / 96) + 1))
    try:
        pv = await solar_provider.fetch_forecast(forecast_days=pv_days)
    except TypeError:
        pv = await solar_provider.fetch_forecast()

    balancing_soft = False
    balancing_hard = False
    if use_db:
        storage = Storage(settings.storage.db_path)
        try:
            cal = storage.load_calibration(settings.calibration)
        finally:
            storage.close()
        from venuspilot.core.safety import BalanceMonitor

        balancing_soft, balancing_hard = BalanceMonitor(settings.modbus).status(
            cal.last_full_balance_at, now_utc=now_utc
        )
    else:
        cal = CalibrationSnapshot(
            base_load_w=settings.calibration.night_block.default_w,
            pv_factor=settings.calibration.pv_factor_default,
            measured_rte=settings.calibration.rte_default,
            load_profile_w=settings.calibration.default_load_profile(),
        )

    plan = build_plan(
        price_slots=active_prices,
        pv_forecast=pv,
        current_soc_pct=soc_pct,
        calibration=cal,
        battery_cfg=settings.battery,
        planner_cfg=settings.planner,
        calibration_cfg=settings.calibration,
        tariff_cfg=settings.tariff,
        day_reference_slots=all_prices,
        ev_charging=ev,
        balancing_soft=balancing_soft,
        balancing_hard=balancing_hard,
        tomorrow_available=tomorrow_ok,
        forecast_uncertainty_eur_kwh=(
            settings.prices.forecast.uncertainty_eur_kwh
            if settings.prices.forecast.enabled
            else 0.0
        ),
        tz_name=settings.location.timezone,
        now_utc=now_utc,
    )
    pred_suffix = f", predicted={plan.predicted_quarters}q" if plan.predicted_quarters else ""
    print(
        f"Plan ({plan.horizon_quarters} quarters{pred_suffix}, tomorrow={plan.tomorrow_available}, "
        f"v_end=€{plan.terminal_value_eur_kwh:.3f}/kWh, balancing={plan.balancing_active}, start SoC={soc_pct:.0f}%):"
    )
    print(f"{'Time (local)':<17} {'Mode':<10} {'Buy':>8} {'Sell':>8} {'PV(W)':>6} {'SoC%':>6} {'Reason'}")
    shown = plan.slots if show_all else plan.slots[: max(1, limit)]
    for s in shown:
        t_str = s.start_utc.astimezone(tz).strftime("%a %H:%M")
        pred_tag = " [pred]" if s.is_predicted else ""
        print(
            f"{t_str:<17} {s.mode.value:<10} {s.price_buy_eur:>8.4f} {s.price_sell_eur:>8.4f} "
            f"{s.pv_pred_w:>6.0f} {s.expected_soc_pct:>6.1f} {s.reason}{pred_tag}"
        )
    if len(plan.slots) > len(shown):
        print(f"... (+{len(plan.slots) - len(shown)} more quarters; pass --all or --limit N to view more)")
    note_db = (
        "SQLite calibration & balance history loaded (--use-db)"
        if use_db
        else "default cold-start calibration without SQLite balance history (pass --use-db to match live /schedule)"
    )
    print(f"Note: mode_hysteresis_eur applies only to the active quarter (t=0); using {note_db}.")
    return 0


def render_report(
    storage: Storage,
    settings: Settings,
    *,
    days: int = 7,
    now_utc: datetime | None = None,
) -> str:
    """Render a clean ASCII operational & savings report over the last `days` in `daily_summary`."""
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    deg = settings.battery.degradation_eur_per_kwh
    rows = storage.get_recent_daily_summaries(days=days)
    cal = storage.load_calibration(settings.calibration)

    lines: list[str] = []
    lines.append(f"=== VenusPilot Report (last {days} days; degradation € {deg:.2f}/kWh discharged) ===")
    if not rows:
        lines.append("  No completed daily summaries in daily_summary yet (runs daily at 03:15 local).")
    else:
        header = (
            f"{'Day':<10} | {'Gross (€)':>9} | {'Net (€)':>9} | {'Chg kWh':>7} | {'Dis kWh':>7} | "
            f"{'Sw':>3} | {'MB-wr':>5} | {'Glitch':>6} | {'P1-st(s)':>8}"
        )
        sep = "-" * len(header)
        lines.append(header)
        lines.append(sep)

        tot_gross = 0.0
        tot_net = 0.0
        tot_chg = 0.0
        tot_dis = 0.0
        tot_sw = 0
        tot_wr = 0
        tot_gl = 0
        tot_p1 = 0

        for r in rows:
            gross = r.savings_eur
            net = gross - r.discharged_kwh * deg
            tot_gross += gross
            tot_net += net
            tot_chg += r.charged_kwh
            tot_dis += r.discharged_kwh
            tot_sw += r.mode_switches
            tot_wr += r.modbus_writes
            tot_gl += r.bms_glitches
            tot_p1 += r.p1_stale_seconds
            lines.append(
                f"{r.day:<10} | {gross:>+9.2f} | {net:>+9.2f} | {r.charged_kwh:>7.2f} | {r.discharged_kwh:>7.2f} | "
                f"{r.mode_switches:>3d} | {r.modbus_writes:>5d} | {r.bms_glitches:>6d} | {r.p1_stale_seconds:>8d}"
            )

        n = len(rows)
        lines.append(sep)
        lines.append(
            f"{'Total':<10} | {tot_gross:>+9.2f} | {tot_net:>+9.2f} | {tot_chg:>7.2f} | {tot_dis:>7.2f} | "
            f"{tot_sw:>3d} | {tot_wr:>5d} | {tot_gl:>6d} | {tot_p1:>8d}"
        )
        lines.append(
            f"{'Avg/day':<10} | {tot_gross / n:>+9.2f} | {tot_net / n:>+9.2f} | {tot_chg / n:>7.2f} | {tot_dis / n:>7.2f} | "
            f"{tot_sw / n:>3.1f} | {tot_wr / n:>5.1f} | {tot_gl / n:>6.1f} | {tot_p1 / n:>8.1f}"
        )
        lines.append(
            "  Legend: Gross (€) = bill savings before wear | "
            f"Net (€) = Gross minus € {deg:.2f}/kWh discharged | MB-wr = real Modbus register writes"
        )

    prof_parts = []
    for blk in settings.calibration.load_profile_blocks:
        w = cal.load_profile_w.get(blk.name, blk.default_w)
        q = cal.load_profile_quantiles.get(blk.name)
        if q and (q.get("p25") != q.get("p75")):
            prof_parts.append(f"{blk.name}={w:.0f}W (P25/50/75={q['p25']:.0f}/{q['p50']:.0f}/{q['p75']:.0f})")
        else:
            prof_parts.append(f"{blk.name}={w:.0f}W")
    prof_str = ", ".join(prof_parts)
    if cal.last_full_balance_at is not None:
        days_bal = max(0.0, (ts_now - cal.last_full_balance_at).total_seconds() / 86400.0)
        bal_str = f"{days_bal:.1f} days ago ({cal.last_full_balance_at.strftime('%Y-%m-%d %H:%MZ')})"
    else:
        bal_str = "never recorded"

    lines.append("")
    lines.append("Current calibration & status:")
    lines.append(f"  5-block profile    : {prof_str}")
    lines.append(f"  pv_factor          : {cal.pv_factor:.3f}")
    lines.append(f"  measured_rte       : {cal.measured_rte * 100.0:.1f}%")
    lines.append(f"  Last 100% balance  : {bal_str}")
    return "\n".join(lines)


def _cmd_report(*, config_path: str | None, days: int) -> int:
    settings = load_settings(config_path)
    storage = Storage(settings.storage.db_path)
    try:
        print(render_report(storage, settings, days=days))
        return 0
    finally:
        storage.close()


def _cmd_regret(
    *,
    config_path: str | None,
    days: int,
    deg: float | None,
    estimate_pv_from_forecast: bool = False,
) -> int:
    settings = load_settings(config_path)
    storage = Storage(settings.storage.db_path)
    try:
        try:
            report = run_regret_analysis(
                storage,
                settings,
                days=days,
                degradation_override=deg,
                estimate_pv_from_forecast=estimate_pv_from_forecast,
            )
        except ValueError as exc:
            print(f"Invalid regret option: {exc}")
            return 2
        print(render_regret_report(report, days=days))
        return 0
    finally:
        storage.close()


def _cmd_list_adapters() -> int:
    grouped = list_adapters()
    print("=== Registered VenusPilot Adapters ===")
    for cat, items in grouped.items():
        print(f"\n[{cat}]")
        for meta in items:
            print(f"  - {meta.name:20s} ({meta.tier:10s})  {meta.description}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="venuspilot-cli", description="VenusPilot diagnostics CLI")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list-adapters", help="List all registered battery, price, solar, and meter adapters")

    p_probe = sub.add_parser(
        "probe-modbus",
        aliases=["probe-battery"],
        help="Read battery registers and verify hardware behavior",
    )
    p_probe.add_argument(
        "--test-neutral",
        action="store_true",
        help="Temporarily test 44003=0 in Self-Consumption (automatically restores after 8s)",
    )
    p_probe.add_argument(
        "--test-charge-order",
        action="store_true",
        help="Temporarily test whether 42000=0x55AA must be written before or after 42010=1 (100W, restores immediately)",
    )

    p_plan = sub.add_parser("plan-once", help="Fetch live prices + solar forecast and display LP schedule")
    p_plan.add_argument("--soc", type=float, default=40.0, help="Current SoC (%) for simulation")
    p_plan.add_argument("--ev", action="store_true", help="Simulate active EV charging session")
    p_plan.add_argument("--limit", type=int, default=32, help="Number of quarters to display (default: 32)")
    p_plan.add_argument("--all", action="store_true", help="Display all quarters in the horizon")
    p_plan.add_argument(
        "--use-db",
        action="store_true",
        help="Load calibrated load profile and 100% balance history from SQLite",
    )

    p_report = sub.add_parser(
        "report",
        help="Show gross/net savings, Modbus writes, BMS glitches, P1 stale time, and calibration",
    )
    p_report.add_argument("--days", type=int, default=7, help="Number of recent days (default: 7)")

    p_regret = sub.add_parser(
        "regret",
        help="Offline regret analysis on telemetry_15m vs. dumb self-consumption and perfect-foresight LP oracle",
    )
    p_regret.add_argument("--days", type=int, default=14, help="Number of completed days (default: 14)")
    p_regret.add_argument(
        "--deg",
        type=float,
        default=None,
        help="Optional override for battery degradation (€/kWh discharged, e.g. 0.03 for sensitivity check)",
    )
    p_regret.add_argument(
        "--estimate-pv-from-forecast",
        action="store_true",
        help="Estimate missing daytime pv_actual_w from pv_forecast_raw_w * pv_factor (for setups without a PV meter)",
    )

    args = parser.parse_args()
    cli_log_level = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
    logging.basicConfig(level=cli_log_level, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")

    if args.command == "list-adapters":
        raise SystemExit(_cmd_list_adapters())
    if args.command in {"probe-modbus", "probe-battery"}:
        rc = asyncio.run(
            _cmd_probe_modbus(
                config_path=args.config,
                test_neutral=args.test_neutral,
                test_charge_order=args.test_charge_order,
            )
        )
        raise SystemExit(rc)
    if args.command == "plan-once":
        rc = asyncio.run(
            _cmd_plan_once(
                config_path=args.config,
                soc_pct=args.soc,
                ev=args.ev,
                limit=args.limit,
                show_all=args.all,
                use_db=args.use_db,
            )
        )
        raise SystemExit(rc)
    if args.command == "report":
        rc = _cmd_report(config_path=args.config, days=max(1, args.days))
        raise SystemExit(rc)
    if args.command == "regret":
        rc = _cmd_regret(
            config_path=args.config,
            days=max(1, args.days),
            deg=args.deg,
            estimate_pv_from_forecast=args.estimate_pv_from_forecast,
        )
        raise SystemExit(rc)


if __name__ == "__main__":
    main()
