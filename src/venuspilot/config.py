"""Configuration loading & validation (YAML + environment variable overrides)."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from venuspilot.models import NeutralStrategy

logger = logging.getLogger("venuspilot.config")


class LocationConfig(BaseModel):
    latitude: float = 52.10
    longitude: float = 5.10
    timezone: str = "Europe/Amsterdam"


class PvPlaneConfig(BaseModel):
    """Single PV roof plane for Open-Meteo `global_tilted_irradiance`.

    Open-Meteo azimuth convention: 0 = South, -90 = East, +90 = West, ±180 = North.
    """

    name: str = "main_roof"
    kwp: float = Field(default=4.0, ge=0.0)
    tilt: float = Field(default=35.0, ge=0.0, le=90.0)
    azimuth: float = Field(default=0.0, ge=-180.0, le=180.0)


class BatteryConfig(BaseModel):
    """Marstek Venus E 3.0 capacity and power limits.

    `usable_capacity_kwh` represents AC-dischargeable energy over the range
    `[min_soc_pct, max_soc_pct]` (e.g. 4.70 kWh at 800 W across 12%..100%).
    DoD is NOT applied twice.
    """

    nominal_capacity_kwh: float = Field(default=5.12, gt=0.0)
    usable_capacity_kwh: float = Field(default=4.70, gt=0.0)
    min_soc_pct: float = Field(default=12.0, ge=0.0, lt=100.0)
    max_soc_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    max_charge_w: int = Field(default=800, ge=0, le=2500)
    max_discharge_w: int = Field(default=800, ge=0, le=2500)
    degradation_eur_per_kwh: float = Field(default=0.06, ge=0.0)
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
        """Clamp wattage to [0, limit_w] and round to Marstek step without exceeding `limit_w`."""
        clamped = max(0.0, min(float(limit_w), float(watts)))
        step = self.power_step_w
        rounded = int(round(clamped / step) * step)
        if rounded > limit_w:
            rounded = int((limit_w // step) * step)
        return max(0, rounded)


class TariffConfig(BaseModel):
    """2027 Zonneplan dynamic tariff formula (no net metering).

    - Buy (all-in):  (1 + vat_rate) * epex_bare + buy_markup_eur_kwh + energy_tax_eur_kwh
                     Default = 1.21 * epex_bare + 0.1265
    - Sell (export): epex_bare + sell_bonus_eur_kwh  (no VAT, no energy tax, allows negative)
                     Default = epex_bare + 0.0200
    """

    vat_rate: float = Field(default=0.21, ge=0.0)
    buy_markup_eur_kwh: float = Field(default=0.0200)
    energy_tax_eur_kwh: float = Field(default=0.1065)
    sell_bonus_eur_kwh: float = Field(default=0.0200)

    def buy_price(self, epex_bare: float) -> float:
        return (1.0 + self.vat_rate) * epex_bare + self.buy_markup_eur_kwh + self.energy_tax_eur_kwh

    def sell_price(self, epex_bare: float) -> float:
        return epex_bare + self.sell_bonus_eur_kwh


class PlannerConfig(BaseModel):
    horizon_quarters: int = Field(default=144, ge=4, le=192)
    mode_threshold_kwh: float = Field(default=0.025, ge=0.0)
    min_arbitrage_margin_eur: float = Field(default=0.02, ge=0.0)
    tie_breaker_eur_per_kwh: float = Field(default=0.001, ge=0.0)
    mode_hysteresis_eur: float = Field(default=0.015, ge=0.0, le=0.20)
    min_charge_block_quarters: int = Field(default=2, ge=1, le=8)
    ev_release_debounce_s: int = Field(default=45, ge=0, le=300)
    ev_max_pause_hours: float = Field(default=12.0, gt=0.0, le=48.0)
    ev_block_grid_charging: bool = False
    allow_grid_export_arbitrage: bool = False

    @model_validator(mode="after")
    def _validate_export_arbitrage(self) -> PlannerConfig:
        if self.allow_grid_export_arbitrage:
            raise ValueError(
                "Export arbitrage is not yet implemented with split house/export discharge variables"
            )
        return self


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
    """Default 5 configurable daily load-profile blocks (Europe/Amsterdam local time)."""
    return [
        LoadProfileBlockConfig(name="night", start_hour=0, end_hour=7, default_w=400.0, min_w=200.0, max_w=700.0),
        LoadProfileBlockConfig(name="morning", start_hour=7, end_hour=12, default_w=450.0, min_w=200.0, max_w=1200.0),
        LoadProfileBlockConfig(name="afternoon", start_hour=12, end_hour=17, default_w=450.0, min_w=200.0, max_w=1500.0),
        LoadProfileBlockConfig(name="evening_peak", start_hour=17, end_hour=21, default_w=600.0, min_w=200.0, max_w=1500.0),
        LoadProfileBlockConfig(name="late_evening", start_hour=21, end_hour=24, default_w=450.0, min_w=200.0, max_w=1200.0),
    ]


class CalibrationConfig(BaseModel):
    load_profile_window_days: int = Field(default=7, ge=1)
    load_profile_min_day_coverage: float = Field(default=0.60, gt=0.0, le=1.0)
    load_profile_min_days: int = Field(default=3, ge=1)
    load_profile_blocks: list[LoadProfileBlockConfig] = Field(default_factory=default_load_profile_blocks)

    # Legacy alias fields kept for backwards compatibility (mirror `night` block when untouched)
    base_load_default_w: float = Field(default=400.0, gt=0.0)
    base_load_min_w: float = Field(default=200.0, gt=0.0)
    base_load_max_w: float = Field(default=700.0, gt=0.0)
    base_load_window_days: int = Field(default=7, ge=1)
    base_load_min_samples: int = Field(default=48, ge=1)

    pv_factor_default: float = Field(default=0.85, gt=0.0)
    pv_factor_alpha: float = Field(default=0.10, gt=0.0, le=1.0)
    pv_factor_min: float = Field(default=0.50, gt=0.0)
    pv_factor_max: float = Field(default=1.30, gt=0.0)
    pv_factor_min_pred_kwh: float = Field(default=1.0, ge=0.0)
    pv_factor_min_coverage: float = Field(default=0.80, gt=0.0, le=1.0)

    rte_default: float = Field(default=0.80, gt=0.0, le=1.0)
    rte_alpha: float = Field(default=0.05, gt=0.0, le=1.0)
    rte_min: float = Field(default=0.74, gt=0.0, le=1.0)
    rte_max: float = Field(default=0.86, gt=0.0, le=1.0)
    rte_min_charged_kwh: float = Field(default=15.0, gt=0.0)
    rte_min_days: int = Field(default=7, ge=1)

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
    host: str = "192.168.1.50"
    port: int = Field(default=502, ge=1, le=65535)
    unit_id: int = Field(default=1, ge=0, le=255)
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
    outage_alert_after_s: int = Field(default=180, ge=30)
    soc_glitch_max_jump_pct: float = Field(default=15.0, gt=0.0)
    soc_glitch_confirm_reads: int = Field(default=3, ge=1)
    balance_soft_days: int = Field(default=7, ge=1)
    balance_hard_days: int = Field(default=14, ge=1)
    balance_taper_w: int = Field(default=50, ge=0)
    balance_taper_minutes: int = Field(default=10, ge=1)
    balance_timeout_minutes: int = Field(default=120, ge=10)


class P1BridgeConfig(BaseModel):
    dongle_ws_url: str = "ws://192.168.1.60/ws"
    listen_host: str = "0.0.0.0"
    listen_port: int = Field(default=8081, ge=1, le=65535)
    stale_after_s: float = Field(default=15.0, gt=1.0)
    stale_http_mode: Literal["503", "zero"] = "503"
    max_plausible_power_w: float = Field(default=30000.0, gt=1000.0)
    venuspilot_p1_url: str = "http://p1-bridge:8081/api/p1"
    p1_stale_alert_after_s: float = Field(default=60.0, gt=5.0)


class HomeyAvdCapabilitiesConfig(BaseModel):
    soc: str = "measure_battery"
    power: str = "measure_power"
    mode: str = "string_mode"
    base_load: str = "number_base_load"
    pv_factor: str = "number_pv_factor"
    rte: str = "number_rte"
    savings_today: str = "number_savings_today"


class HomeyInsightsConfig(BaseModel):
    grid_power_uri: str = ""
    grid_power_id: str = ""
    pv_power_uri: str = ""
    pv_power_id: str = ""
    pv_live_device_id: str = ""
    pv_live_capability: str = "measure_power"


class HomeyConfig(BaseModel):
    base_url: str = ""
    api_key: str = ""
    avd_device_id: str = ""
    push_interval_s: int = Field(default=60, ge=15)
    homey_webhook_path: str = "/webhook"
    alert_webhook_event: str = "venuspilot_alert"
    alert_cooldown_s: int = Field(default=1800, ge=60)
    homey_power_invert_sign: bool = False
    # Optionele EV-laadpaal polling-fallback (vangt zowel gemiste EV-stops als gemiste EV-starts op)
    ev_device_id: str = ""
    ev_power_capability: str = "measure_power"
    ev_active_threshold_w: float = Field(default=500.0, ge=0.0)
    ev_poll_interval_s: int = Field(default=600, ge=60)
    ev_idle_poll_interval_s: int = Field(default=180, ge=30)
    avd_capabilities: HomeyAvdCapabilitiesConfig = Field(default_factory=HomeyAvdCapabilitiesConfig)
    insights: HomeyInsightsConfig = Field(default_factory=HomeyInsightsConfig)


class ApiConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)
    webhook_secret: str = ""


class StorageConfig(BaseModel):
    db_path: str = "/data/venuspilot.db"
    retention_days: int = Field(default=90, ge=14)
    backup_dir: str = ""
    backup_retention_days: int = Field(default=7, ge=1)


class Settings(BaseModel):
    log_level: str = "INFO"
    location: LocationConfig = Field(default_factory=LocationConfig)
    pv_planes: list[PvPlaneConfig] = Field(default_factory=lambda: [PvPlaneConfig()])
    battery: BatteryConfig = Field(default_factory=BatteryConfig)
    tariff: TariffConfig = Field(default_factory=TariffConfig)
    planner: PlannerConfig = Field(default_factory=PlannerConfig)
    calibration: CalibrationConfig = Field(default_factory=CalibrationConfig)
    modbus: ModbusConfig = Field(default_factory=ModbusConfig)
    p1_bridge: P1BridgeConfig = Field(default_factory=P1BridgeConfig)
    homey: HomeyConfig = Field(default_factory=HomeyConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)


def _parse_bool(val: str) -> bool:
    return val.strip().lower() in {"1", "true", "yes", "on"}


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

    # Environment variable overrides (secrets, hostnames, runtime flags)
    if v := os.getenv("LOG_LEVEL"):
        settings.log_level = v.upper()
    if (v := os.getenv("DRY_RUN")) is not None and v != "":
        settings.modbus.dry_run = _parse_bool(v)
    if v := os.getenv("MARSTEK_HOST"):
        settings.modbus.host = v
    if v := os.getenv("MARSTEK_PORT"):
        settings.modbus.port = int(v)
    if v := os.getenv("MARSTEK_UNIT_ID"):
        settings.modbus.unit_id = int(v)
    if v := os.getenv("HOMEY_DONGLE_WS_URL"):
        settings.p1_bridge.dongle_ws_url = v
    if v := os.getenv("P1_BRIDGE_URL"):
        settings.p1_bridge.venuspilot_p1_url = v
    if v := os.getenv("P1_LISTEN_HOST"):
        settings.p1_bridge.listen_host = v
    if v := os.getenv("P1_LISTEN_PORT"):
        settings.p1_bridge.listen_port = int(v)
    if v := os.getenv("P1_STALE_HTTP_MODE"):
        mode_val = v.strip().lower()
        if mode_val not in {"503", "zero"}:
            raise ValueError(f"Invalid P1_STALE_HTTP_MODE={v!r}; expected '503' or 'zero'")
        settings.p1_bridge.stale_http_mode = mode_val  # type: ignore[assignment]
    if v := os.getenv("HOMEY_BASE_URL"):
        settings.homey.base_url = v.rstrip("/")
    if v := os.getenv("HOMEY_API_KEY"):
        settings.homey.api_key = v
    if v := os.getenv("HOMEY_AVD_DEVICE_ID"):
        settings.homey.avd_device_id = v
    if v := os.getenv("HOMEY_WEBHOOK_PATH"):
        settings.homey.homey_webhook_path = v
    if v := os.getenv("WEBHOOK_SECRET"):
        settings.api.webhook_secret = v
    if v := os.getenv("API_HOST"):
        settings.api.host = v
    if v := os.getenv("API_PORT"):
        settings.api.port = int(v)
    if v := os.getenv("DB_PATH"):
        settings.storage.db_path = v

    return Settings.model_validate(settings.model_dump())
