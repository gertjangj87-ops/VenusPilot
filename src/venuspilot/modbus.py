"""Module 4: Marstek Venus E 3.0 Modbus TCP driver & safety watchdog.

Key safety guarantees:
- Single TCP connection (:502) protected by an `asyncio.Lock`.
- Shadow Mode (`dry_run=True` default): full polling, zero register writes.
- Write-on-change only (minimizes flash/EEPROM wear).
- Strict LADEN write sequence: `42020` (power) and `42011` (TARGET_SOC) ALWAYS
  written first; `42000` (0x55AA) / `42010=1` order configurable (`probe-modbus` verified).
- Read-back verification (trust, but verify) that treats automatic `42010 -> 0` reset
  when `SoC >= target_soc` (or ~100%) as normal target completion, NOT an error.
- BMS 0% / sudden SoC glitch filter + periodic 100% LFP balancing tracker.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from pymodbus.client import AsyncModbusTcpClient

from venuspilot.config import BatteryConfig, ModbusConfig
from venuspilot.models import BatteryMode, ModbusTelemetry, NeutralStrategy

logger = logging.getLogger("venuspilot.modbus")

# Marstek Venus E 3.0 Holding Register addresses
REG_BATT_VOLTAGE = 32100        # uint16 * 0.01 V
REG_BATT_CURRENT = 32101        # int16  * 0.01 A
REG_BATT_POWER_DC = 32102       # int32  * 1 W (32102..32103)
REG_BATT_SOC = 32104            # uint16 * 1 %
REG_AC_VOLTAGE = 32200          # uint16 * 0.1 V
REG_AC_POWER = 32202            # int32  * 1 W (32202..32203)
REG_TOTAL_CHARGE_KWH = 33000    # uint32 * 0.01 kWh (33000..33001)
REG_TOTAL_DISCHARGE_KWH = 33002 # uint32 * 0.01 kWh (33002..33003)
REG_INVERTER_STATE = 35100      # uint16

REG_RS485_CONTROL = 42000       # 0x55AA (21930) enable, 0x55BB (21947) disable
REG_FORCE_MODE = 42010          # 0=Stop, 1=Force Charge, 2=Force Discharge
REG_TARGET_SOC = 42011          # uint16 % (crash safety net for LADEN)
REG_FORCE_CHARGE_W = 42020      # uint16 W (50 W steps)
REG_FORCE_DISCHARGE_W = 42021   # uint16 W (50 W steps)
REG_USER_WORK_MODE = 43000      # 0=Manual, 1=Anti-feed/Self-consumption, 2=Trade
REG_MAX_CHARGE_W = 44002        # uint16 W (config limit, active in self-consumption)
REG_MAX_DISCHARGE_W = 44003     # uint16 W (config limit, 0 blocks discharging)

RS485_ENABLE = 0x55AA   # 21930
RS485_DISABLE = 0x55BB  # 21947
WORK_MODE_SELF_CONSUMPTION = 1
FORCE_MODE_STOP = 0
FORCE_MODE_CHARGE = 1


def _to_int16(reg: int) -> int:
    val = reg & 0xFFFF
    return val - 0x10000 if val >= 0x8000 else val


def _to_uint32(hi: int, lo: int) -> int:
    return ((hi & 0xFFFF) << 16) | (lo & 0xFFFF)


def _to_int32(hi: int, lo: int) -> int:
    val = _to_uint32(hi, lo)
    return val - 0x100000000 if val >= 0x80000000 else val


def _unit_kwarg(fn: Any, unit_id: int) -> dict[str, int]:
    """Handle pymodbus 3.7..3.12+ parameter rename (`slave` vs `device_id`)."""
    params = inspect.signature(fn).parameters
    if "device_id" in params:
        return {"device_id": unit_id}
    if "slave" in params:
        return {"slave": unit_id}
    return {}


class SocGlitchFilter:
    """Filters transient Marstek BMS 0% glitches and physically impossible SoC jumps."""

    def __init__(self, max_jump_pct: float = 15.0, confirm_reads: int = 3) -> None:
        self.max_jump_pct = max_jump_pct
        self.confirm_reads = max(1, confirm_reads)
        self.last_valid_soc: float | None = None
        self._suspect_count: int = 0
        self._suspect_value: float | None = None

    def filter(self, raw_soc: float) -> float:
        # Out-of-range hardware value
        if raw_soc < 0.0 or raw_soc > 100.0:
            if self.last_valid_soc is not None:
                logger.warning("Ignoring out-of-range SoC=%.1f%%; holding %.1f%%", raw_soc, self.last_valid_soc)
                return self.last_valid_soc
            return max(0.0, min(100.0, raw_soc))

        if self.last_valid_soc is None:
            # Avoid locking onto an initial 0% glitch on startup until confirmed
            if raw_soc == 0.0 and self.confirm_reads > 1:
                self._suspect_count += 1
                if self._suspect_count < self.confirm_reads:
                    logger.warning(
                        "Startup SoC=0%% suspected BMS glitch (%d/%d); waiting",
                        self._suspect_count,
                        self.confirm_reads,
                    )
                    return 0.0
            self.last_valid_soc = raw_soc
            self._suspect_count = 0
            return raw_soc

        jump = abs(raw_soc - self.last_valid_soc)
        is_zero_glitch = raw_soc == 0.0 and self.last_valid_soc >= 5.0
        is_large_jump = jump > self.max_jump_pct

        if is_zero_glitch or is_large_jump:
            if self._suspect_value is not None and abs(raw_soc - self._suspect_value) <= 2.0:
                self._suspect_count += 1
                self._suspect_value = raw_soc
            else:
                self._suspect_value = raw_soc
                self._suspect_count = 1

            if self._suspect_count >= self.confirm_reads:
                logger.warning(
                    "Accepted large SoC shift %.1f%% -> %.1f%% after %d consecutive reads",
                    self.last_valid_soc,
                    raw_soc,
                    self._suspect_count,
                )
                self.last_valid_soc = raw_soc
                self._suspect_count = 0
                self._suspect_value = None
                return raw_soc

            logger.warning(
                "Filtered BMS SoC glitch raw=%.1f%% (held=%.1f%%, confirm=%d/%d)",
                raw_soc,
                self.last_valid_soc,
                self._suspect_count,
                self.confirm_reads,
            )
            return self.last_valid_soc

        # Normal reading
        self.last_valid_soc = raw_soc
        self._suspect_count = 0
        self._suspect_value = None
        return raw_soc


class BalanceMonitor:
    """Tracks periodic 7-14 day LFP 100% cell balancing and safe taper/timeout exit."""

    def __init__(self, modbus_cfg: ModbusConfig) -> None:
        self.cfg = modbus_cfg
        self._high_soc_since: datetime | None = None
        self._taper_since: datetime | None = None

    def status(
        self,
        last_full_balance_at: datetime | None,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[bool, bool]:
        """Return `(needs_soft_balance, needs_hard_balance)`."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if last_full_balance_at is None:
            # First run: ask for soft balance (pick cheapest/sunny slot) rather than hard emergency
            return True, False
        age = ts_now - last_full_balance_at
        if age >= timedelta(days=self.cfg.balance_hard_days):
            return True, True
        if age >= timedelta(days=self.cfg.balance_soft_days):
            return True, False
        return False, False

    def observe(
        self,
        *,
        soc_pct: float,
        ac_power_w: int,
        is_actively_charging_context: bool = True,
        firmware_reset_done: bool = False,
        now_utc: datetime | None = None,
    ) -> bool:
        """Observe live telemetry during balancing. Returns `True` when 100% balance is complete.

        Only advances/completes timers when the battery is genuinely in a charging context
        (`LADEN`, `NEUTRAAL` with real PV surplus > 100 W, or firmware auto-reset of `42010 -> 0`
        during `LADEN` at `SoC >= 99%`). Prevents false completion during a peak pause in `NEUTRAAL`.
        """
        if not is_actively_charging_context and not firmware_reset_done:
            self.reset()
            return False

        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)

        if soc_pct >= 98.0:
            if self._high_soc_since is None:
                self._high_soc_since = ts_now
            if (ts_now - self._high_soc_since) >= timedelta(minutes=self.cfg.balance_timeout_minutes):
                logger.info(
                    "100%% balancing completed via hard safety timeout (%d min at SoC>=98%%)",
                    self.cfg.balance_timeout_minutes,
                )
                self.reset()
                return True
        else:
            self._high_soc_since = None

        if soc_pct >= 99.0 and (firmware_reset_done or abs(ac_power_w) <= self.cfg.balance_taper_w):
            if self._taper_since is None:
                self._taper_since = ts_now
            if (ts_now - self._taper_since) >= timedelta(minutes=self.cfg.balance_taper_minutes):
                logger.info(
                    "100%% balancing completed via low taper current (|P|<=%dW for %d min at SoC=%.1f%%)",
                    self.cfg.balance_taper_w,
                    self.cfg.balance_taper_minutes,
                    soc_pct,
                )
                self.reset()
                return True
        else:
            self._taper_since = None

        return False

    def reset(self) -> None:
        self._high_soc_since = None
        self._taper_since = None


@dataclass(frozen=True)
class ModeCommand:
    """Desired strategic command to apply over Modbus TCP."""

    mode: BatteryMode
    charge_power_w: int = 0
    target_soc_pct: int = 100
    reason: str = field(default="", compare=False)


class MarstekModbusDriver:
    """Single-connection, lock-serialized Modbus TCP driver for Marstek Venus E 3.0."""

    def __init__(
        self,
        modbus_cfg: ModbusConfig,
        battery_cfg: BatteryConfig,
        *,
        client: Any | None = None,
    ) -> None:
        self.cfg = modbus_cfg
        self.battery_cfg = battery_cfg
        # Lazily created inside `_ensure_connected()` because pymodbus >=3.10 requires
        # a running asyncio event loop when instantiating `AsyncModbusTcpClient`.
        self._client: Any | None = client
        self._lock = asyncio.Lock()
        self.soc_filter = SocGlitchFilter(
            max_jump_pct=modbus_cfg.soc_glitch_max_jump_pct,
            confirm_reads=modbus_cfg.soc_glitch_confirm_reads,
        )
        self.balance_monitor = BalanceMonitor(modbus_cfg)
        self._last_applied: ModeCommand | None = None
        self._last_verified_registers: dict[int, int] = {}
        self._first_failure_at: datetime | None = None
        self._outage_alerted: bool = False
        self.poll_successes: int = 0
        self.poll_attempts: int = 0

    @property
    def last_verified_registers(self) -> dict[int, int]:
        return dict(self._last_verified_registers)

    def invalidate_verified_registers(self) -> None:
        self._last_verified_registers.clear()

    async def close(self) -> None:
        async with self._lock:
            self._last_verified_registers.clear()
            if self._client is not None and getattr(self._client, "connected", False):
                self._client.close()

    async def _ensure_connected(self) -> None:
        if self._client is None:
            self._client = AsyncModbusTcpClient(
                host=self.cfg.host,
                port=self.cfg.port,
                timeout=self.cfg.timeout_s,
            )
        if not getattr(self._client, "connected", False):
            # Clear cached register state on reconnect so full sequence is re-written cleanly
            self._last_verified_registers.clear()
            ok = await self._client.connect()
            if not ok:
                raise ConnectionError(
                    f"Failed to connect Modbus TCP to {self.cfg.host}:{self.cfg.port}"
                )

    async def _read_regs(self, address: int, count: int) -> list[int]:
        kw = _unit_kwarg(self._client.read_holding_registers, self.cfg.unit_id)
        resp = await self._client.read_holding_registers(address=address, count=count, **kw)
        if resp is None or resp.isError():
            raise IOError(f"Modbus read error at reg {address} (count={count}): {resp}")
        return list(resp.registers)

    async def _write_reg(self, address: int, value: int) -> None:
        kw = _unit_kwarg(self._client.write_register, self.cfg.unit_id)
        resp = await self._client.write_register(address=address, value=int(value), **kw)
        if resp is None or resp.isError():
            raise IOError(f"Modbus write error at reg {address} value={value}: {resp}")

    async def poll(self, *, now_utc: datetime | None = None) -> ModbusTelemetry:
        """Read all live metrics and control registers under the single connection lock."""
        self.poll_attempts += 1
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        async with self._lock:
            try:
                await self._ensure_connected()
                batt_block = await self._read_regs(REG_BATT_VOLTAGE, 5)    # 32100..32104
                ac_block = await self._read_regs(REG_AC_VOLTAGE, 4)        # 32200..32203
                energy_block = await self._read_regs(REG_TOTAL_CHARGE_KWH, 4)  # 33000..33003
                inv_state = (await self._read_regs(REG_INVERTER_STATE, 1))[0]
                rs485_ctrl = (await self._read_regs(REG_RS485_CONTROL, 1))[0]
                force_block = await self._read_regs(REG_FORCE_MODE, 2)     # 42010..42011
                force_chg_w = (await self._read_regs(REG_FORCE_CHARGE_W, 1))[0]
                work_mode = (await self._read_regs(REG_USER_WORK_MODE, 1))[0]
                limit_block = await self._read_regs(REG_MAX_CHARGE_W, 2)   # 44002..44003
            except Exception:
                if self._first_failure_at is None:
                    self._first_failure_at = ts_now
                # Force reconnect on next attempt
                if self._client is not None:
                    try:
                        self._client.close()
                    except Exception:
                        pass
                raise

        self.poll_successes += 1
        self._first_failure_at = None

        batt_v = round(batt_block[0] * 0.01, 2)
        batt_a = round(_to_int16(batt_block[1]) * 0.01, 2)
        batt_dc_w = _to_int32(batt_block[2], batt_block[3])
        soc_raw = float(batt_block[4])
        soc_filtered = self.soc_filter.filter(soc_raw)

        ac_v = round(ac_block[0] * 0.1, 1)
        ac_w = _to_int32(ac_block[2], ac_block[3])
        if self.cfg.ac_power_invert_sign:
            ac_w = -ac_w

        total_chg = round(_to_uint32(energy_block[0], energy_block[1]) * 0.01, 2)
        total_dis = round(_to_uint32(energy_block[2], energy_block[3]) * 0.01, 2)

        return ModbusTelemetry(
            timestamp=ts_now,
            battery_voltage_v=batt_v,
            battery_current_a=batt_a,
            battery_power_dc_w=batt_dc_w,
            soc_raw_pct=soc_raw,
            soc_filtered_pct=soc_filtered,
            ac_voltage_v=ac_v,
            ac_power_w=ac_w,
            total_charge_kwh=total_chg,
            total_discharge_kwh=total_dis,
            inverter_state=inv_state,
            rs485_control_reg=rs485_ctrl,
            force_mode_reg=force_block[0],
            target_soc_reg=force_block[1],
            force_charge_power_reg=force_chg_w,
            user_work_mode_reg=work_mode,
            max_charge_reg=limit_block[0],
            max_discharge_reg=limit_block[1],
        )

    def check_outage(self, *, now_utc: datetime | None = None) -> tuple[bool, bool]:
        """Return `(should_alert_outage, should_alert_recovery)`."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if self._first_failure_at is None:
            if self._outage_alerted:
                self._outage_alerted = False
                return False, True
            return False, False

        down_s = (ts_now - self._first_failure_at).total_seconds()
        if down_s >= self.cfg.outage_alert_after_s and not self._outage_alerted:
            self._outage_alerted = True
            return True, False
        return False, False

    def build_register_writes(self, cmd: ModeCommand) -> list[tuple[int, int]]:
        """Build ordered list of `(register_address, value)` writes for a ModeCommand."""
        max_chg = self.battery_cfg.round_power_w(
            self.battery_cfg.max_charge_w, self.battery_cfg.max_charge_w
        )
        max_dis = self.battery_cfg.round_power_w(
            self.battery_cfg.max_discharge_w, self.battery_cfg.max_discharge_w
        )

        if cmd.mode == BatteryMode.ONTLADEN:
            return [
                (REG_FORCE_MODE, FORCE_MODE_STOP),
                (REG_RS485_CONTROL, RS485_DISABLE),
                (REG_USER_WORK_MODE, WORK_MODE_SELF_CONSUMPTION),
                (REG_MAX_CHARGE_W, max_chg),
                (REG_MAX_DISCHARGE_W, max_dis),
            ]

        if cmd.mode in {BatteryMode.NEUTRAAL, BatteryMode.EV_PAUZE}:
            if self.cfg.neutral_strategy == NeutralStrategy.FORCE_STANDBY:
                if self.cfg.enable_rs485_before_force_mode:
                    return [
                        (REG_RS485_CONTROL, RS485_ENABLE),
                        (REG_FORCE_MODE, FORCE_MODE_STOP),
                    ]
                return [
                    (REG_FORCE_MODE, FORCE_MODE_STOP),
                    (REG_RS485_CONTROL, RS485_ENABLE),
                ]
            return [
                (REG_FORCE_MODE, FORCE_MODE_STOP),
                (REG_RS485_CONTROL, RS485_DISABLE),
                (REG_USER_WORK_MODE, WORK_MODE_SELF_CONSUMPTION),
                (REG_MAX_CHARGE_W, max_chg),
                (REG_MAX_DISCHARGE_W, 0),
            ]

        if cmd.mode == BatteryMode.LADEN:
            chg_w = self.battery_cfg.round_power_w(
                cmd.charge_power_w or max_chg,
                self.battery_cfg.max_charge_w,
            )
            target_soc = int(
                max(
                    self.battery_cfg.min_soc_pct,
                    min(self.battery_cfg.max_soc_pct, cmd.target_soc_pct),
                )
            )
            # Always write 42020 (power) and 42011 (TARGET_SOC) first!
            if self.cfg.enable_rs485_before_force_mode:
                return [
                    (REG_FORCE_CHARGE_W, chg_w),
                    (REG_TARGET_SOC, target_soc),
                    (REG_RS485_CONTROL, RS485_ENABLE),
                    (REG_FORCE_MODE, FORCE_MODE_CHARGE),
                ]
            return [
                (REG_FORCE_CHARGE_W, chg_w),
                (REG_TARGET_SOC, target_soc),
                (REG_FORCE_MODE, FORCE_MODE_CHARGE),
                (REG_RS485_CONTROL, RS485_ENABLE),
            ]

        raise ValueError(f"Unsupported mode: {cmd.mode}")

    def _verify_readback(
        self,
        cmd: ModeCommand,
        *,
        rs485_ctrl: int,
        force_mode: int,
        target_soc: int,
        force_chg_w: int,
        work_mode: int,
        max_chg_w: int,
        max_dis_w: int,
        current_soc: float,
    ) -> tuple[bool, str]:
        """Validate read-back registers against desired ModeCommand.

        Explicitly allows automatic reset of `42010` to `0` during `LADEN` when
        the battery has already reached `target_soc` (or ~100%).
        """
        expected_max_chg = self.battery_cfg.round_power_w(
            self.battery_cfg.max_charge_w, self.battery_cfg.max_charge_w
        )
        expected_max_dis = self.battery_cfg.round_power_w(
            self.battery_cfg.max_discharge_w, self.battery_cfg.max_discharge_w
        )

        if cmd.mode == BatteryMode.ONTLADEN:
            ok = (
                force_mode == FORCE_MODE_STOP
                and rs485_ctrl == RS485_DISABLE
                and work_mode == WORK_MODE_SELF_CONSUMPTION
                and max_chg_w == expected_max_chg
                and max_dis_w == expected_max_dis
            )
            return ok, (
                f"force_mode={force_mode} rs485={rs485_ctrl:#x} work={work_mode} "
                f"max_chg={max_chg_w} max_dis={max_dis_w}"
            )

        if cmd.mode in {BatteryMode.NEUTRAAL, BatteryMode.EV_PAUZE}:
            if self.cfg.neutral_strategy == NeutralStrategy.FORCE_STANDBY:
                ok = rs485_ctrl == RS485_ENABLE and force_mode == FORCE_MODE_STOP
                return ok, f"rs485={rs485_ctrl:#x} force_mode={force_mode}"
            ok = (
                force_mode == FORCE_MODE_STOP
                and rs485_ctrl == RS485_DISABLE
                and work_mode == WORK_MODE_SELF_CONSUMPTION
                and max_chg_w == expected_max_chg
                and max_dis_w == 0
            )
            return ok, (
                f"force_mode={force_mode} rs485={rs485_ctrl:#x} work={work_mode} "
                f"max_chg={max_chg_w} max_dis={max_dis_w}"
            )

        if cmd.mode == BatteryMode.LADEN:
            exp_chg_w = self.battery_cfg.round_power_w(
                cmd.charge_power_w or expected_max_chg,
                self.battery_cfg.max_charge_w,
            )
            exp_soc = int(
                max(
                    self.battery_cfg.min_soc_pct,
                    min(self.battery_cfg.max_soc_pct, cmd.target_soc_pct),
                )
            )
            # Marstek firmware automatically resets 42010 -> 0 once target SoC or ~100% is reached!
            target_reached = current_soc >= (exp_soc - 1.0) or current_soc >= 99.0
            if force_mode == FORCE_MODE_STOP and target_reached:
                logger.info(
                    "LADEN read-back: 42010=0 accepted as target SoC reached (SoC=%.1f%%, target=%d%%)",
                    current_soc,
                    exp_soc,
                )
                return True, f"target_reached (soc={current_soc:.1f}% >= {exp_soc}%)"

            ok = (
                rs485_ctrl == RS485_ENABLE
                and force_mode == FORCE_MODE_CHARGE
                and target_soc == exp_soc
                and force_chg_w == exp_chg_w
            )
            return ok, (
                f"rs485={rs485_ctrl:#x} force_mode={force_mode} "
                f"target_soc={target_soc} chg_w={force_chg_w} soc={current_soc:.1f}%"
            )

        return False, "unknown mode"

    async def apply_mode(
        self,
        cmd: ModeCommand,
        *,
        force: bool = False,
    ) -> tuple[bool, bool]:
        """Apply strategic mode to the Marstek (per-register write-on-change + read-back).

        Returns `(verified_ok, did_write)`.
        In Shadow Mode (`dry_run=True`), logs exact register diff and writes NOTHING.
        """
        if not force and self._last_applied == cmd and self._last_verified_registers:
            return True, False

        full_writes = self.build_register_writes(cmd)

        if self.cfg.dry_run:
            pending = (
                full_writes
                if (force or not self._last_verified_registers)
                else [
                    (addr, val)
                    for addr, val in full_writes
                    if self._last_verified_registers.get(addr) != val
                ]
            )
            if not pending:
                self._last_applied = cmd
                return True, False
            reg_str = ", ".join(f"{addr}={val}" for addr, val in pending)
            reason_suffix = f" | reason='{cmd.reason}'" if cmd.reason else ""
            logger.info(
                "[SHADOW MODE] Mode change -> %s (charge_w=%d, target_soc=%d%%)%s | writes: %s",
                cmd.mode.value,
                cmd.charge_power_w,
                cmd.target_soc_pct,
                reason_suffix,
                reg_str,
            )
            self._last_verified_registers.update(dict(pending))
            self._last_applied = cmd
            return True, False

        last_detail = ""
        did_write_any = False
        for attempt in range(1, self.cfg.readback_retries + 1):
            async with self._lock:
                await self._ensure_connected()
                # Re-evaluate pending registers AFTER `_ensure_connected()` (which clears cache on reconnect!)
                pending = (
                    full_writes
                    if (force or attempt > 1 or not self._last_verified_registers)
                    else [
                        (addr, val)
                        for addr, val in full_writes
                        if self._last_verified_registers.get(addr) != val
                    ]
                )
                if not pending:
                    self._last_applied = cmd
                    return True, False
                for addr, val in pending:
                    await self._write_reg(addr, val)
                did_write_any = True

            if self.cfg.readback_delay_s > 0:
                await asyncio.sleep(self.cfg.readback_delay_s)

            async with self._lock:
                await self._ensure_connected()
                soc_raw = float((await self._read_regs(REG_BATT_SOC, 1))[0])
                rs485_ctrl = (await self._read_regs(REG_RS485_CONTROL, 1))[0]
                force_block = await self._read_regs(REG_FORCE_MODE, 2)
                force_chg_w = (await self._read_regs(REG_FORCE_CHARGE_W, 1))[0]
                work_mode = (await self._read_regs(REG_USER_WORK_MODE, 1))[0]
                limit_block = await self._read_regs(REG_MAX_CHARGE_W, 2)

            ok, detail = self._verify_readback(
                cmd,
                rs485_ctrl=rs485_ctrl,
                force_mode=force_block[0],
                target_soc=force_block[1],
                force_chg_w=force_chg_w,
                work_mode=work_mode,
                max_chg_w=limit_block[0],
                max_dis_w=limit_block[1],
                current_soc=soc_raw,
            )
            last_detail = detail
            if ok:
                self._last_verified_registers = {
                    REG_RS485_CONTROL: rs485_ctrl,
                    REG_FORCE_MODE: force_block[0],
                    REG_TARGET_SOC: force_block[1],
                    REG_FORCE_CHARGE_W: force_chg_w,
                    REG_USER_WORK_MODE: work_mode,
                    REG_MAX_CHARGE_W: limit_block[0],
                    REG_MAX_DISCHARGE_W: limit_block[1],
                }
                self._last_applied = cmd
                logger.info(
                    "Applied & verified mode %s (attempt %d, wrote %d reg(s)): %s",
                    cmd.mode.value,
                    attempt,
                    len(pending),
                    detail,
                )
                return True, did_write_any

            # Clear verified cache on read-back mismatch so retry writes the complete sequence
            self._last_verified_registers.clear()
            logger.warning(
                "Modbus read-back mismatch for %s (attempt %d/%d): %s",
                cmd.mode.value,
                attempt,
                self.cfg.readback_retries,
                detail,
            )

        logger.error(
            "Modbus read-back verification FAILED for %s after %d attempts: %s",
            cmd.mode.value,
            self.cfg.readback_retries,
            last_detail,
        )
        return False, did_write_any

    @property
    def uptime_pct(self) -> float:
        if self.poll_attempts == 0:
            return 100.0
        return round((self.poll_successes / self.poll_attempts) * 100.0, 1)

    def reset_daily_uptime(self) -> None:
        self.poll_attempts = 0
        self.poll_successes = 0
