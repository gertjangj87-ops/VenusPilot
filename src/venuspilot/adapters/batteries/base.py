"""Base Protocol and capability descriptors for battery adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from venuspilot.core.models import BatteryTelemetry
from venuspilot.core.safety import BalanceMonitor, ModeCommand, SocGlitchFilter


def empty_modbus_stats() -> dict[str, int]:
    """Return a zeroed Modbus/comm statistics bucket for `consume_modbus_stats()`."""
    return {
        "writes": 0,
        "eeprom_writes": 0,
        "ram_writes": 0,
        "shadow_writes": 0,
        "poll_errors": 0,
        "write_errors": 0,
        "readback_errors": 0,
        "drift_events": 0,
    }


@dataclass(frozen=True)
class BatteryCapabilities:
    """Declares what hardware features a `BatteryDriver` supports.

    Core planning & safety adapt automatically to these capabilities without
    vendor-specific conditionals in `core/planner.py` or `core/scheduler.py`.
    """

    supports_export: bool = True
    supports_target_soc_hardware: bool = True
    absorbs_pv_in_hold: bool = True
    supports_pv_block_in_hold: bool = True
    min_power_step_w: int = 50
    is_simulated: bool = False


@runtime_checkable
class BatteryDriver(Protocol):
    """Protocol implemented by every home-battery adapter.

    Required sign convention:
      - `ac_power_w > 0`: charging from AC
      - `ac_power_w < 0`: discharging to AC
    """

    capabilities: BatteryCapabilities
    soc_filter: SocGlitchFilter
    balance_monitor: BalanceMonitor
    poll_attempts: int
    poll_successes: int

    @property
    def is_configured(self) -> bool: ...

    @property
    def drift_circuit_open(self) -> bool: ...

    @property
    def uptime_pct(self) -> float: ...

    async def poll(
        self,
        *,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
    ) -> BatteryTelemetry: ...

    async def apply_mode(
        self,
        cmd: ModeCommand,
        *,
        force: bool = False,
        now_mono: float | None = None,
    ) -> tuple[bool, bool]: ...

    def check_outage(self, *, now_mono: float | None = None) -> tuple[bool, bool]: ...

    def reset_daily_uptime(self) -> None: ...

    def consume_drift(self) -> bool: ...

    def consume_drift_circuit_alert(self) -> bool: ...

    def consume_write_register_calls(self) -> int: ...

    def consume_modbus_stats(self) -> dict[str, int]: ...

    def reset_drift_circuit_breaker(self) -> None: ...

    async def close(self) -> None: ...
