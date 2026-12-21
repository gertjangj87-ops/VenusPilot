"""Module 4: Marstek Venus E 3.0 Modbus TCP driver & safety watchdog.

Key safety guarantees:
- Single TCP connection (:502) protected by an `asyncio.Lock`.
- Shadow Mode (`dry_run=True` default): full polling, zero register writes.
- Write-on-change only (minimizes flash/EEPROM wear).
- Strict CHARGE write sequence: `42020` (power) and `42011` (TARGET_SOC) ALWAYS
  written first; `42000` (0x55AA) / `42010=1` order configurable (`probe-modbus` verified).
- Read-back verification (trust, but verify) that treats automatic `42010 -> 0` reset
  when `SoC >= target_soc` (or ~100%) as normal target completion, NOT an error.
- BMS 0% / sudden SoC glitch filter + periodic 100% LFP balancing tracker.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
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
REG_TARGET_SOC = 42011          # uint16 % (crash safety net for CHARGE)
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
FORCE_MODE_DISCHARGE = 2


def _to_int16(reg: int) -> int:
    val = reg & 0xFFFF
    return val - 0x10000 if val >= 0x8000 else val


def _to_uint32(hi: int, lo: int) -> int:
    return ((hi & 0xFFFF) << 16) | (lo & 0xFFFF)


def _to_int32(hi: int, lo: int) -> int:
    val = _to_uint32(hi, lo)
    return val - 0x100000000 if val >= 0x80000000 else val


_DRIFT_BACKOFF_STEPS_S: tuple[float, ...] = (30.0, 300.0, 900.0, 3600.0)
_DRIFT_CIRCUIT_BREAKER_FAILURES = 3
_DRIFT_CIRCUIT_COOLDOWN_S = 3600.0
_MAX_PLAUSIBLE_AC_POWER_W = 5000
_MAX_PLAUSIBLE_BATT_VOLTAGE_V = 100.0


class SocGlitchFilter:
    """Filters transient Marstek BMS 0% glitches and physically impossible SoC jumps."""

    def __init__(self, max_jump_pct: float = 15.0, confirm_reads: int = 3) -> None:
        self.max_jump_pct = max_jump_pct
        self.confirm_reads = max(1, confirm_reads)
        self.last_valid_soc: float | None = None
        self._suspect_count: int = 0
        self._suspect_value: float | None = None
        self._glitches_suppressed: int = 0

    @property
    def is_settled(self) -> bool:
        """True once at least one confirmed non-glitch SoC reading has been accepted."""
        return self.last_valid_soc is not None

    def consume_glitches_suppressed(self) -> int:
        """Return and reset count of suppressed BMS SoC glitches since last consume."""
        count = self._glitches_suppressed
        self._glitches_suppressed = 0
        return count

    def filter(self, raw_soc: float) -> float:
        # Out-of-range hardware value
        if raw_soc < 0.0 or raw_soc > 100.0:
            self._glitches_suppressed += 1
            if self.last_valid_soc is not None:
                logger.warning("Ignoring out-of-range SoC=%.1f%%; holding %.1f%%", raw_soc, self.last_valid_soc)
                return self.last_valid_soc
            return max(0.0, min(100.0, raw_soc))

        if self.last_valid_soc is None:
            # Avoid locking onto an initial 0% glitch on startup until confirmed
            if raw_soc == 0.0 and self.confirm_reads > 1:
                self._suspect_count += 1
                if self._suspect_count < self.confirm_reads:
                    self._glitches_suppressed += 1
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

            self._glitches_suppressed += 1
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
        # Cumulative elapsed seconds at SoC >= 98% in an active charging context
        # (paused rather than wiped during price-peak pauses in HOLD, persisted across restarts).
        self._high_soc_elapsed_s: float = 0.0
        self._last_high_soc_obs_mono: float | None = None
        self._low_soc_reset_streak: int = 0
        self._taper_since_mono: float | None = None
        self._taper_high_power_streak: int = 0

    @property
    def high_soc_elapsed_s(self) -> float:
        return self._high_soc_elapsed_s

    def restore_high_soc_elapsed_s(self, seconds: float) -> None:
        """Restore persisted cumulative balance timeout progress after container restart."""
        self._high_soc_elapsed_s = max(0.0, float(seconds))
        self._last_high_soc_obs_mono = None
        self._low_soc_reset_streak = 0

    @staticmethod
    def _resolve_mono(now_mono: float | None) -> float:
        return now_mono if now_mono is not None else time.monotonic()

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
        now_mono: float | None = None,
    ) -> bool:
        """Observe live telemetry during balancing. Returns `True` when 100% balance is complete.

        Uses monotonic elapsed durations (immune to NTP clock jumps):
        - Only advances/completes timers when genuinely in a charging context (`CHARGE`,
          `HOLD`/`DISCHARGE` with real PV surplus > 100 W, or firmware auto-reset of
          `42010 -> 0` during `CHARGE` at `SoC >= 98%`).
        - Requires 3 consecutive polls `< 97%` before resetting `_high_soc_elapsed_s` so
          a single 1-poll 97% BMS quantization dip never wipes 119 minutes of progress.
        - `_taper_since_mono` only resets after 2 consecutive polls with `|AC| > 80 W`.
        """
        if not is_actively_charging_context and not firmware_reset_done:
            # Pause cumulative timeout timer; only wipe after 3 consecutive polls < 97%
            self._last_high_soc_obs_mono = None
            if soc_pct < 97.0:
                self._low_soc_reset_streak += 1
                if self._low_soc_reset_streak >= 3:
                    self._high_soc_elapsed_s = 0.0
                    self._low_soc_reset_streak = 0
            else:
                self._low_soc_reset_streak = 0
            self._taper_since_mono = None
            self._taper_high_power_streak = 0
            return False

        ts_mono = self._resolve_mono(now_mono)

        if soc_pct >= 98.0:
            self._low_soc_reset_streak = 0
            if self._last_high_soc_obs_mono is not None:
                dt_s = max(0.0, ts_mono - self._last_high_soc_obs_mono)
                self._high_soc_elapsed_s += dt_s
            self._last_high_soc_obs_mono = ts_mono
            if self._high_soc_elapsed_s >= self.cfg.balance_timeout_minutes * 60.0:
                logger.info(
                    "100%% balancing completed via hard safety timeout (%d min cumulative at SoC>=98%%)",
                    self.cfg.balance_timeout_minutes,
                )
                self.reset()
                return True
        elif soc_pct >= 97.0:
            # Hysteresis band (97..98%): pause without wiping progress on 1-poll BMS dip
            self._last_high_soc_obs_mono = None
            self._low_soc_reset_streak = 0
        else:
            self._last_high_soc_obs_mono = None
            self._low_soc_reset_streak += 1
            if self._low_soc_reset_streak >= 3:
                self._high_soc_elapsed_s = 0.0
                self._low_soc_reset_streak = 0

        taper_soc_ok = soc_pct >= 99.0 or (firmware_reset_done and soc_pct >= 98.0)
        if taper_soc_ok:
            if firmware_reset_done or abs(ac_power_w) <= self.cfg.balance_taper_w:
                self._taper_high_power_streak = 0
                if self._taper_since_mono is None:
                    self._taper_since_mono = ts_mono
                if (ts_mono - self._taper_since_mono) >= self.cfg.balance_taper_minutes * 60.0:
                    logger.info(
                        "100%% balancing completed via low taper current (|P|<=%dW for %d min at SoC=%.1f%%)",
                        self.cfg.balance_taper_w,
                        self.cfg.balance_taper_minutes,
                        soc_pct,
                    )
                    self.reset()
                    return True
            elif abs(ac_power_w) > 80:
                self._taper_high_power_streak += 1
                if self._taper_high_power_streak >= 2:
                    self._taper_since_mono = None
            # else: 50 W < |AC| <= 80 W deadband: keep both `_taper_since_mono` and
            # `_taper_high_power_streak` unchanged so alternating 100W/75W cannot keep taper alive forever.
        else:
            self._taper_since_mono = None
            self._taper_high_power_streak = 0

        return False

    def reset(self) -> None:
        self._high_soc_elapsed_s = 0.0
        self._last_high_soc_obs_mono = None
        self._low_soc_reset_streak = 0
        self._taper_since_mono = None
        self._taper_high_power_streak = 0


@dataclass(frozen=True)
class ModeCommand:
    """Desired strategic command to apply over Modbus TCP."""

    mode: BatteryMode
    charge_power_w: int | None = None
    discharge_power_w: int | None = None
    target_soc_pct: int = 100
    reason: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if self.mode != BatteryMode.CHARGE:
            object.__setattr__(self, "charge_power_w", None)
        if self.mode != BatteryMode.EXPORT:
            object.__setattr__(self, "discharge_power_w", None)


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
        self._last_attempted: ModeCommand | None = None
        self._last_verified_registers: dict[int, int] = {}
        self._applying_mode: bool = False
        self._drift_detected: bool = False
        self._drift_streak: int = 0
        self._drift_consecutive_failures: int = 0
        self._drift_next_retry_mono: float | None = None
        self._drift_circuit_open: bool = False
        self._drift_circuit_opened_mono: float | None = None
        self._drift_circuit_probe_allowed: bool = False
        self._drift_circuit_alert_pending: bool = False
        self._first_failure_mono: float | None = None
        self._outage_alerted: bool = False
        self.poll_successes: int = 0
        self.poll_attempts: int = 0
        self._write_register_calls: int = 0

    def consume_write_register_calls(self) -> int:
        """Return and reset count of real Modbus `write_register` calls since last consume."""
        count = self._write_register_calls
        self._write_register_calls = 0
        return count

    @property
    def last_verified_registers(self) -> dict[int, int]:
        return dict(self._last_verified_registers)

    @property
    def drift_circuit_open(self) -> bool:
        return self._drift_circuit_open

    def invalidate_verified_registers(self) -> None:
        self._last_verified_registers.clear()

    def reset_drift_circuit_breaker(self) -> None:
        """Reset drift recovery backoff & circuit breaker (new command, clean poll, or override)."""
        self._drift_detected = False
        self._drift_streak = 0
        self._drift_consecutive_failures = 0
        self._drift_next_retry_mono = None
        self._drift_circuit_open = False
        self._drift_circuit_opened_mono = None
        self._drift_circuit_probe_allowed = False
        self._drift_circuit_alert_pending = False

    def consume_drift(self) -> bool:
        """Return True once if `poll()` detected external register drift requiring recovery write."""
        flag = self._drift_detected
        self._drift_detected = False
        return flag

    def consume_drift_circuit_alert(self) -> bool:
        """Return True once when the drift circuit breaker transitions to OPEN."""
        flag = self._drift_circuit_alert_pending
        self._drift_circuit_alert_pending = False
        return flag

    def _safe_close_client(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception as exc:
                logger.debug("Ignoring close error: %s", exc)

    def _configure_tcp_keepalive(self) -> None:
        """Enable aggressive TCP keepalives (30s idle / 10s interval / 3 probes) on the Modbus socket."""
        if self._client is None:
            return
        transport = getattr(getattr(self._client, "ctx", None), "transport", None) or getattr(
            self._client, "transport", None
        )
        if transport is None or not hasattr(transport, "get_extra_info"):
            return
        sock = transport.get_extra_info("socket")
        if sock is None or not hasattr(sock, "setsockopt"):
            return
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
            elif hasattr(socket, "TCP_KEEPALIVE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, 30)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except OSError as exc:
            logger.debug("Could not apply TCP keepalive options to Modbus socket: %s", exc)

    async def _inter_request_pause(self) -> None:
        if self.cfg.inter_request_delay_ms > 0:
            await asyncio.sleep(self.cfg.inter_request_delay_ms / 1000.0)

    async def close(self) -> None:
        async with self._lock:
            self._last_verified_registers.clear()
            if self._client is not None and getattr(self._client, "connected", False):
                self._safe_close_client()

    async def _ensure_connected(self) -> None:
        if self._client is None:
            self._client = AsyncModbusTcpClient(
                host=self.cfg.host,
                port=self.cfg.port,
                timeout=self.cfg.timeout_s,
                retries=self.cfg.retries,
                reconnect_delay=0,
            )
        if not getattr(self._client, "connected", False):
            # Clear cached register state on reconnect so full sequence is re-written cleanly
            self._last_verified_registers.clear()
            ok = await self._client.connect()
            if not ok:
                self._safe_close_client()
                raise ConnectionError(
                    f"Failed to connect Modbus TCP to {self.cfg.host}:{self.cfg.port}"
                )
            self._configure_tcp_keepalive()

    async def _read_regs(self, address: int, count: int) -> list[int]:
        resp = await self._client.read_holding_registers(
            address=address,
            count=count,
            device_id=self.cfg.unit_id,
        )
        if resp is None or resp.isError():
            raise IOError(f"Modbus read error at reg {address} (count={count}): {resp}")
        return list(resp.registers)

    async def _write_reg(self, address: int, value: int) -> None:
        self._write_register_calls += 1
        resp = await self._client.write_register(
            address=address,
            value=int(value),
            device_id=self.cfg.unit_id,
        )
        if resp is None or resp.isError():
            raise IOError(f"Modbus write error at reg {address} value={value}: {resp}")

    async def poll(
        self,
        *,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
    ) -> ModbusTelemetry:
        """Read all live metrics and control registers under the single connection lock.

        Seeds `_last_verified_registers` on cold start (avoiding unnecessary cold-start
        `42010=0` writes when already `0`), rejects implausible hardware sentinel readings,
        and detects external register drift with backoff & circuit breaker protection.
        """
        self.poll_attempts += 1
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts_mono = now_mono if now_mono is not None else time.monotonic()
        async with self._lock:
            try:
                await self._ensure_connected()
                batt_block = await self._read_regs(REG_BATT_VOLTAGE, 5)    # 32100..32104
                await self._inter_request_pause()
                ac_block = await self._read_regs(REG_AC_VOLTAGE, 4)        # 32200..32203
                await self._inter_request_pause()
                energy_block = await self._read_regs(REG_TOTAL_CHARGE_KWH, 4)  # 33000..33003
                await self._inter_request_pause()
                inv_state = (await self._read_regs(REG_INVERTER_STATE, 1))[0]
                await self._inter_request_pause()
                rs485_ctrl = (await self._read_regs(REG_RS485_CONTROL, 1))[0]
                await self._inter_request_pause()
                force_block = await self._read_regs(REG_FORCE_MODE, 2)     # 42010..42011
                await self._inter_request_pause()
                force_pwr_block = await self._read_regs(REG_FORCE_CHARGE_W, 2)  # 42020..42021
                force_chg_w, force_dis_w = force_pwr_block[0], force_pwr_block[1]
                await self._inter_request_pause()
                work_mode = (await self._read_regs(REG_USER_WORK_MODE, 1))[0]
                await self._inter_request_pause()
                limit_block = await self._read_regs(REG_MAX_CHARGE_W, 2)   # 44002..44003
            except Exception:
                if self._first_failure_mono is None:
                    self._first_failure_mono = ts_mono
                # Force reconnect on next attempt
                self._safe_close_client()
                raise

        batt_v = round(batt_block[0] * 0.01, 2)
        batt_a = round(_to_int16(batt_block[1]) * 0.01, 2)
        batt_dc_w = _to_int32(batt_block[2], batt_block[3])
        soc_raw = float(batt_block[4])

        ac_v = round(ac_block[0] * 0.1, 1)
        ac_w = _to_int32(ac_block[2], ac_block[3])
        if self.cfg.ac_power_invert_sign:
            ac_w = -ac_w

        # Plausibility sentinel guard (e.g. rejects 0x8000_0000 = -2147483648 W or corrupt batt_v)
        if abs(ac_w) > _MAX_PLAUSIBLE_AC_POWER_W or not (0.0 <= batt_v <= _MAX_PLAUSIBLE_BATT_VOLTAGE_V):
            if self._first_failure_mono is None:
                self._first_failure_mono = ts_mono
            logger.warning(
                "Rejecting implausible Modbus sentinel telemetry (ac_power_w=%d, batt_v=%.2f V)",
                ac_w,
                batt_v,
            )
            raise ValueError(
                f"Implausible Modbus telemetry sentinel (ac_power_w={ac_w}, batt_v={batt_v})"
            )

        self.poll_successes += 1
        self._first_failure_mono = None
        soc_filtered = self.soc_filter.filter(soc_raw)

        total_chg = round(_to_uint32(energy_block[0], energy_block[1]) * 0.01, 2)
        total_dis = round(_to_uint32(energy_block[2], energy_block[3]) * 0.01, 2)

        polled_ctrl = {
            REG_RS485_CONTROL: rs485_ctrl,
            REG_FORCE_MODE: force_block[0],
            REG_TARGET_SOC: force_block[1],
            REG_FORCE_CHARGE_W: force_chg_w,
            REG_FORCE_DISCHARGE_W: force_dis_w,
            REG_USER_WORK_MODE: work_mode,
            REG_MAX_CHARGE_W: limit_block[0],
            REG_MAX_DISCHARGE_W: limit_block[1],
        }
        self._reconcile_polled_registers(polled_ctrl, soc_filtered=soc_filtered, now_mono=ts_mono)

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
            force_discharge_power_reg=force_dis_w,
            user_work_mode_reg=work_mode,
            max_charge_reg=limit_block[0],
            max_discharge_reg=limit_block[1],
        )

    def _reconcile_polled_registers(
        self,
        polled_ctrl: dict[int, int],
        *,
        soc_filtered: float,
        now_mono: float | None = None,
    ) -> None:
        """Seed cold-start register cache and detect external drift with backoff & circuit breaker."""
        # Do NOT flag our own in-progress mode transition during the 3s read-back delay!
        if self._applying_mode:
            return

        if not self._last_verified_registers and self._last_applied is None:
            # Cold-start seeding: prevents writing 42010=0 on boot if already 0
            self._last_verified_registers = dict(polled_ctrl)
            return

        if self.cfg.dry_run or self._last_applied is None:
            if self._last_applied is None:
                self._last_verified_registers = dict(polled_ctrl)
            return

        cmd = self._last_applied
        expected = dict(self.build_register_writes(cmd))
        ts_mono = now_mono if now_mono is not None else time.monotonic()

        # Exemption: during CHARGE, Marstek firmware automatically resets 42010 -> 0 once target SoC reached
        # (for target==100%, accept SoC >= 98% to avoid EEPROM write-loops during 100% balancing).
        if cmd.mode == BatteryMode.CHARGE:
            exp_soc = int(
                max(
                    self.battery_cfg.min_soc_pct,
                    min(self.battery_cfg.max_soc_pct, cmd.target_soc_pct),
                )
            )
            target_reached = (
                soc_filtered >= (exp_soc - 1.0)
                or (exp_soc >= 100 and soc_filtered >= 98.0)
                or soc_filtered >= 99.0
            )
            if polled_ctrl.get(REG_FORCE_MODE) == FORCE_MODE_STOP and target_reached:
                self._last_verified_registers = dict(polled_ctrl)
                self.reset_drift_circuit_breaker()
                return

        if cmd.mode == BatteryMode.EXPORT:
            if (
                polled_ctrl.get(REG_FORCE_MODE) == FORCE_MODE_STOP
                and soc_filtered <= (self.battery_cfg.min_soc_pct + 1.0)
            ):
                self._last_verified_registers = dict(polled_ctrl)
                self.reset_drift_circuit_breaker()
                return

        mismatches = [
            f"{addr}: got={polled_ctrl.get(addr)} exp={exp_val}"
            for addr, exp_val in expected.items()
            if polled_ctrl.get(addr) != exp_val
        ]
        if not mismatches:
            self._last_verified_registers = dict(polled_ctrl)
            self.reset_drift_circuit_breaker()
            return

        # Register drift detected: clear cache, but gate recovery writes via circuit breaker + backoff
        self._last_verified_registers.clear()
        if self._drift_circuit_open:
            opened = self._drift_circuit_opened_mono or 0.0
            if (ts_mono - opened) >= _DRIFT_CIRCUIT_COOLDOWN_S:
                # Auto-probe after 60m cooldown for ONE fresh attempt (e.g. BMS fault recovered)
                self._drift_circuit_opened_mono = ts_mono
                self._drift_circuit_probe_allowed = True
                self._drift_detected = True
                logger.warning(
                    "Modbus drift circuit breaker 60m cooldown elapsed (mode=%s: %s); allowing 1 recovery probe",
                    cmd.mode.value,
                    ", ".join(mismatches),
                )
            else:
                logger.debug(
                    "Suppressing Modbus drift recovery while circuit breaker OPEN (mode=%s, %.0fs left)",
                    cmd.mode.value,
                    _DRIFT_CIRCUIT_COOLDOWN_S - (ts_mono - opened),
                )
            return

        if self._drift_next_retry_mono is not None and ts_mono < self._drift_next_retry_mono:
            logger.debug(
                "Suppressing Modbus drift recovery during backoff (mode=%s, %.0fs left)",
                cmd.mode.value,
                self._drift_next_retry_mono - ts_mono,
            )
            return

        backoff_idx = min(self._drift_streak, len(_DRIFT_BACKOFF_STEPS_S) - 1)
        backoff_s = _DRIFT_BACKOFF_STEPS_S[backoff_idx]
        self._drift_streak += 1
        self._drift_next_retry_mono = ts_mono + backoff_s
        self._drift_detected = True
        logger.warning(
            "Modbus register drift detected during poll (mode=%s, streak=%d, next_backoff=%.0fs): %s; "
            "clearing verified cache for recovery",
            cmd.mode.value,
            self._drift_streak,
            backoff_s,
            ", ".join(mismatches),
        )

    def check_outage(
        self,
        *,
        now_utc: datetime | None = None,  # noqa: ARG002 - kept for backwards signature compatibility
        now_mono: float | None = None,
    ) -> tuple[bool, bool]:
        """Return `(should_alert_outage, should_alert_recovery)` using monotonic elapsed time."""
        ts_mono = now_mono if now_mono is not None else time.monotonic()
        if self._first_failure_mono is None:
            if self._outage_alerted:
                self._outage_alerted = False
                return False, True
            return False, False

        down_s = max(0.0, ts_mono - self._first_failure_mono)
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

        if cmd.mode == BatteryMode.DISCHARGE:
            return [
                (REG_FORCE_MODE, FORCE_MODE_STOP),
                (REG_RS485_CONTROL, RS485_DISABLE),
                (REG_USER_WORK_MODE, WORK_MODE_SELF_CONSUMPTION),
                (REG_MAX_CHARGE_W, max_chg),
                (REG_MAX_DISCHARGE_W, max_dis),
            ]

        if cmd.mode in {BatteryMode.HOLD, BatteryMode.EV_PAUSE}:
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

        if cmd.mode == BatteryMode.CHARGE:
            desired_chg_w = max_chg if cmd.charge_power_w is None else cmd.charge_power_w
            chg_w = self.battery_cfg.round_power_w(
                desired_chg_w,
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

        if cmd.mode == BatteryMode.EXPORT:
            desired_dis_w = max_dis if cmd.discharge_power_w is None else cmd.discharge_power_w
            dis_w = self.battery_cfg.round_power_w(
                desired_dis_w,
                self.battery_cfg.max_discharge_w,
            )
            # Always write 42021 (force discharge power) BEFORE activating 42010=2!
            if self.cfg.enable_rs485_before_force_mode:
                return [
                    (REG_FORCE_DISCHARGE_W, dis_w),
                    (REG_RS485_CONTROL, RS485_ENABLE),
                    (REG_FORCE_MODE, FORCE_MODE_DISCHARGE),
                ]
            return [
                (REG_FORCE_DISCHARGE_W, dis_w),
                (REG_FORCE_MODE, FORCE_MODE_DISCHARGE),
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
        force_dis_w: int = 0,
        work_mode: int,
        max_chg_w: int,
        max_dis_w: int,
        current_soc: float,
    ) -> tuple[bool, str]:
        """Validate read-back registers against desired ModeCommand.

        Explicitly allows automatic reset of `42010` to `0` during `CHARGE` when
        the battery has already reached `target_soc` (or ~100%).
        """
        expected_max_chg = self.battery_cfg.round_power_w(
            self.battery_cfg.max_charge_w, self.battery_cfg.max_charge_w
        )
        expected_max_dis = self.battery_cfg.round_power_w(
            self.battery_cfg.max_discharge_w, self.battery_cfg.max_discharge_w
        )

        if cmd.mode == BatteryMode.DISCHARGE:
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

        if cmd.mode in {BatteryMode.HOLD, BatteryMode.EV_PAUSE}:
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

        if cmd.mode == BatteryMode.CHARGE:
            desired_chg_w = expected_max_chg if cmd.charge_power_w is None else cmd.charge_power_w
            exp_chg_w = self.battery_cfg.round_power_w(
                desired_chg_w,
                self.battery_cfg.max_charge_w,
            )
            exp_soc = int(
                max(
                    self.battery_cfg.min_soc_pct,
                    min(self.battery_cfg.max_soc_pct, cmd.target_soc_pct),
                )
            )
            # Marstek firmware automatically resets 42010 -> 0 once target SoC (or >=98% at 100% target) is reached!
            target_reached = (
                current_soc >= (exp_soc - 1.0)
                or (exp_soc >= 100 and current_soc >= 98.0)
                or current_soc >= 99.0
            )
            if force_mode == FORCE_MODE_STOP and target_reached:
                logger.info(
                    "CHARGE read-back: 42010=0 accepted as target SoC reached (SoC=%.1f%%, target=%d%%)",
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

        if cmd.mode == BatteryMode.EXPORT:
            desired_dis_w = expected_max_dis if cmd.discharge_power_w is None else cmd.discharge_power_w
            exp_dis_w = self.battery_cfg.round_power_w(
                desired_dis_w,
                self.battery_cfg.max_discharge_w,
            )
            if force_mode == FORCE_MODE_STOP and current_soc <= (self.battery_cfg.min_soc_pct + 1.0):
                logger.info(
                    "EXPORT read-back: 42010=0 accepted as min SoC cutoff reached (SoC=%.1f%% <= %.1f%%)",
                    current_soc,
                    self.battery_cfg.min_soc_pct,
                )
                return True, f"min_soc_reached (soc={current_soc:.1f}%)"
            ok = (
                rs485_ctrl == RS485_ENABLE
                and force_mode == FORCE_MODE_DISCHARGE
                and force_dis_w == exp_dis_w
            )
            return ok, (
                f"rs485={rs485_ctrl:#x} force_mode={force_mode} "
                f"dis_w={force_dis_w} soc={current_soc:.1f}%"
            )

        return False, "unknown mode"

    async def apply_mode(
        self,
        cmd: ModeCommand,
        *,
        force: bool = False,
        now_mono: float | None = None,
    ) -> tuple[bool, bool]:
        """Apply strategic mode to the Marstek (per-register write-on-change + read-back).

        Returns `(verified_ok, did_write)`.
        In Shadow Mode (`dry_run=True`), logs exact register diff and writes NOTHING.
        """
        # Reset drift circuit breaker ONLY when forced OR when a genuinely different command is attempted
        # (keyed on `_last_attempted`, NOT `_last_applied`, so repeated failures of a new command stay gated!).
        if force or (self._last_attempted is not None and cmd != self._last_attempted):
            self.reset_drift_circuit_breaker()

        full_writes = self.build_register_writes(cmd)
        cache_matches_all = bool(self._last_verified_registers) and all(
            self._last_verified_registers.get(addr) == val for addr, val in full_writes
        )
        if not force and self._last_applied == cmd and cache_matches_all:
            self._last_attempted = cmd
            return True, False

        ts_mono = now_mono if now_mono is not None else time.monotonic()
        if not force and self._drift_circuit_open:
            opened = self._drift_circuit_opened_mono or 0.0
            cooldown_elapsed = (ts_mono - opened) >= _DRIFT_CIRCUIT_COOLDOWN_S
            if self._drift_circuit_probe_allowed or cooldown_elapsed:
                self._drift_circuit_probe_allowed = False
                self._drift_circuit_opened_mono = ts_mono
            else:
                logger.warning(
                    "Suppressing Modbus apply_mode(%s) while drift circuit breaker OPEN (%.0fs left)",
                    cmd.mode.value,
                    max(0.0, _DRIFT_CIRCUIT_COOLDOWN_S - (ts_mono - opened)),
                )
                return False, False

        self._last_attempted = cmd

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
            logged_pwr_w = (
                (
                    self.battery_cfg.max_charge_w
                    if cmd.charge_power_w is None
                    else cmd.charge_power_w
                )
                if cmd.mode == BatteryMode.CHARGE
                else (
                    (
                        self.battery_cfg.max_discharge_w
                        if cmd.discharge_power_w is None
                        else cmd.discharge_power_w
                    )
                    if cmd.mode == BatteryMode.EXPORT
                    else 0
                )
            )
            logger.info(
                "[SHADOW MODE] Mode change -> %s (power_w=%d, target_soc=%d%%)%s | writes: %s",
                cmd.mode.value,
                logged_pwr_w,
                cmd.target_soc_pct,
                reason_suffix,
                reg_str,
            )
            self._last_verified_registers.update(dict(pending))
            self._last_applied = cmd
            return True, False

        last_detail = ""
        did_write_any = False
        self._applying_mode = True
        try:
            for attempt in range(1, self.cfg.readback_retries + 1):
                async with self._lock:
                    try:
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
                        for idx_w, (addr, val) in enumerate(pending):
                            if idx_w > 0:
                                await self._inter_request_pause()
                            await self._write_reg(addr, val)
                        did_write_any = True
                    except Exception:
                        self._safe_close_client()
                        raise

                if self.cfg.readback_delay_s > 0:
                    await asyncio.sleep(self.cfg.readback_delay_s)

                async with self._lock:
                    try:
                        await self._ensure_connected()
                        soc_raw = float((await self._read_regs(REG_BATT_SOC, 1))[0])
                        await self._inter_request_pause()
                        rs485_ctrl = (await self._read_regs(REG_RS485_CONTROL, 1))[0]
                        await self._inter_request_pause()
                        force_block = await self._read_regs(REG_FORCE_MODE, 2)
                        await self._inter_request_pause()
                        force_pwr_block = await self._read_regs(REG_FORCE_CHARGE_W, 2)
                        force_chg_w, force_dis_w = force_pwr_block[0], force_pwr_block[1]
                        await self._inter_request_pause()
                        work_mode = (await self._read_regs(REG_USER_WORK_MODE, 1))[0]
                        await self._inter_request_pause()
                        limit_block = await self._read_regs(REG_MAX_CHARGE_W, 2)
                    except Exception:
                        self._safe_close_client()
                        raise

                if 0.0 <= soc_raw <= 100.0:
                    verify_soc: float | None = soc_raw
                elif self.soc_filter.last_valid_soc is not None:
                    logger.warning(
                        "Modbus read-back returned out-of-range SoC=%.1f%%; using last valid SoC=%.1f%%",
                        soc_raw,
                        self.soc_filter.last_valid_soc,
                    )
                    verify_soc = self.soc_filter.last_valid_soc
                else:
                    logger.warning(
                        "Modbus read-back returned out-of-range SoC=%.1f%% with no valid fallback; failing read-back",
                        soc_raw,
                    )
                    verify_soc = None

                if verify_soc is None:
                    ok, detail = False, f"out-of-range read-back soc={soc_raw:.1f}%"
                else:
                    ok, detail = self._verify_readback(
                        cmd,
                        rs485_ctrl=rs485_ctrl,
                        force_mode=force_block[0],
                        target_soc=force_block[1],
                        force_chg_w=force_chg_w,
                        force_dis_w=force_dis_w,
                        work_mode=work_mode,
                        max_chg_w=limit_block[0],
                        max_dis_w=limit_block[1],
                        current_soc=verify_soc,
                    )
                last_detail = detail
                if ok:
                    self._last_verified_registers = {
                        REG_RS485_CONTROL: rs485_ctrl,
                        REG_FORCE_MODE: force_block[0],
                        REG_TARGET_SOC: force_block[1],
                        REG_FORCE_CHARGE_W: force_chg_w,
                        REG_FORCE_DISCHARGE_W: force_dis_w,
                        REG_USER_WORK_MODE: work_mode,
                        REG_MAX_CHARGE_W: limit_block[0],
                        REG_MAX_DISCHARGE_W: limit_block[1],
                    }
                    self._last_applied = cmd
                    self.reset_drift_circuit_breaker()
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

            # All read-back retries failed: advance exponential backoff & trip circuit breaker at 3 failures
            self._drift_consecutive_failures += 1
            backoff_idx = min(self._drift_consecutive_failures - 1, len(_DRIFT_BACKOFF_STEPS_S) - 1)
            self._drift_next_retry_mono = ts_mono + _DRIFT_BACKOFF_STEPS_S[backoff_idx]
            if self._drift_consecutive_failures >= _DRIFT_CIRCUIT_BREAKER_FAILURES:
                if not self._drift_circuit_open:
                    self._drift_circuit_alert_pending = True
                    logger.critical(
                        "Modbus drift circuit breaker OPEN after %d consecutive read-back failures for %s "
                        "(%s); halting recovery writes for 60m to protect flash/EEPROM",
                        self._drift_consecutive_failures,
                        cmd.mode.value,
                        last_detail,
                    )
                self._drift_circuit_open = True
                self._drift_circuit_opened_mono = ts_mono
            logger.error(
                "Modbus read-back verification FAILED for %s after %d attempts: %s",
                cmd.mode.value,
                self.cfg.readback_retries,
                last_detail,
            )
            return False, did_write_any
        finally:
            self._applying_mode = False

    @property
    def uptime_pct(self) -> float:
        if self.poll_attempts == 0:
            return 100.0
        return round((self.poll_successes / self.poll_attempts) * 100.0, 1)

    def reset_daily_uptime(self) -> None:
        self.poll_attempts = 0
        self.poll_successes = 0
