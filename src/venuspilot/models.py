"""Core domain data models for VenusPilot."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class BatteryMode(str, Enum):
    """Strategic operating modes executed by VenusPilot on the Marstek Venus E 3.0."""

    CHARGE = "CHARGE"
    HOLD = "HOLD"
    DISCHARGE = "DISCHARGE"
    EXPORT = "EXPORT"
    EV_PAUSE = "EV_PAUSE"


class NeutralStrategy(str, Enum):
    """How HOLD / EV_PAUSE blocks discharging on the Marstek firmware."""

    MAX_DISCHARGE_ZERO = "max_discharge_zero"
    FORCE_STANDBY = "force_standby"


@dataclass(frozen=True)
class PriceSlot:
    """Single 15-minute EPEX price slot (UTC timestamps, EUR/kWh)."""

    start_utc: datetime
    end_utc: datetime
    spot_eur_kwh: float
    buy_eur_kwh: float
    sell_eur_kwh: float


@dataclass(frozen=True)
class PvForecastSlot:
    """Single 15-minute raw PV power forecast from Open-Meteo (before pv_factor)."""

    start_utc: datetime
    raw_w: float


@dataclass(frozen=True)
class PlannedSlot:
    """Single 15-minute block in the 36-hour strategic schedule."""

    start_utc: datetime
    end_utc: datetime
    mode: BatteryMode
    target_charge_w: int
    target_soc_pct: float
    expected_soc_pct: float
    price_spot_eur: float
    price_buy_eur: float
    price_sell_eur: float
    pv_pred_w: float
    base_load_w: float
    charge_grid_kwh: float
    charge_pv_kwh: float
    discharge_kwh: float
    reason: str
    export_kwh: float = 0.0
    target_discharge_w: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_utc": self.start_utc.isoformat(),
            "end_utc": self.end_utc.isoformat(),
            "mode": self.mode.value,
            "target_charge_w": self.target_charge_w,
            "target_discharge_w": self.target_discharge_w,
            "target_soc_pct": round(self.target_soc_pct, 1),
            "expected_soc_pct": round(self.expected_soc_pct, 1),
            "price_spot_eur": round(self.price_spot_eur, 5),
            "price_buy_eur": round(self.price_buy_eur, 5),
            "price_sell_eur": round(self.price_sell_eur, 5),
            "pv_pred_w": round(self.pv_pred_w, 1),
            "base_load_w": round(self.base_load_w, 1),
            "charge_grid_kwh": round(self.charge_grid_kwh, 4),
            "charge_pv_kwh": round(self.charge_pv_kwh, 4),
            "discharge_kwh": round(self.discharge_kwh, 4),
            "export_kwh": round(self.export_kwh, 4),
            "reason": self.reason,
        }


@dataclass
class PlanResult:
    """Output of a single LP planning run."""

    generated_at: datetime
    current_soc_pct: float
    horizon_quarters: int
    tomorrow_available: bool
    terminal_value_eur_kwh: float
    balancing_active: bool
    ev_charging: bool
    slots: list[PlannedSlot] = field(default_factory=list)

    @property
    def current_slot(self) -> PlannedSlot | None:
        return self.slots[0] if self.slots else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "current_soc_pct": round(self.current_soc_pct, 1),
            "horizon_quarters": self.horizon_quarters,
            "tomorrow_available": self.tomorrow_available,
            "terminal_value_eur_kwh": round(self.terminal_value_eur_kwh, 5),
            "balancing_active": self.balancing_active,
            "ev_charging": self.ev_charging,
            "slots": [slot.to_dict() for slot in self.slots],
        }


@dataclass(frozen=True)
class ModbusTelemetry:
    """Snapshot polled from the Marstek Venus E 3.0 over Modbus TCP."""

    timestamp: datetime
    battery_voltage_v: float
    battery_current_a: float
    battery_power_dc_w: int
    soc_raw_pct: float
    soc_filtered_pct: float
    ac_voltage_v: float
    ac_power_w: int  # Positive = charging from AC, negative = discharging to AC
    total_charge_kwh: float
    total_discharge_kwh: float
    inverter_state: int
    rs485_control_reg: int
    force_mode_reg: int
    target_soc_reg: int
    force_charge_power_reg: int
    user_work_mode_reg: int
    max_charge_reg: int
    max_discharge_reg: int
    force_discharge_power_reg: int = 0


@dataclass(frozen=True)
class P1Reading:
    """Latest smart-meter reading parsed from DSMR telegrams."""

    power_w: float  # Net total power across all phases: (1-0:1.7.0 - 1-0:2.7.0) * 1000
    import_w: float
    export_w: float
    import_t1_kwh: float | None = None
    import_t2_kwh: float | None = None
    export_t1_kwh: float | None = None
    export_t2_kwh: float | None = None
    updated_at: datetime | None = None
    received_monotonic: float | None = None
    stale: bool = True
    age_s: float | None = None


@dataclass
class CalibrationSnapshot:
    """Current self-calibrating model parameters stored in SQLite."""

    base_load_w: float
    pv_factor: float
    measured_rte: float
    load_profile_w: dict[str, float] = field(default_factory=dict)
    load_profile_quantiles: dict[str, dict[str, float]] = field(default_factory=dict)
    last_full_balance_at: datetime | None = None
    rte_anchor_ts: datetime | None = None
    rte_anchor_soc: float | None = None
    rte_anchor_chg_kwh: float | None = None
    rte_anchor_dis_kwh: float | None = None


@dataclass(frozen=True)
class DailySummary:
    """One mirror row per local calendar day in SQLite `daily_summary`."""

    day: str  # YYYY-MM-DD (Europe/Amsterdam)
    base_load_w: float
    pv_factor: float
    measured_rte: float
    charged_kwh: float
    discharged_kwh: float
    savings_eur: float
    pv_pred_kwh: float
    pv_actual_kwh: float
    pv_error_kwh: float
    mode_switches: int
    modbus_uptime_pct: float
    balanced_full: bool
    modbus_writes: int = 0
    bms_glitches: int = 0
    p1_stale_seconds: int = 0
