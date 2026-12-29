"""Core domain data models for VenusPilot (vendor-neutral)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class BatteryMode(str, Enum):
    """Strategic operating modes executed by VenusPilot on any home battery."""

    CHARGE = "CHARGE"
    HOLD = "HOLD"
    DISCHARGE = "DISCHARGE"
    EXPORT = "EXPORT"
    EV_PAUSE = "EV_PAUSE"


class NeutralStrategy(str, Enum):
    """How HOLD / EV_PAUSE blocks discharging on batteries with native self-consumption."""

    MAX_DISCHARGE_ZERO = "max_discharge_zero"
    FORCE_STANDBY = "force_standby"


@dataclass(frozen=True)
class PriceSlot:
    """Single 15-minute electricity price slot (UTC timestamps, EUR/kWh)."""

    start_utc: datetime
    end_utc: datetime
    spot_eur_kwh: float
    buy_eur_kwh: float
    sell_eur_kwh: float
    is_predicted: bool = False


@dataclass(frozen=True)
class PvForecastSlot:
    """Single 15-minute raw PV power forecast (before `pv_factor` scaling) + optional DNI/DHI (W/m²)."""

    start_utc: datetime
    raw_w: float
    dni_w_m2: float | None = None
    dhi_w_m2: float | None = None


@dataclass(frozen=True)
class PlannedSlot:
    """Single 15-minute block in the strategic schedule."""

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
    block_pv_charge: bool = False
    marginal_energy_value_eur_kwh: float | None = None
    is_predicted: bool = False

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
            "block_pv_charge": bool(self.block_pv_charge),
            "marginal_energy_value_eur_kwh": (
                round(self.marginal_energy_value_eur_kwh, 4)
                if self.marginal_energy_value_eur_kwh is not None
                else None
            ),
            "is_predicted": bool(self.is_predicted),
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
    marginal_energy_value_eur_kwh: float | None = None
    expected_solar_spill_today_kwh: float = 0.0
    predicted_quarters: int = 0

    @property
    def current_slot(self) -> PlannedSlot | None:
        return self.slots[0] if self.slots else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "current_soc_pct": round(self.current_soc_pct, 1),
            "horizon_quarters": self.horizon_quarters,
            "predicted_quarters": self.predicted_quarters,
            "tomorrow_available": self.tomorrow_available,
            "terminal_value_eur_kwh": round(self.terminal_value_eur_kwh, 5),
            "marginal_energy_value_eur_kwh": (
                round(self.marginal_energy_value_eur_kwh, 4)
                if self.marginal_energy_value_eur_kwh is not None
                else None
            ),
            "expected_solar_spill_today_kwh": round(self.expected_solar_spill_today_kwh, 2),
            "balancing_active": self.balancing_active,
            "ev_charging": self.ev_charging,
            "slots": [slot.to_dict() for slot in self.slots],
        }


@dataclass(frozen=True)
class BatteryTelemetry:
    """Standardized battery telemetry snapshot returned by any `BatteryDriver`.

    Sign convention:
      - `ac_power_w > 0`: charging from AC
      - `ac_power_w < 0`: discharging to AC
    """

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
    inverter_state: int = 0
    charge_stopped_by_bms: bool = False
    # Optional vendor-specific control register read-backs (populated by Modbus drivers)
    rs485_control_reg: int = 0
    force_mode_reg: int = 0
    target_soc_reg: int = 100
    force_charge_power_reg: int = 0
    user_work_mode_reg: int = 0
    max_charge_reg: int = 0
    max_discharge_reg: int = 0
    force_discharge_power_reg: int = 0


@dataclass(frozen=True)
class MeterReading:
    """Standardized smart-meter snapshot returned by any `MeterProvider`.

    Sign convention:
      - `power_w > 0`: net import from grid
      - `power_w < 0`: net export to grid
    """

    power_w: float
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
    load_profile_coverable_w: dict[str, float] | None = None
    load_profile_hourly_w: dict[str, list[float]] | None = None
    load_profile_hourly_coverable_w: dict[str, list[float]] | None = None
    away_base_load_w: float | None = None
    pv_multiplane: dict[str, Any] | None = None
    measured_usable_kwh: float | None = None
    measured_standby_loss_w: float | None = None
    last_bms_drift_pct: float | None = None
    last_bms_drift_at: datetime | None = None
    last_full_balance_at: datetime | None = None
    rte_anchor_ts: datetime | None = None
    rte_anchor_soc: float | None = None
    rte_anchor_chg_kwh: float | None = None
    rte_anchor_dis_kwh: float | None = None


@dataclass(frozen=True)
class DailySummary:
    """One mirror row per local calendar day in SQLite `daily_summary`."""

    day: str  # YYYY-MM-DD (local timezone)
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
    modbus_eeprom_writes: int = 0
    modbus_shadow_writes: int = 0
    modbus_errors: int = 0
    bms_glitches: int = 0
    p1_stale_seconds: int = 0
