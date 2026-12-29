"""Starter template for adding a new home battery adapter to VenusPilot.

Steps:
1. Copy this file to `src/venuspilot/adapters/batteries/<my_battery>/driver.py`.
2. Replace `MyBatteryDriver` and `"my_battery"` with your hardware name.
3. Implement `poll()`, `apply_mode()`, and `close()`.
4. Import your package in `adapters/registry.py` (`_BUILTIN_MODULES`).
5. Add a test inheriting `BatteryDriverContractTests` from `tests/contracts/battery_contract.py`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging

from venuspilot.adapters.batteries.base import BatteryCapabilities, empty_modbus_stats
from venuspilot.core.config import BatteryConfig, ModbusConfig, Settings
from venuspilot.core.models import BatteryMode, BatteryTelemetry
from venuspilot.core.safety import BalanceMonitor, ModeCommand, SocGlitchFilter

logger = logging.getLogger("venuspilot.adapters.batteries.template")


class TemplateBatteryDriver:
    """Minimal skeleton conforming to the `BatteryDriver` protocol."""

    def __init__(self, settings: Settings) -> None:
        self.battery_cfg: BatteryConfig = settings.battery
        self.cfg: ModbusConfig = settings.modbus
        self.dry_run: bool = bool(settings.battery.driver.get("dry_run", settings.modbus.dry_run))
        # Declare accurately what your inverter hardware supports:
        self.capabilities = BatteryCapabilities(
            supports_export=False,
            supports_target_soc_hardware=False,
            absorbs_pv_in_hold=True,
            min_power_step_w=self.battery_cfg.power_step_w,
        )
        self.soc_filter = SocGlitchFilter(
            max_jump_pct=self.cfg.soc_glitch_max_jump_pct,
            confirm_reads=self.cfg.soc_glitch_confirm_reads,
        )
        self.balance_monitor = BalanceMonitor(self.cfg)
        self._last_applied: ModeCommand | None = None
        self.poll_attempts = 0
        self.poll_successes = 0

    @property
    def is_configured(self) -> bool:
        return True

    @property
    def drift_circuit_open(self) -> bool:
        return False

    @property
    def uptime_pct(self) -> float:
        return 100.0 if self.poll_attempts == 0 else round(100.0 * self.poll_successes / self.poll_attempts, 1)

    def consume_drift(self) -> bool:
        return False

    def consume_drift_circuit_alert(self) -> bool:
        return False

    def consume_write_register_calls(self) -> int:
        return 0

    def consume_modbus_stats(self) -> dict[str, int]:
        return empty_modbus_stats()

    def reset_drift_circuit_breaker(self) -> None:
        return None

    def check_outage(self, *, now_mono: float | None = None) -> tuple[bool, bool]:  # noqa: ARG002
        return False, False

    def reset_daily_uptime(self) -> None:
        self.poll_attempts = 0
        self.poll_successes = 0

    async def poll(
        self,
        *,
        now_utc: datetime | None = None,
        now_mono: float | None = None,  # noqa: ARG002
    ) -> BatteryTelemetry:
        """Read live telemetry from your battery. Raise on transport/plausibility error."""
        self.poll_attempts += 1
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        # TODO: Replace with real local API / Modbus / MQTT poll
        raw_soc = 50.0
        filtered_soc = self.soc_filter.filter(raw_soc)
        self.poll_successes += 1
        return BatteryTelemetry(
            timestamp=ts_now,
            battery_voltage_v=52.0,
            battery_current_a=0.0,
            battery_power_dc_w=0,
            soc_raw_pct=raw_soc,
            soc_filtered_pct=filtered_soc,
            ac_voltage_v=230.0,
            ac_power_w=0,  # + charging, - discharging
            total_charge_kwh=0.0,
            total_discharge_kwh=0.0,
        )

    async def apply_mode(
        self,
        cmd: ModeCommand,
        *,
        force: bool = False,
        now_mono: float | None = None,  # noqa: ARG002
    ) -> tuple[bool, bool]:
        """Apply `cmd.mode` (CHARGE / HOLD / DISCHARGE / EXPORT / EV_PAUSE) with write-on-change."""
        if not force and self._last_applied == cmd:
            return True, False
        if self.dry_run:
            logger.info("[SHADOW MODE] Would apply mode=%s (%s)", cmd.mode.value, cmd.reason)
            self._last_applied = cmd
            return True, False

        if cmd.mode == BatteryMode.CHARGE:
            raw_w = self.battery_cfg.max_charge_w if cmd.charge_power_w is None else cmd.charge_power_w
            _charge_w = self.battery_cfg.round_power_w(raw_w, self.battery_cfg.max_charge_w)
            # TODO: Write charge command + cmd.target_soc_pct to hardware
        elif cmd.mode == BatteryMode.EXPORT:
            if not self.capabilities.supports_export:
                raise ValueError("EXPORT mode is not supported by this battery adapter")
            raw_w = self.battery_cfg.max_discharge_w if cmd.discharge_power_w is None else cmd.discharge_power_w
            _discharge_w = self.battery_cfg.round_power_w(raw_w, self.battery_cfg.max_discharge_w)
            # TODO: Write export / force-discharge command to hardware
        elif cmd.mode in {BatteryMode.HOLD, BatteryMode.EV_PAUSE}:
            # TODO: Block discharging (preferably keeping PV absorption enabled)
            pass
        else:
            # TODO: Enable normal self-consumption (DISCHARGE)
            pass

        self._last_applied = cmd
        return True, True

    async def close(self) -> None:
        """Close any open sockets or sessions cleanly."""
        return None


# Uncomment when moving into your own adapter package:
# @register_battery("my_battery", description="My Home Battery over local LAN", tier="community")
# def _build_my_battery(settings: Settings) -> TemplateBatteryDriver:
#     return TemplateBatteryDriver(settings)
