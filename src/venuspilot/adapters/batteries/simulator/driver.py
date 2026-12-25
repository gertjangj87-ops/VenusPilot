"""In-memory simulated battery adapter for local development & testing without hardware."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import time

from venuspilot.adapters.batteries.base import BatteryCapabilities
from venuspilot.adapters.registry import register_battery
from venuspilot.core.config import BatteryConfig, ModbusConfig, Settings
from venuspilot.core.models import BatteryMode, BatteryTelemetry
from venuspilot.core.safety import BalanceMonitor, ModeCommand, SocGlitchFilter

logger = logging.getLogger("venuspilot.adapters.batteries.simulator")


class SimulatedBatteryDriver:
    """In-memory virtual home battery obeying the full `BatteryDriver` contract.

    Useful for running VenusPilot locally (`BATTERY_TYPE=simulator`) or running
    the automated contract test suite without physical hardware.
    """

    def __init__(
        self,
        battery_cfg: BatteryConfig,
        *,
        initial_soc_pct: float = 50.0,
        dry_run: bool = False,
        balance_cfg: ModbusConfig | None = None,
    ) -> None:
        self.battery_cfg = battery_cfg
        self.cfg = (
            balance_cfg.model_copy(update={"dry_run": dry_run})
            if balance_cfg is not None
            else ModbusConfig(dry_run=dry_run)
        )
        self.capabilities = BatteryCapabilities(
            supports_export=True,
            supports_target_soc_hardware=True,
            absorbs_pv_in_hold=True,
            min_power_step_w=battery_cfg.power_step_w,
        )
        self.soc_filter = SocGlitchFilter(
            max_jump_pct=self.cfg.soc_glitch_max_jump_pct,
            confirm_reads=self.cfg.soc_glitch_confirm_reads,
        )
        self.balance_monitor = BalanceMonitor(self.cfg)
        self._soc_pct = max(battery_cfg.min_soc_pct, min(battery_cfg.max_soc_pct, float(initial_soc_pct)))
        self._ac_power_w = 0
        self._total_charge_kwh = 0.0
        self._total_discharge_kwh = 0.0
        self._last_applied: ModeCommand | None = None
        self._writes_count = 0
        self._last_poll_mono: float | None = None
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
        count = self._writes_count
        self._writes_count = 0
        return count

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
        now_mono: float | None = None,
    ) -> BatteryTelemetry:
        self.poll_attempts += 1
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts_mono = now_mono if now_mono is not None else time.monotonic()
        if self._last_poll_mono is not None and ts_mono > self._last_poll_mono:
            dt_h = min(0.25, (ts_mono - self._last_poll_mono) / 3600.0)
            if self._ac_power_w > 0:
                in_kwh = (self._ac_power_w / 1000.0) * dt_h
                self._total_charge_kwh += in_kwh
                e_cur = self.battery_cfg.soc_to_usable_kwh(self._soc_pct)
                self._soc_pct = self.battery_cfg.usable_kwh_to_soc(e_cur + in_kwh * 0.80)
            elif self._ac_power_w < 0:
                out_kwh = (-self._ac_power_w / 1000.0) * dt_h
                self._total_discharge_kwh += out_kwh
                e_cur = self.battery_cfg.soc_to_usable_kwh(self._soc_pct)
                self._soc_pct = self.battery_cfg.usable_kwh_to_soc(max(0.0, e_cur - out_kwh))
        self._last_poll_mono = ts_mono

        raw_soc = round(self._soc_pct, 1)
        filtered_soc = self.soc_filter.filter(raw_soc)
        self.poll_successes += 1
        return BatteryTelemetry(
            timestamp=ts_now,
            battery_voltage_v=52.8,
            battery_current_a=round(self._ac_power_w / 52.8, 2),
            battery_power_dc_w=self._ac_power_w,
            soc_raw_pct=raw_soc,
            soc_filtered_pct=filtered_soc,
            ac_voltage_v=230.0,
            ac_power_w=self._ac_power_w,
            total_charge_kwh=round(self._total_charge_kwh, 3),
            total_discharge_kwh=round(self._total_discharge_kwh, 3),
            inverter_state=1,
            target_soc_reg=self._last_applied.target_soc_pct if self._last_applied else 100,
            max_charge_reg=self.battery_cfg.max_charge_w,
            max_discharge_reg=0 if (self._last_applied and self._last_applied.mode in {BatteryMode.HOLD, BatteryMode.EV_PAUSE}) else self.battery_cfg.max_discharge_w,
        )

    async def apply_mode(
        self,
        cmd: ModeCommand,
        *,
        force: bool = False,
        now_mono: float | None = None,  # noqa: ARG002
    ) -> tuple[bool, bool]:
        if not force and self._last_applied == cmd:
            return True, False
        if self.cfg.dry_run:
            logger.info("[SHADOW MODE] SimulatedBattery would switch to %s (%s)", cmd.mode.value, cmd.reason)
            self._last_applied = cmd
            return True, False

        if cmd.mode == BatteryMode.CHARGE:
            raw_w = self.battery_cfg.max_charge_w if cmd.charge_power_w is None else cmd.charge_power_w
            self._ac_power_w = self.battery_cfg.round_power_w(raw_w, self.battery_cfg.max_charge_w)
        elif cmd.mode == BatteryMode.EXPORT:
            raw_w = self.battery_cfg.max_discharge_w if cmd.discharge_power_w is None else cmd.discharge_power_w
            self._ac_power_w = -self.battery_cfg.round_power_w(raw_w, self.battery_cfg.max_discharge_w)
        else:
            self._ac_power_w = 0

        self._last_applied = cmd
        self._writes_count += 1
        return True, True

    async def close(self) -> None:
        return None


@register_battery(
    "simulator",
    description="In-memory virtual battery for local development and testing without hardware",
    tier="core",
)
def _build_simulator_battery(settings: Settings) -> SimulatedBatteryDriver:
    drv = settings.battery.driver
    return SimulatedBatteryDriver(
        settings.battery,
        initial_soc_pct=float(drv.get("initial_soc_pct", 50.0)),
        dry_run=bool(drv.get("dry_run", settings.modbus.dry_run)),
        balance_cfg=settings.modbus,
    )
