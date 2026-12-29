"""Module 4: Marstek Venus E 3.0 Modbus TCP driver & safety watchdog.

Key safety guarantees:
- Single TCP connection (:502) protected by an `asyncio.Lock` + hard `asyncio.wait_for` bounds.
- Shadow Mode (`dry_run=True` default): full polling, zero register writes (tracks shadow writes separately).
- Write-on-change with explicit EEPROM (`43000`, `44002`, `44003`) vs. RAM (`42000`–`42021`) preservation.
- Strict Gen 3 CHARGE/EXPORT write sequence: `42000` (`0x55AA`) enabled first, `42020`/`42021` (power)
  and `42011` (`TARGET_SOC`) written before `42010` (`FORCE_MODE`), and `42010` always re-asserted last
  even on incremental `42011` / power updates (because Gen 3 resets `42010 -> 0` when `42011` is written).
- Read-back verification + 60m drift/error circuit breaker across both mismatches and Modbus exceptions.
- OTA firmware update (`35100 == 5`) write suppression, extended sentinel guards, BMS glitch filter & LFP balancing.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from datetime import datetime, timezone
from typing import Any

from pymodbus.client import AsyncModbusTcpClient

from venuspilot.adapters.batteries.base import BatteryCapabilities, empty_modbus_stats
from venuspilot.adapters.registry import register_battery
from venuspilot.core.config import BatteryConfig, ModbusConfig, Settings
from venuspilot.core.models import BatteryMode, BatteryTelemetry, NeutralStrategy
from venuspilot.core.safety import BalanceMonitor, ModeCommand, SocGlitchFilter

logger = logging.getLogger("venuspilot.modbus")

# Marstek Venus E 3.0 (Gen 3) Holding Register addresses
REG_BATT_POWER_DC = 30001       # int16  * 1 W (1 reg; DC battery bus)
REG_AC_POWER = 30006            # int16  * 1 W (1 reg; AC plug side; + = discharge, - = charge in evcc)
REG_BATT_VOLTAGE = 30100        # uint16 * 0.01 V (Gen 3; verify vs 32100 on V148)
REG_BATT_CURRENT = 30101        # int16  * 0.1 A (Gen 3: 0.1 A scale, NOT 0.01 A)
REG_EMS_VERSION = 30200         # uint16 (diagnostic; >=1000 uses 0.1 scale)
REG_VMS_VERSION = 30202         # uint16 (diagnostic)
REG_BMS_VERSION = 30204         # uint16 (diagnostic)
REG_BATT_VOLTAGE_LEGACY = 32100 # uint16 * 0.01 V (legacy / Gen 1-2 reference for probe-battery)
REG_BATT_SOC = 32104            # uint16 * 1 % (legacy / Gen 1-2 fallback)
REG_AC_VOLTAGE = 32200          # uint16 * 0.1 V (read standalone count=1)
REG_TOTAL_CHARGE_KWH = 33000    # uint32 * 0.01 kWh (33000..33001, high word first)
REG_TOTAL_DISCHARGE_KWH = 33002 # uint32 * 0.01 kWh (33002..33003, high word first)
REG_BATT_SOC_GEN3 = 34002       # uint16 * 0.1 % (Gen 3 V144+ high-resolution SoC)
REG_INVERTER_STATE = 35100      # uint16 (0=sleep, 1=standby, 2=charge, 3=discharge, 4=backup, 5=OTA, 6=bypass)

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
INVERTER_STATE_OTA = 5

# Explicit hardware persistence classification (protects flash/EEPROM endurance on V144-V150)
EEPROM_REGISTERS: frozenset[int] = frozenset({
    REG_USER_WORK_MODE,   # 43000
    REG_MAX_CHARGE_W,     # 44002
    REG_MAX_DISCHARGE_W,  # 44003
})
RAM_REGISTERS: frozenset[int] = frozenset({
    REG_RS485_CONTROL,     # 42000
    REG_FORCE_MODE,        # 42010
    REG_TARGET_SOC,        # 42011
    REG_FORCE_CHARGE_W,    # 42020
    REG_FORCE_DISCHARGE_W, # 42021
})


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
_MIN_PLAUSIBLE_BATT_VOLTAGE_V = 10.0
_MAX_PLAUSIBLE_BATT_VOLTAGE_V = 100.0
_MAX_PLAUSIBLE_AC_VOLTAGE_V = 350.0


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
        self.capabilities = BatteryCapabilities(
            supports_export=True,
            supports_target_soc_hardware=True,
            absorbs_pv_in_hold=(modbus_cfg.neutral_strategy == NeutralStrategy.MAX_DISCHARGE_ZERO),
            min_power_step_w=battery_cfg.power_step_w,
        )
        # Lazily created inside `_ensure_connected()` because pymodbus >=3.10 requires
        # a running asyncio event loop when instantiating `AsyncModbusTcpClient`.
        self._client: Any | None = client
        self._lock = asyncio.Lock()
        self._apply_lock = asyncio.Lock()  # Serializes full apply_mode() incl. readback_delay_s & retries (MOD-01)
        self.soc_filter = SocGlitchFilter(
            max_jump_pct=modbus_cfg.soc_glitch_max_jump_pct,
            confirm_reads=modbus_cfg.soc_glitch_confirm_reads,
            confirm_band_pct=max(2.0, min(5.0, 2.0 * float(modbus_cfg.poll_interval_s) / 30.0)),
        )
        self.balance_monitor = BalanceMonitor(modbus_cfg, max_soc_pct=battery_cfg.max_soc_pct)
        self._max_plausible_power_w: int = max(
            _MAX_PLAUSIBLE_AC_POWER_W,
            2 * max(int(battery_cfg.max_charge_w), int(battery_cfg.max_discharge_w)),
        )
        self._last_applied: ModeCommand | None = None
        self._last_attempted: ModeCommand | None = None
        self._last_verified_registers: dict[int, int] = {}
        self._hardware_eeprom_cache: dict[int, int] = {}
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
        self._stats: dict[str, int] = empty_modbus_stats()
        self._sign_mismatch_warned: bool = False
        self._last_inverter_state: int | None = None
        self._max_seen_charge_kwh: float = 0.0
        self._max_seen_discharge_kwh: float = 0.0

    def consume_write_register_calls(self) -> int:
        """Return and reset count of real Modbus `write_register` calls since last consume."""
        count = self._write_register_calls
        self._write_register_calls = 0
        return count

    def consume_modbus_stats(self) -> dict[str, int]:
        """Return and reset granular Modbus write (EEPROM vs. RAM vs. shadow) & error counters."""
        snap = dict(self._stats)
        self._stats = empty_modbus_stats()
        return snap

    @property
    def is_configured(self) -> bool:
        """True if a Modbus host is configured (or an injected client is provided for tests)."""
        return bool(self.cfg.host.strip()) or self._client is not None

    @property
    def last_verified_registers(self) -> dict[int, int]:
        return dict(self._last_verified_registers)

    @property
    def drift_circuit_open(self) -> bool:
        return self._drift_circuit_open

    @property
    def sign_mismatch_detected(self) -> bool:
        """True if AC power register (30006) sign contradicted inverter_state (35100) on last poll."""
        return self._sign_mismatch_warned

    @property
    def ota_active(self) -> bool:
        """True if inverter register 35100 reported OTA firmware update (5) on the last poll."""
        return self._last_inverter_state == INVERTER_STATE_OTA

    @property
    def _op_timeout_s(self) -> float:
        """Hard asyncio timeout upper bound so `_lock` can never hang on a wedged TCP stream (DRV-04)."""
        return max(0.5, float(self.cfg.timeout_s) + 0.5)

    def invalidate_verified_registers(self) -> None:
        self._last_verified_registers.clear()
        self._hardware_eeprom_cache.clear()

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
        self._last_verified_registers.clear()
        self._hardware_eeprom_cache.clear()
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
            self._hardware_eeprom_cache.clear()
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
            self._hardware_eeprom_cache.clear()
            ok = await asyncio.wait_for(self._client.connect(), timeout=self._op_timeout_s)
            if not ok:
                self._safe_close_client()
                raise ConnectionError(
                    f"Failed to connect Modbus TCP to {self.cfg.host}:{self.cfg.port}"
                )
            self._configure_tcp_keepalive()

    async def _read_regs(self, address: int, count: int) -> list[int]:
        resp = await asyncio.wait_for(
            self._client.read_holding_registers(
                address=address,
                count=count,
                device_id=self.cfg.unit_id,
            ),
            timeout=self._op_timeout_s,
        )
        if resp is None or resp.isError():
            raise IOError(f"Modbus read error at reg {address} (count={count}): {resp}")
        return list(resp.registers)

    async def _write_reg(self, address: int, value: int) -> None:
        ival = int(value)
        if not (0 <= ival <= 0xFFFF):
            raise ValueError(f"Modbus register {address} value out of uint16 range [0, 65535]: {value}")
        self._write_register_calls += 1
        self._stats["writes"] += 1
        if address in EEPROM_REGISTERS:
            self._stats["eeprom_writes"] += 1
        else:
            self._stats["ram_writes"] += 1
        resp = await asyncio.wait_for(
            self._client.write_register(
                address=address,
                value=ival,
                device_id=self.cfg.unit_id,
            ),
            timeout=self._op_timeout_s,
        )
        if resp is None or resp.isError():
            raise IOError(f"Modbus write error at reg {address} value={ival}: {resp}")

    async def _read_soc_raw_pct(self) -> float:
        """Read raw SoC (%) using configured Gen 3 (`34002 * 0.1%`) or legacy (`32104 * 1%`) register."""
        if self.cfg.soc_register_mode == "gen3_34002":
            raw_u16 = (await self._read_regs(REG_BATT_SOC_GEN3, 1))[0]
            return round(raw_u16 * 0.1, 1)
        return float((await self._read_regs(REG_BATT_SOC, 1))[0])

    async def poll(
        self,
        *,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
    ) -> BatteryTelemetry:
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
                # Split strictly into contiguous Gen 3 blocks so no undocumented gap registers are read
                dc_pwr_reg = (await self._read_regs(REG_BATT_POWER_DC, 1))[0]  # 30001 (int16 * 1 W)
                await self._inter_request_pause()
                ac_pwr_reg = (await self._read_regs(REG_AC_POWER, 1))[0]       # 30006 (int16 * 1 W)
                await self._inter_request_pause()
                batt_vi_block = await self._read_regs(REG_BATT_VOLTAGE, 2)     # 30100..30101 (V*0.01, A*0.1)
                await self._inter_request_pause()
                ac_v_reg = (await self._read_regs(REG_AC_VOLTAGE, 1))[0]       # 32200 (uint16 * 0.1 V)
                await self._inter_request_pause()
                energy_block = await self._read_regs(REG_TOTAL_CHARGE_KWH, 4)  # 33000..33003
                await self._inter_request_pause()
                soc_raw = await self._read_soc_raw_pct()                       # 34002 (x0.1%) or 32104 (x1%)
                await self._inter_request_pause()
                inv_state = (await self._read_regs(REG_INVERTER_STATE, 1))[0]  # 35100
                await self._inter_request_pause()
                rs485_ctrl = (await self._read_regs(REG_RS485_CONTROL, 1))[0]
                await self._inter_request_pause()
                force_block = await self._read_regs(REG_FORCE_MODE, 2)         # 42010..42011
                await self._inter_request_pause()
                force_pwr_block = await self._read_regs(REG_FORCE_CHARGE_W, 2)  # 42020..42021
                force_chg_w, force_dis_w = force_pwr_block[0], force_pwr_block[1]
                await self._inter_request_pause()
                work_mode = (await self._read_regs(REG_USER_WORK_MODE, 1))[0]
                await self._inter_request_pause()
                limit_block = await self._read_regs(REG_MAX_CHARGE_W, 2)       # 44002..44003
            except BaseException as exc:
                if isinstance(exc, Exception):
                    self._stats["poll_errors"] += 1
                    if self._first_failure_mono is None:
                        self._first_failure_mono = ts_mono
                # Force reconnect & clear caches on next attempt (incl. CancelledError)
                self._safe_close_client()
                raise

        batt_v = round(batt_vi_block[0] * 0.01, 2)
        batt_a = round(_to_int16(batt_vi_block[1]) * 0.1, 1)
        batt_dc_w = _to_int16(dc_pwr_reg)

        ac_v = round(ac_v_reg * 0.1, 1)
        ac_w = _to_int16(ac_pwr_reg)
        if self.cfg.ac_power_invert_sign:
            ac_w = -ac_w

        total_chg = round(_to_uint32(energy_block[0], energy_block[1]) * 0.01, 2)
        total_dis = round(_to_uint32(energy_block[2], energy_block[3]) * 0.01, 2)
        counter_drop_glitch = (
            (self._max_seen_charge_kwh > 1.0 or self._max_seen_discharge_kwh > 1.0)
            and total_chg == 0.0
            and total_dis == 0.0
        )

        # Plausibility sentinel guard (DRV-06: rejects dead BMS 0.0V, >100V, DC/AC int16 sentinels, >350V AC, zeroed counters)
        if (
            abs(ac_w) > self._max_plausible_power_w
            or abs(batt_dc_w) > self._max_plausible_power_w
            or not (_MIN_PLAUSIBLE_BATT_VOLTAGE_V <= batt_v <= _MAX_PLAUSIBLE_BATT_VOLTAGE_V)
            or not (0.0 <= ac_v <= _MAX_PLAUSIBLE_AC_VOLTAGE_V)
            or counter_drop_glitch
        ):
            self._stats["poll_errors"] += 1
            if self._first_failure_mono is None:
                self._first_failure_mono = ts_mono
            logger.warning(
                "Rejecting implausible Modbus sentinel telemetry "
                "(ac_power_w=%d, dc_power_w=%d, batt_v=%.2f V, ac_v=%.1f V, chg=%.2f, dis=%.2f)",
                ac_w,
                batt_dc_w,
                batt_v,
                ac_v,
                total_chg,
                total_dis,
            )
            raise ValueError(
                f"Implausible Modbus telemetry sentinel (ac_power_w={ac_w}, dc_power_w={batt_dc_w}, "
                f"batt_v={batt_v}, ac_v={ac_v}, total_chg={total_chg}, total_dis={total_dis})"
            )

        self.poll_successes += 1
        self._first_failure_mono = None
        self._max_seen_charge_kwh = max(self._max_seen_charge_kwh, total_chg)
        self._max_seen_discharge_kwh = max(self._max_seen_discharge_kwh, total_dis)

        prev_inv_state = self._last_inverter_state
        self._last_inverter_state = inv_state
        if inv_state == INVERTER_STATE_OTA:
            if prev_inv_state != INVERTER_STATE_OTA:
                logger.warning(
                    "Marstek inverter reported OTA firmware update in progress (reg 35100=5); "
                    "pausing Modbus register writes and drift checks until OTA finishes",
                    extra={"event": "inverter_ota_active"},
                )
        elif prev_inv_state == INVERTER_STATE_OTA:
            logger.info(
                "Marstek inverter exited OTA state (reg 35100=%d); clearing verified cache to re-sync",
                inv_state,
                extra={"event": "inverter_ota_complete"},
            )
            self._last_verified_registers.clear()
            self._hardware_eeprom_cache.clear()

        soc_filtered = self.soc_filter.filter(soc_raw)

        # Sign-convention guard: inverter_state 35100 (2=charge, 3=discharge) vs AC power 30006
        # VenusPilot convention requires ac_w > 0 when charging and ac_w < 0 when discharging.
        sign_conflict = (inv_state == 2 and ac_w < -100) or (inv_state == 3 and ac_w > 100)
        if sign_conflict:
            if not self._sign_mismatch_warned:
                self._sign_mismatch_warned = True
                logger.warning(
                    "AC power sign mismatch detected: reg 35100 inverter_state=%d (%s) but "
                    "reg 30006 ac_power_w=%+d W (ac_power_invert_sign=%s). "
                    "Toggle `modbus.ac_power_invert_sign` in config.yaml to prevent inverted "
                    "household load calibration and savings!",
                    inv_state,
                    "charge" if inv_state == 2 else "discharge",
                    ac_w,
                    self.cfg.ac_power_invert_sign,
                    extra={"event": "ac_sign_mismatch"},
                )
        elif (inv_state == 2 and ac_w > 100) or (inv_state == 3 and ac_w < -100):
            self._sign_mismatch_warned = False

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
        self._hardware_eeprom_cache = {
            addr: val for addr, val in polled_ctrl.items() if addr in EEPROM_REGISTERS
        }
        self._reconcile_polled_registers(polled_ctrl, soc_filtered=soc_filtered, now_mono=ts_mono)

        charge_stopped_by_bms = (
            not self.cfg.dry_run
            and self._last_applied is not None
            and self._last_applied.mode == BatteryMode.CHARGE
            and force_block[0] == FORCE_MODE_STOP
            and soc_filtered
            >= (min(float(self._last_applied.target_soc_pct), self.battery_cfg.max_soc_pct) - 2.0)
        )

        return BatteryTelemetry(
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
            charge_stopped_by_bms=charge_stopped_by_bms,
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
        # Do NOT flag our own in-progress mode transition during the 3s read-back delay or during OTA (DRV-05)!
        if self._applying_mode or self._last_inverter_state == INVERTER_STATE_OTA:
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
            exp_floor = int(
                max(
                    self.battery_cfg.min_soc_pct,
                    min(self.battery_cfg.max_soc_pct, cmd.target_soc_pct),
                )
            )
            if (
                polled_ctrl.get(REG_FORCE_MODE) == FORCE_MODE_STOP
                and soc_filtered <= (exp_floor + 1.0)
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
        self._stats["drift_events"] += 1
        self._last_verified_registers.clear()
        if self._drift_circuit_open:
            opened = self._drift_circuit_opened_mono or 0.0
            cooldown_s = float(self.cfg.drift_circuit_cooldown_s)
            if (ts_mono - opened) >= cooldown_s:
                # Auto-probe after cooldown for ONE fresh attempt (e.g. BMS fault recovered)
                self._drift_circuit_opened_mono = ts_mono
                self._drift_circuit_probe_allowed = True
                self._drift_detected = True
                logger.warning(
                    "Modbus drift circuit breaker cooldown elapsed (mode=%s: %s); allowing 1 recovery probe",
                    cmd.mode.value,
                    ", ".join(mismatches),
                )
            else:
                logger.debug(
                    "Suppressing Modbus drift recovery while circuit breaker OPEN (mode=%s, %.0fs left)",
                    cmd.mode.value,
                    cooldown_s - (ts_mono - opened),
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
            # Pure RAM Force Standby (42000=0x55AA, 42010=0) when neutral_strategy is FORCE_STANDBY
            # OR when HOLD explicitly requests PV passthrough (`block_pv_charge=True`, zero EEPROM writes!).
            if self.cfg.neutral_strategy == NeutralStrategy.FORCE_STANDBY or (
                cmd.mode == BatteryMode.HOLD and cmd.block_pv_charge
            ):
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
            # MOD-05: Ensure global cap 44002 >= chg_w, enable RS485 (42000=0x55AA) FIRST before
            # writing 42020/42011, and ALWAYS write 42010 (FORCE_MODE) last!
            if self.cfg.enable_rs485_before_force_mode:
                return [
                    (REG_MAX_CHARGE_W, max_chg),
                    (REG_RS485_CONTROL, RS485_ENABLE),
                    (REG_FORCE_CHARGE_W, chg_w),
                    (REG_TARGET_SOC, target_soc),
                    (REG_FORCE_MODE, FORCE_MODE_CHARGE),
                ]
            return [
                (REG_MAX_CHARGE_W, max_chg),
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
            target_soc = int(
                max(
                    self.battery_cfg.min_soc_pct,
                    min(self.battery_cfg.max_soc_pct, cmd.target_soc_pct),
                )
            )
            # MOD-05 & MOD-06: Restore 44003 (clears any previous HOLD=0), enable 42000=0x55AA first,
            # write 42021 (power) + 42011 (target floor SoC), and activate 42010=2 LAST!
            if self.cfg.enable_rs485_before_force_mode:
                return [
                    (REG_MAX_DISCHARGE_W, max_dis),
                    (REG_RS485_CONTROL, RS485_ENABLE),
                    (REG_FORCE_DISCHARGE_W, dis_w),
                    (REG_TARGET_SOC, target_soc),
                    (REG_FORCE_MODE, FORCE_MODE_DISCHARGE),
                ]
            return [
                (REG_MAX_DISCHARGE_W, max_dis),
                (REG_FORCE_DISCHARGE_W, dis_w),
                (REG_TARGET_SOC, target_soc),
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
            if self.cfg.neutral_strategy == NeutralStrategy.FORCE_STANDBY or (
                cmd.mode == BatteryMode.HOLD and cmd.block_pv_charge
            ):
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
                max_chg_w == expected_max_chg
                and rs485_ctrl == RS485_ENABLE
                and force_mode == FORCE_MODE_CHARGE
                and target_soc == exp_soc
                and force_chg_w == exp_chg_w
            )
            return ok, (
                f"max_chg={max_chg_w} rs485={rs485_ctrl:#x} force_mode={force_mode} "
                f"target_soc={target_soc} chg_w={force_chg_w} soc={current_soc:.1f}%"
            )

        if cmd.mode == BatteryMode.EXPORT:
            desired_dis_w = expected_max_dis if cmd.discharge_power_w is None else cmd.discharge_power_w
            exp_dis_w = self.battery_cfg.round_power_w(
                desired_dis_w,
                self.battery_cfg.max_discharge_w,
            )
            exp_soc = int(
                max(
                    self.battery_cfg.min_soc_pct,
                    min(self.battery_cfg.max_soc_pct, cmd.target_soc_pct),
                )
            )
            if force_mode == FORCE_MODE_STOP and current_soc <= (exp_soc + 1.0):
                logger.info(
                    "EXPORT read-back: 42010=0 accepted as target/min SoC cutoff reached (SoC=%.1f%% <= %d%%)",
                    current_soc,
                    exp_soc,
                )
                return True, f"min_soc_reached (soc={current_soc:.1f}% <= {exp_soc}%)"
            ok = (
                max_dis_w == expected_max_dis
                and rs485_ctrl == RS485_ENABLE
                and force_mode == FORCE_MODE_DISCHARGE
                and target_soc == exp_soc
                and force_dis_w == exp_dis_w
            )
            return ok, (
                f"max_dis={max_dis_w} rs485={rs485_ctrl:#x} force_mode={force_mode} "
                f"target_soc={target_soc} dis_w={force_dis_w} soc={current_soc:.1f}%"
            )

        return False, "unknown mode"

    def _is_target_cutoff_satisfied(self, cmd: ModeCommand, full_writes: list[tuple[int, int]]) -> bool:
        """MOD-02 & DRV-07: Avoid re-writing 42010=1/2 every 15m after firmware auto-stopped at target/min SoC,
        even when 2-tier power (`42020`/`42021`) shifts slightly on the next quarter while target_soc is unchanged.
        """
        if not self._last_verified_registers:
            return False
        if self._last_verified_registers.get(REG_FORCE_MODE) != FORCE_MODE_STOP:
            return False
        soc = self.soc_filter.last_valid_soc
        if soc is None:
            return False
        ignored_addrs = {REG_FORCE_MODE, REG_FORCE_CHARGE_W, REG_FORCE_DISCHARGE_W}
        non_force_match = all(
            self._last_verified_registers.get(addr) == val
            for addr, val in full_writes
            if addr not in ignored_addrs
        )
        if not non_force_match:
            return False
        exp_soc = int(
            max(
                self.battery_cfg.min_soc_pct,
                min(self.battery_cfg.max_soc_pct, cmd.target_soc_pct),
            )
        )
        if cmd.mode == BatteryMode.CHARGE:
            return soc >= (exp_soc - 1.0) or (exp_soc >= 100 and soc >= 98.0) or soc >= 99.0
        if cmd.mode == BatteryMode.EXPORT:
            return soc <= (exp_soc + 1.0)
        return False

    def _compute_pending_writes(
        self,
        cmd: ModeCommand,
        full_writes: list[tuple[int, int]],
        *,
        force: bool,
        is_retry: bool = False,
    ) -> list[tuple[int, int]]:
        """Compute minimal ordered register writes preserving EEPROM and re-asserting 42010 last (DRV-01 & DRV-02)."""
        if force:
            return list(full_writes)

        # Normal incremental write-on-change when verified cache is populated
        if not is_retry and self._last_verified_registers:
            diff_addrs = {
                addr for addr, val in full_writes if self._last_verified_registers.get(addr) != val
            }
            if not diff_addrs:
                return []
            # DRV-01: Writing 42011 (target SoC) on Gen 3 resets 42010 -> 0 in firmware.
            # Whenever 42000/42011/42020/42021 changes in CHARGE or EXPORT, re-assert 42010 last!
            if cmd.mode in {BatteryMode.CHARGE, BatteryMode.EXPORT} and (
                diff_addrs
                & {REG_RS485_CONTROL, REG_TARGET_SOC, REG_FORCE_CHARGE_W, REG_FORCE_DISCHARGE_W}
            ):
                diff_addrs.add(REG_FORCE_MODE)
            return [(addr, val) for addr, val in full_writes if addr in diff_addrs]

        # Drift recovery (`_last_verified_registers` cleared after poll) or read-back retry (`is_retry=True`):
        # DRV-02: Rewrite all RAM registers in sequence, but skip EEPROM registers already confirmed equal on hardware!
        if self._hardware_eeprom_cache:
            return [
                (addr, val)
                for addr, val in full_writes
                if not (addr in EEPROM_REGISTERS and self._hardware_eeprom_cache.get(addr) == val)
            ]

        return list(full_writes)

    def _record_apply_failure(self, cmd: ModeCommand, *, ts_mono: float, detail: str) -> None:
        """Advance backoff & trip 60m circuit breaker at 3 consecutive failures (read-back OR IO/timeout; DRV-03)."""
        self._drift_consecutive_failures += 1
        backoff_idx = min(self._drift_consecutive_failures - 1, len(_DRIFT_BACKOFF_STEPS_S) - 1)
        self._drift_next_retry_mono = ts_mono + _DRIFT_BACKOFF_STEPS_S[backoff_idx]
        if self._drift_consecutive_failures >= self.cfg.drift_circuit_breaker_failures:
            if not self._drift_circuit_open:
                self._drift_circuit_alert_pending = True
                logger.critical(
                    "Modbus drift circuit breaker OPEN after %d consecutive apply failures for %s "
                    "(%s); halting recovery writes for %.0fs to protect flash/EEPROM",
                    self._drift_consecutive_failures,
                    cmd.mode.value,
                    detail,
                    float(self.cfg.drift_circuit_cooldown_s),
                )
            self._drift_circuit_open = True
            self._drift_circuit_opened_mono = ts_mono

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
        Serialized across concurrent callers via `self._apply_lock` (MOD-01).
        """
        async with self._apply_lock:
            return await self._apply_mode_serialized(cmd, force=force, now_mono=now_mono)

    async def _apply_mode_serialized(
        self,
        cmd: ModeCommand,
        *,
        force: bool = False,
        now_mono: float | None = None,
    ) -> tuple[bool, bool]:
        # DRV-05: Never write holding/EEPROM registers while inverter reports OTA firmware update (35100 == 5)
        if not self.cfg.dry_run and self._last_inverter_state == INVERTER_STATE_OTA:
            logger.warning(
                "Deferring Modbus apply_mode(%s) while inverter OTA firmware update is active (reg 35100=5)",
                cmd.mode.value,
            )
            return False, False

        # MOD-03 & M3: Reset drift circuit breaker ONLY when forced OR on a genuine mode change
        # (NOT on a 1% target_soc_pct shift for the same failing mode!).
        if force or (self._last_attempted is not None and cmd.mode != self._last_attempted.mode):
            self.reset_drift_circuit_breaker()

        full_writes = self.build_register_writes(cmd)
        cache_matches_all = bool(self._last_verified_registers) and all(
            self._last_verified_registers.get(addr) == val for addr, val in full_writes
        )
        same_active_mode = self._last_applied is not None and self._last_applied.mode == cmd.mode
        if not force and (
            cache_matches_all or (same_active_mode and self._is_target_cutoff_satisfied(cmd, full_writes))
        ):
            self._last_attempted = cmd
            self._last_applied = cmd
            return True, False

        ts_mono = now_mono if now_mono is not None else time.monotonic()
        if not force and self._drift_circuit_open:
            opened = self._drift_circuit_opened_mono or 0.0
            cooldown_s = float(self.cfg.drift_circuit_cooldown_s)
            cooldown_elapsed = (ts_mono - opened) >= cooldown_s
            if self._drift_circuit_probe_allowed or cooldown_elapsed:
                self._drift_circuit_probe_allowed = False
                self._drift_circuit_opened_mono = ts_mono
            else:
                logger.warning(
                    "Suppressing Modbus apply_mode(%s) while drift circuit breaker OPEN (%.0fs left)",
                    cmd.mode.value,
                    max(0.0, cooldown_s - (ts_mono - opened)),
                )
                return False, False

        self._last_attempted = cmd

        if self.cfg.dry_run:
            pending = self._compute_pending_writes(cmd, full_writes, force=force, is_retry=False)
            if not pending:
                self._last_applied = cmd
                return True, False
            self._stats["shadow_writes"] += len(pending)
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
                        # Re-evaluate pending registers AFTER `_ensure_connected()` (which clears caches on reconnect!)
                        pending = self._compute_pending_writes(
                            cmd,
                            full_writes,
                            force=force,
                            is_retry=(attempt > 1),
                        )
                        if not pending:
                            self._last_applied = cmd
                            return True, False
                        for idx_w, (addr, val) in enumerate(pending):
                            if idx_w > 0:
                                await self._inter_request_pause()
                            await self._write_reg(addr, val)
                        did_write_any = True
                    except BaseException as exc:
                        self._safe_close_client()
                        if isinstance(exc, Exception):
                            self._stats["write_errors"] += 1
                            if self._first_failure_mono is None:
                                self._first_failure_mono = ts_mono
                            self._record_apply_failure(cmd, ts_mono=ts_mono, detail=str(exc))
                        raise

                if self.cfg.readback_delay_s > 0:
                    await asyncio.sleep(self.cfg.readback_delay_s)

                async with self._lock:
                    try:
                        await self._ensure_connected()
                        soc_raw = await self._read_soc_raw_pct()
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
                    except BaseException as exc:
                        self._safe_close_client()
                        if isinstance(exc, Exception):
                            self._stats["readback_errors"] += 1
                            if self._first_failure_mono is None:
                                self._first_failure_mono = ts_mono
                            self._record_apply_failure(cmd, ts_mono=ts_mono, detail=str(exc))
                        raise

                # Update hardware EEPROM truth from actual read-back so retries spare matching EEPROM registers (DRV-02)
                self._hardware_eeprom_cache = {
                    REG_USER_WORK_MODE: work_mode,
                    REG_MAX_CHARGE_W: limit_block[0],
                    REG_MAX_DISCHARGE_W: limit_block[1],
                }

                if 0.0 <= soc_raw <= 100.0:
                    verify_soc: float | None = self.soc_filter.filter(soc_raw)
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

                # Clear verified cache on read-back mismatch (preserving _hardware_eeprom_cache for matching EEPROM regs)
                self._stats["readback_errors"] += 1
                self._last_verified_registers.clear()
                logger.warning(
                    "Modbus read-back mismatch for %s (attempt %d/%d): %s",
                    cmd.mode.value,
                    attempt,
                    self.cfg.readback_retries,
                    detail,
                )

            # All read-back retries failed: advance exponential backoff & trip circuit breaker at 3 failures
            self._record_apply_failure(cmd, ts_mono=ts_mono, detail=last_detail)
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


@register_battery(
    "marstek_venus_e3",
    description="Marstek Venus E 3.0 over local wired Modbus TCP (:502, firmware V144+)",
    tier="core",
)
def _build_marstek_venus_e3(settings: Settings) -> MarstekModbusDriver:
    return MarstekModbusDriver(settings.modbus, settings.battery)
