"""Configuration loading & validation (modular adapter schema + legacy v0.1 compatibility)."""

from __future__ import annotations

from datetime import datetime
import logging
import os
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, Field, model_validator

from venuspilot.core.models import NeutralStrategy

logger = logging.getLogger("venuspilot.config")


class LocationConfig(BaseModel):
    latitude: float = Field(default=52.10, ge=-90.0, le=90.0)
    longitude: float = Field(default=5.10, ge=-180.0, le=180.0)
    timezone: str = "Europe/Amsterdam"

    @model_validator(mode="after")
    def _validate_timezone(self) -> LocationConfig:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(f"Invalid IANA timezone {self.timezone!r}") from exc
        return self


class PvPlaneConfig(BaseModel):
    """Single PV roof plane for solar irradiance forecasting.

    Azimuth convention (Open-Meteo): 0 = South, -90 = East, +90 = West, ±180 = North.
    """

    name: str = "main_roof"
    kwp: float = Field(default=4.0, ge=0.0)
    tilt: float = Field(default=35.0, ge=0.0, le=90.0)
    azimuth: float = Field(default=0.0, ge=-180.0, le=180.0)


class BatteryConfig(BaseModel):
    """Home battery capacity, power limits, and adapter selection.

    `usable_capacity_kwh` represents AC-dischargeable energy over the range
    `[min_soc_pct, max_soc_pct]` (default 4.10 kWh AC across 15%..100% on a 5.12 kWh LFP pack).
    DoD is NOT applied twice.
    """

    type: str = "marstek_venus_e3"
    driver: dict[str, Any] = Field(default_factory=dict)
    nominal_capacity_kwh: float = Field(default=5.12, gt=0.0)
    usable_capacity_kwh: float = Field(default=4.10, gt=0.0)
    min_soc_pct: float = Field(default=15.0, ge=0.0, lt=100.0)
    max_soc_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    max_charge_w: int = Field(default=800, ge=0, le=20000)
    max_discharge_w: int = Field(default=800, ge=0, le=20000)
    # Optional 2-tier piecewise-linear efficiency (high tier auto-disables when low_tier_w >= max_*_w)
    charge_low_tier_w: int = Field(default=1500, gt=0, le=20000)
    charge_high_tier_rte_penalty: float = Field(default=0.03, ge=0.0, le=0.30)
    discharge_low_tier_w: int = Field(default=1500, gt=0, le=20000)
    discharge_high_tier_rte_penalty: float = Field(default=0.03, ge=0.0, le=0.30)
    degradation_eur_per_kwh: float = Field(default=0.02, ge=0.0)
    power_step_w: int = Field(default=50, ge=1)

    @model_validator(mode="after")
    def _validate_bounds(self) -> BatteryConfig:
        if self.min_soc_pct >= self.max_soc_pct:
            raise ValueError("min_soc_pct must be strictly less than max_soc_pct")
        if self.usable_capacity_kwh > self.nominal_capacity_kwh:
            raise ValueError("usable_capacity_kwh cannot exceed nominal_capacity_kwh")
        return self

    @property
    def soc_span_pct(self) -> float:
        return self.max_soc_pct - self.min_soc_pct

    def soc_to_usable_kwh(self, soc_pct: float) -> float:
        """Map SoC (%) directly onto [0, usable_capacity_kwh] AC-dischargeable kWh."""
        frac = (soc_pct - self.min_soc_pct) / self.soc_span_pct
        clamped = max(0.0, min(1.0, frac))
        return clamped * self.usable_capacity_kwh

    def usable_kwh_to_soc(self, energy_kwh: float) -> float:
        """Map AC-dischargeable energy (kWh) back to SoC (%)."""
        frac = energy_kwh / self.usable_capacity_kwh
        clamped = max(0.0, min(1.0, frac))
        return self.min_soc_pct + clamped * self.soc_span_pct

    def delta_soc_to_usable_kwh(self, delta_soc_pct: float) -> float:
        """Convert a signed SoC change (%) into AC-dischargeable kWh."""
        return (delta_soc_pct / self.soc_span_pct) * self.usable_capacity_kwh

    def round_power_w(self, watts: float, limit_w: int) -> int:
        """Clamp wattage to [0, limit_w] and round to power step without exceeding `limit_w`."""
        clamped = max(0.0, min(float(limit_w), float(watts)))
        step = self.power_step_w
        rounded = int(round(clamped / step) * step)
        if rounded > limit_w:
            rounded = int((limit_w // step) * step)
        return max(0, rounded)


class TariffConfig(BaseModel):
    """Electricity tariff formula translating wholesale spot to retail buy/export rates.

    Default (`nl_dynamic_2027` — Dutch 2027 Zonneplan dynamic tariff without net metering):
    - Buy (all-in):  (1 + vat_rate) * epex_bare + buy_markup_eur_kwh + energy_tax_eur_kwh
                     Default = 1.21 * epex_bare + 0.1265
    - Sell (export): During daylight (sunrise..sunset) when `epex_bare + sell_bonus_eur_kwh > 0`:
                     (epex_bare + sell_bonus_eur_kwh) * sell_bonus_multiplier
                     Default = (epex_bare + 0.0200) * 1.10 (Zonnebonus 2027).
                     Outside daylight or when `epex_bare + sell_bonus_eur_kwh <= 0`: bare `epex_bare`.
    """

    type: Literal["nl_dynamic_2027", "fixed", "passthrough"] = "nl_dynamic_2027"
    vat_rate: float = Field(default=0.21, ge=0.0)
    buy_markup_eur_kwh: float = Field(default=0.0200)
    energy_tax_eur_kwh: float = Field(default=0.1065)
    sell_bonus_eur_kwh: float = Field(default=0.0200)
    sell_bonus_multiplier: float = Field(default=1.10, ge=1.0, le=2.0)
    sell_bonus_daylight_only: bool = True
    sell_bonus_positive_only: bool = True
    fixed_buy_eur_kwh: float | None = None
    fixed_sell_eur_kwh: float | None = None

    @model_validator(mode="after")
    def _validate_fixed_tariff(self) -> TariffConfig:
        if self.type == "fixed":
            if self.fixed_buy_eur_kwh is None or self.fixed_sell_eur_kwh is None:
                raise ValueError(
                    "TariffConfig(type='fixed') requires both fixed_buy_eur_kwh and fixed_sell_eur_kwh"
                )
        return self

    def buy_price(self, epex_bare: float) -> float:
        from venuspilot.adapters.prices.tariffs import build_tariff_model

        return float(build_tariff_model(self).buy_price(epex_bare))

    def sell_price(
        self,
        epex_bare: float,
        *,
        slot_start_utc: datetime | None = None,
        latitude: float = 52.10,
        longitude: float = 5.10,
    ) -> float:
        from venuspilot.adapters.prices.tariffs import build_tariff_model

        return float(
            build_tariff_model(self).sell_price(
                epex_bare,
                slot_start_utc=slot_start_utc,
                latitude=latitude,
                longitude=longitude,
            )
        )


class PriceForecastConfig(BaseModel):
    """Optional ML price forecast tail (e.g. b3nn0/EpexPredictor) appended strictly after official EPEX slots."""

    enabled: bool = False
    type: Literal["epex_predictor"] = "epex_predictor"
    url: str = "http://epexpredictor"
    region: str = "NL"
    hours: int = Field(default=72, ge=24, le=168)
    uncertainty_eur_kwh: float = Field(default=0.0, ge=0.0, le=0.20)
    timeout_s: float = Field(default=10.0, gt=1.0, le=60.0)


class PricesConfig(BaseModel):
    """Modular price provider selection + optional fallback + tariff + ML forecast tail."""

    type: str = "energyzero_nl"
    fallback_type: str | None = None
    day_ahead_publish_hour: int = Field(default=13, ge=0, le=23)
    day_ahead_publish_minute: int = Field(default=5, ge=0, le=59)
    refresh_interval_minutes: int = Field(default=60, ge=5, le=360)
    options: dict[str, Any] = Field(default_factory=dict)
    tariff: TariffConfig = Field(default_factory=TariffConfig)
    forecast: PriceForecastConfig = Field(default_factory=PriceForecastConfig)


class SolarConfig(BaseModel):
    """Modular solar forecast provider selection + roof geometry."""

    type: str = "open_meteo"
    live_pv_stale_after_s: float = Field(default=120.0, gt=5.0)
    refresh_interval_minutes: int = Field(default=60, ge=5, le=360)
    planes: list[PvPlaneConfig] = Field(default_factory=lambda: [PvPlaneConfig()])
    options: dict[str, Any] = Field(default_factory=dict)


class MeterConfig(BaseModel):
    """Modular smart-meter provider selection for VenusPilot's 30s poll loop."""

    type: str = "p1_bridge_http"
    url: str = "http://p1-bridge:8081/api/p1"
    stale_alert_after_s: float = Field(default=60.0, gt=5.0)
    live_timeout_s: float = Field(default=1.0, gt=0.1, le=30.0)
    options: dict[str, Any] = Field(default_factory=dict)


class PlannerConfig(BaseModel):
    horizon_quarters: int = Field(default=144, ge=4, le=672)
    mode_threshold_kwh: float = Field(default=0.025, ge=0.0)
    min_arbitrage_margin_eur: float = Field(default=0.01, ge=0.0)
    tie_breaker_eur_per_kwh: float = Field(default=0.001, ge=0.0)
    mode_hysteresis_eur: float = Field(default=0.010, ge=0.0, le=0.20)
    min_charge_block_quarters: int = Field(default=2, ge=1, le=8)
    charge_sawtooth_window_quarters: int = Field(default=4, ge=0, le=12)
    single_quarter_charge_min_spread_eur: float = Field(default=0.05, ge=0.0, le=0.50)
    allow_pv_passthrough_hold: bool = True
    pv_passthrough_min_spread_eur: float = Field(default=0.02, ge=0.0, le=0.20)
    pv_passthrough_min_surplus_ratio: float = Field(default=1.5, ge=1.0, le=5.0)
    curtail_export_threshold_w: float = Field(default=100.0, ge=0.0)
    curtail_full_soc_margin_pct: float = Field(default=2.0, ge=0.0, le=20.0)
    ev_release_debounce_s: int = Field(default=45, ge=0, le=300)
    ev_max_pause_hours: float = Field(default=12.0, gt=0.0, le=48.0)
    ev_lookahead_quarters: int = Field(default=8, ge=0, le=24)
    ev_block_grid_charging: bool = False
    ev_allow_peak_discharge: bool = True
    ev_peak_discharge_min_spread_eur: float = Field(default=0.04, ge=0.0, le=0.50)
    allow_grid_export_arbitrage: bool = True


class LoadProfileBlockConfig(BaseModel):
    """Single local-time load profile block covering `[start_hour, end_hour)` without crossing midnight."""

    name: str = Field(..., min_length=1)
    start_hour: int = Field(..., ge=0, le=23)
    end_hour: int = Field(..., ge=1, le=24)
    default_w: float = Field(..., gt=0.0)
    min_w: float = Field(..., gt=0.0)
    max_w: float = Field(..., gt=0.0)

    @model_validator(mode="after")
    def _validate_block(self) -> LoadProfileBlockConfig:
        if self.start_hour >= self.end_hour:
            raise ValueError(
                f"Block {self.name!r}: start_hour ({self.start_hour}) must be strictly less than "
                f"end_hour ({self.end_hour}); blocks cannot cross midnight"
            )
        if self.min_w > self.max_w:
            raise ValueError(f"Block {self.name!r}: min_w ({self.min_w}) cannot exceed max_w ({self.max_w})")
        if not (self.min_w <= self.default_w <= self.max_w):
            raise ValueError(
                f"Block {self.name!r}: default_w ({self.default_w}) must lie within [{self.min_w}, {self.max_w}]"
            )
        return self


def default_load_profile_blocks() -> list[LoadProfileBlockConfig]:
    """Default 5 configurable daily load-profile blocks (local time)."""
    return [
        LoadProfileBlockConfig(name="night", start_hour=0, end_hour=7, default_w=400.0, min_w=200.0, max_w=700.0),
        LoadProfileBlockConfig(name="morning", start_hour=7, end_hour=12, default_w=450.0, min_w=200.0, max_w=1200.0),
        LoadProfileBlockConfig(name="afternoon", start_hour=12, end_hour=17, default_w=450.0, min_w=200.0, max_w=1500.0),
        LoadProfileBlockConfig(name="evening_peak", start_hour=17, end_hour=21, default_w=600.0, min_w=200.0, max_w=1500.0),
        LoadProfileBlockConfig(name="late_evening", start_hour=21, end_hour=24, default_w=450.0, min_w=200.0, max_w=1200.0),
    ]


class CalibrationConfig(BaseModel):
    load_profile_window_days: int = Field(default=14, ge=1)
    load_profile_recency_half_life_days: float = Field(default=5.0, gt=0.0, le=30.0)
    load_profile_min_day_coverage: float = Field(default=0.60, gt=0.0, le=1.0)
    load_profile_min_days: int = Field(default=3, ge=1)
    hourly_profile_min_days: int = Field(default=7, ge=3)
    weekday_weekend_min_weekdays: int = Field(default=4, ge=2)
    weekday_weekend_min_weekend_days: int = Field(default=2, ge=1)
    away_quiet_start_hour: int = Field(default=4, ge=0, le=23)
    away_quiet_end_hour: int = Field(default=7, ge=1, le=24)
    load_profile_blocks: list[LoadProfileBlockConfig] = Field(default_factory=default_load_profile_blocks)

    pv_factor_default: float = Field(default=0.85, gt=0.0)
    pv_factor_alpha: float = Field(default=0.10, gt=0.0, le=1.0)
    pv_factor_min: float = Field(default=0.50, gt=0.0)
    pv_factor_max: float = Field(default=1.30, gt=0.0)
    pv_factor_min_pred_kwh: float = Field(default=1.0, ge=0.0)
    pv_factor_min_coverage: float = Field(default=0.80, gt=0.0, le=1.0)

    # 4-plane NNLS PV growth model (East 35°, South 35°, West 35°, Flat 0° from DNI+DHI; stays in fallback until gates pass)
    pv_multiplane_enabled: bool = True
    pv_multiplane_min_samples: int = Field(default=96, ge=24)
    pv_multiplane_min_direct_samples: int = Field(default=32, ge=8)
    pv_multiplane_min_morning_samples: int = Field(default=12, ge=4)
    pv_multiplane_min_afternoon_samples: int = Field(default=12, ge=4)
    pv_multiplane_max_cond: float = Field(default=250.0, ge=10.0)
    pv_multiplane_ridge_alpha: float = Field(default=0.05, ge=0.0)
    pv_multiplane_ema_alpha: float = Field(default=0.15, gt=0.0, le=1.0)
    pv_multiplane_blend_full_samples: int = Field(default=240, ge=48)

    rte_default: float = Field(default=0.80, gt=0.0, le=1.0)
    rte_alpha: float = Field(default=0.05, gt=0.0, le=1.0)
    rte_min: float = Field(default=0.74, gt=0.0, le=1.0)
    rte_max: float = Field(default=0.86, gt=0.0, le=1.0)
    rte_min_charged_kwh: float = Field(default=15.0, gt=0.0)
    rte_min_days: int = Field(default=7, ge=1)
    rte_max_days: int = Field(default=21, ge=7, le=90)

    # Battery Calibration 2.0: usable capacity EWMA + quiet-HOLD standby drain separation
    cold_start_max_house_w: float = Field(default=2500.0, gt=500.0)
    battery_idle_threshold_w: float = Field(default=50.0, ge=0.0, le=500.0)
    usable_capacity_alpha: float = Field(default=0.10, gt=0.0, le=1.0)
    usable_capacity_min_soc_swing_pct: float = Field(default=45.0, ge=20.0, le=85.0)
    usable_capacity_min_ratio: float = Field(default=0.70, gt=0.3, le=1.0)
    standby_loss_alpha: float = Field(default=0.15, gt=0.0, le=1.0)
    standby_loss_max_w: float = Field(default=40.0, gt=1.0, le=100.0)

    @model_validator(mode="after")
    def _validate_load_profile_blocks(self) -> CalibrationConfig:
        if not self.load_profile_blocks:
            raise ValueError("load_profile_blocks must contain at least one block covering [0, 24)")
        names = [b.name for b in self.load_profile_blocks]
        if len(set(names)) != len(names):
            raise ValueError("load_profile_blocks must have unique names")

        ordered = sorted(self.load_profile_blocks, key=lambda b: b.start_hour)
        if ordered[0].start_hour != 0:
            raise ValueError(
                f"load_profile_blocks must start at hour 0 (got {ordered[0].start_hour})"
            )
        cursor = 0
        for blk in ordered:
            if blk.start_hour < cursor:
                raise ValueError(
                    f"load_profile_blocks overlap at hour {blk.start_hour} (block {blk.name!r})"
                )
            if blk.start_hour > cursor:
                raise ValueError(
                    f"load_profile_blocks gap between hour {cursor} and {blk.start_hour}"
                )
            cursor = blk.end_hour
        if cursor != 24:
            raise ValueError(f"load_profile_blocks must end at hour 24 (got {cursor})")

        self.load_profile_blocks = ordered

        if self.rte_min < 0.5:
            raise ValueError(f"rte_min ({self.rte_min}) must be >= 0.5")
        if not (self.rte_min <= self.rte_default <= self.rte_max):
            raise ValueError(
                f"rte_default ({self.rte_default}) must lie within "
                f"[rte_min={self.rte_min}, rte_max={self.rte_max}]"
            )
        if self.rte_max_days < self.rte_min_days:
            raise ValueError(
                f"rte_max_days ({self.rte_max_days}) cannot be less than rte_min_days ({self.rte_min_days})"
            )
        if not (self.pv_factor_min <= self.pv_factor_default <= self.pv_factor_max):
            raise ValueError(
                f"pv_factor_default ({self.pv_factor_default}) must lie within "
                f"[pv_factor_min={self.pv_factor_min}, pv_factor_max={self.pv_factor_max}]"
            )
        return self

    @property
    def night_block(self) -> LoadProfileBlockConfig:
        """Return the `night` block (or whichever block starts at hour 0)."""
        for blk in self.load_profile_blocks:
            if blk.name in {"night", "nacht"}:
                return blk
        return self.load_profile_blocks[0]

    def block_for_hour(self, local_hour: int) -> LoadProfileBlockConfig:
        """Return the configured block covering `local_hour` in `[0, 23]`."""
        hr = int(local_hour) % 24
        for blk in self.load_profile_blocks:
            if blk.start_hour <= hr < blk.end_hour:
                return blk
        return self.load_profile_blocks[-1]

    def default_load_profile(self) -> dict[str, float]:
        return {blk.name: float(blk.default_w) for blk in self.load_profile_blocks}


class ModbusConfig(BaseModel):
    host: str = ""
    port: int = Field(default=502, ge=1, le=65535)
    unit_id: int = Field(default=1, ge=0, le=255)
    soc_register_mode: Literal["gen3_34002", "legacy_32104"] = "gen3_34002"
    timeout_s: float = Field(default=2.0, gt=0.5)
    retries: int = Field(default=0, ge=0, le=3)
    inter_request_delay_ms: int = Field(default=50, ge=0, le=500)
    poll_interval_s: int = Field(default=30, ge=5)
    dry_run: bool = True
    neutral_strategy: NeutralStrategy = NeutralStrategy.MAX_DISCHARGE_ZERO
    enable_rs485_before_force_mode: bool = True
    ac_power_invert_sign: bool = False
    readback_delay_s: float = Field(default=3.0, ge=0.0)
    readback_retries: int = Field(default=3, ge=1)
    drift_circuit_breaker_failures: int = Field(default=3, ge=1, le=10)
    drift_circuit_cooldown_s: int = Field(default=3600, ge=60, le=86400)
    outage_alert_after_s: int = Field(default=180, ge=30)
    soc_glitch_max_jump_pct: float = Field(default=15.0, gt=0.0)
    soc_glitch_confirm_reads: int = Field(default=3, ge=1)
    balance_soft_days: int = Field(default=7, ge=1)
    balance_hard_days: int = Field(default=14, ge=1)
    balance_taper_w: int = Field(default=50, ge=0)
    balance_taper_minutes: int = Field(default=10, ge=1)
    balance_timeout_minutes: int = Field(default=120, ge=10)

    @model_validator(mode="after")
    def _validate_balance_days(self) -> ModbusConfig:
        if self.balance_soft_days > self.balance_hard_days:
            raise ValueError(
                f"balance_soft_days ({self.balance_soft_days}) cannot exceed balance_hard_days ({self.balance_hard_days})"
            )
        return self


class P1BridgeConfig(BaseModel):
    source_type: str = "homey_dongle_ws"
    dongle_ws_url: str = ""
    listen_host: str = "0.0.0.0"
    listen_port: int = Field(default=8081, ge=1, le=65535)
    stale_after_s: float = Field(default=15.0, gt=1.0)
    stale_http_mode: Literal["503", "zero"] = "503"
    max_plausible_power_w: float = Field(default=30000.0, gt=1000.0)
    venuspilot_p1_url: str = "http://p1-bridge:8081/api/p1"
    p1_stale_alert_after_s: float = Field(default=60.0, gt=5.0)


class ApiConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)
    webhook_secret: str = ""


class StorageConfig(BaseModel):
    db_path: str = "/data/venuspilot.db"
    retention_days: int = Field(default=90, ge=14)
    backup_dir: str = ""
    backup_retention_days: int = Field(default=7, ge=1)
    event_log_max_rows: int = Field(default=1000, ge=100, le=50000)
    event_log_retention_days: int = Field(default=30, ge=1, le=365)
    daily_maintenance_hour: int = Field(default=3, ge=0, le=23)
    daily_maintenance_minute: int = Field(default=15, ge=0, le=59)


class Settings(BaseModel):
    log_level: str = "INFO"
    http_timeout_s: float = Field(default=15.0, gt=1.0, le=120.0)
    watchdog_restart_after_s: float = Field(default=300.0, ge=60.0, le=3600.0)
    location: LocationConfig = Field(default_factory=LocationConfig)
    # Modular adapter configuration blocks (primary v0.1+ community layout)
    battery: BatteryConfig = Field(default_factory=BatteryConfig)
    prices: PricesConfig = Field(default_factory=PricesConfig)
    solar: SolarConfig = Field(default_factory=SolarConfig)
    meter: MeterConfig = Field(default_factory=MeterConfig)
    planner: PlannerConfig = Field(default_factory=PlannerConfig)
    calibration: CalibrationConfig = Field(default_factory=CalibrationConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)

    # Legacy/typed convenience blocks synchronized with modular adapter blocks
    pv_planes: list[PvPlaneConfig] = Field(default_factory=lambda: [PvPlaneConfig()])
    tariff: TariffConfig = Field(default_factory=TariffConfig)
    modbus: ModbusConfig = Field(default_factory=ModbusConfig)
    p1_bridge: P1BridgeConfig = Field(default_factory=P1BridgeConfig)

    @model_validator(mode="before")
    @classmethod
    def _normalize_modular_and_legacy_sections(cls, data: Any) -> Any:
        """Keep modular `prices`/`solar`/`meter`/`battery.driver` and legacy
        `tariff`/`pv_planes`/`p1_bridge`/`modbus` sections seamlessly synchronized."""
        if not isinstance(data, dict):
            return data
        out = dict(data)

        # 1. Battery driver <-> modbus sync
        batt = out.get("battery")
        if isinstance(batt, dict) and isinstance(batt.get("driver"), dict) and batt["driver"] and "modbus" not in out:
            if batt.get("type", "marstek_venus_e3") == "marstek_venus_e3":
                out["modbus"] = dict(batt["driver"])

        # 2. Prices <-> tariff sync
        prices = out.get("prices")
        if isinstance(prices, dict) and "tariff" in prices and "tariff" not in out:
            out["tariff"] = prices["tariff"]
        elif "tariff" in out and (not isinstance(prices, dict) or "tariff" not in prices):
            p_copy = dict(prices) if isinstance(prices, dict) else {}
            p_copy["tariff"] = out["tariff"]
            out["prices"] = p_copy

        # 3. Solar <-> pv_planes sync
        solar = out.get("solar")
        if isinstance(solar, dict) and "planes" in solar and "pv_planes" not in out:
            out["pv_planes"] = solar["planes"]
        elif "pv_planes" in out and (not isinstance(solar, dict) or "planes" not in solar):
            s_copy = dict(solar) if isinstance(solar, dict) else {}
            s_copy["planes"] = out["pv_planes"]
            out["solar"] = s_copy

        # 4. Meter <-> p1_bridge sync
        meter = out.get("meter")
        p1b = out.get("p1_bridge")
        if isinstance(meter, dict) and "p1_bridge" not in out:
            p1_copy: dict[str, Any] = {}
            if "url" in meter:
                p1_copy["venuspilot_p1_url"] = meter["url"]
            if "stale_alert_after_s" in meter:
                p1_copy["p1_stale_alert_after_s"] = meter["stale_alert_after_s"]
            if isinstance(meter.get("options"), dict):
                for k in ("source_type", "dongle_ws_url", "listen_host", "listen_port", "stale_after_s", "stale_http_mode", "max_plausible_power_w"):
                    if k in meter["options"]:
                        p1_copy[k] = meter["options"][k]
            if p1_copy:
                out["p1_bridge"] = p1_copy
        elif isinstance(p1b, dict) and "meter" not in out:
            m_copy: dict[str, Any] = {"type": "p1_bridge_http"}
            if "venuspilot_p1_url" in p1b:
                m_copy["url"] = p1b["venuspilot_p1_url"]
            if "p1_stale_alert_after_s" in p1b:
                m_copy["stale_alert_after_s"] = p1b["p1_stale_alert_after_s"]
            out["meter"] = m_copy

        return out

    @model_validator(mode="after")
    def _post_sync_aliases(self) -> Settings:
        # Ensure typed mirror sections stay consistent after programmatic instantiation (M1: respect model_fields_set)
        if "prices" in self.model_fields_set and "tariff" not in self.model_fields_set:
            self.tariff = self.prices.tariff
        else:
            self.prices.tariff = self.tariff

        if "solar" in self.model_fields_set and "pv_planes" not in self.model_fields_set:
            self.pv_planes = self.solar.planes
        else:
            self.solar.planes = self.pv_planes

        if "meter" in self.model_fields_set and "p1_bridge" not in self.model_fields_set:
            self.p1_bridge.venuspilot_p1_url = self.meter.url
            self.p1_bridge.p1_stale_alert_after_s = self.meter.stale_alert_after_s
        elif self.meter.type == "p1_bridge_http":
            self.meter.url = self.p1_bridge.venuspilot_p1_url
            self.meter.stale_alert_after_s = self.p1_bridge.p1_stale_alert_after_s

        # H1: Keep dry_run unified across `modbus.dry_run` and `battery.driver["dry_run"]` for ALL battery adapters
        if "dry_run" in self.battery.driver and "modbus" not in self.model_fields_set:
            drv_dry = self.battery.driver["dry_run"]
            self.modbus.dry_run = _parse_bool(drv_dry) if isinstance(drv_dry, str) else bool(drv_dry)
        self.battery.driver["dry_run"] = bool(self.modbus.dry_run)
        return self


def _parse_bool(val: str) -> bool:
    norm = val.strip().lower()
    if norm in {"1", "true", "yes", "on"}:
        return True
    if norm in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value {val!r}; expected true/false, 1/0, yes/no, or on/off")


def load_settings(config_path: str | Path | None = None) -> Settings:
    """Load Settings from YAML config file and apply environment overrides."""
    raw: dict[str, Any] = {}
    env_config_path = os.getenv("CONFIG_PATH")
    explicit_path = config_path if config_path is not None else env_config_path
    if explicit_path:
        resolved_path = Path(explicit_path)
        if not resolved_path.is_file():
            raise FileNotFoundError(f"Configuration file not found: {resolved_path}")
    else:
        resolved_path = Path("config/config.yaml")
        if not resolved_path.is_file():
            logger.warning(
                "Default config file %s not found; using built-in Settings defaults",
                resolved_path,
            )

    if resolved_path.is_file():
        with resolved_path.open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh)
            if isinstance(loaded, dict):
                raw = loaded

    settings = Settings.model_validate(raw)

    # Environment variable overrides (secrets, hostnames, adapter types, runtime flags)
    if v := os.getenv("LOG_LEVEL"):
        settings.log_level = v.upper()
    if v := os.getenv("BATTERY_TYPE"):
        settings.battery.type = v.strip()
    if v := os.getenv("PRICES_TYPE"):
        settings.prices.type = v.strip()
    if v := os.getenv("PRICES_FALLBACK_TYPE"):
        settings.prices.fallback_type = v.strip() or None
    if v := (os.getenv("ENTSOE_API_KEY") or os.getenv("EPEXPREDICTOR_ENTSOE_API_KEY")):
        settings.prices.options.setdefault("api_key", v.strip())
    if v := os.getenv("SOLAR_TYPE"):
        settings.solar.type = v.strip()
    if v := os.getenv("METER_TYPE"):
        settings.meter.type = v.strip()
    if (v := os.getenv("DRY_RUN")) is not None and v.strip() != "":
        dry_val = _parse_bool(v)
        settings.modbus.dry_run = dry_val
        settings.battery.driver["dry_run"] = dry_val
    if "MARSTEK_HOST" in os.environ:
        # Explicit empty MARSTEK_HOST= in .env intentionally clears host (pre-hardware standby)
        settings.modbus.host = os.environ["MARSTEK_HOST"].strip()
        settings.battery.driver["host"] = settings.modbus.host
    if v := os.getenv("MARSTEK_PORT"):
        settings.modbus.port = int(v)
    if v := os.getenv("MARSTEK_UNIT_ID"):
        settings.modbus.unit_id = int(v)
    if v := (os.getenv("P1_DONGLE_WS_URL") or os.getenv("HOMEY_DONGLE_WS_URL")):
        settings.p1_bridge.dongle_ws_url = v
    if v := os.getenv("P1_BRIDGE_URL"):
        settings.p1_bridge.venuspilot_p1_url = v
        settings.meter.url = v
    if v := os.getenv("P1_LISTEN_HOST"):
        settings.p1_bridge.listen_host = v
    if v := os.getenv("P1_LISTEN_PORT"):
        settings.p1_bridge.listen_port = int(v)
    if v := os.getenv("P1_STALE_HTTP_MODE"):
        mode_val = v.strip().lower()
        if mode_val not in {"503", "zero"}:
            raise ValueError(f"Invalid P1_STALE_HTTP_MODE={v!r}; expected '503' or 'zero'")
        settings.p1_bridge.stale_http_mode = mode_val  # type: ignore[assignment]
    if v := os.getenv("WEBHOOK_SECRET"):
        settings.api.webhook_secret = v
    if v := os.getenv("API_HOST"):
        settings.api.host = v
    if v := os.getenv("API_PORT"):
        settings.api.port = int(v)
    if v := os.getenv("DB_PATH"):
        settings.storage.db_path = v

    return Settings.model_validate(settings.model_dump())
