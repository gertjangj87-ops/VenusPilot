"""Module 5b & 6: FastAPI server for EV webhook, status, override, logs, Swagger, and /schedule widget."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hmac
import logging
import math
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from venuspilot import __version__
from venuspilot.core.logging_utils import RING_BUFFER_MAXLEN, merge_and_deduplicate_logs
from venuspilot.core.scheduler import OverrideConflictError, VenusPilotEngine

logger = logging.getLogger("venuspilot.api")

_STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
_ALLOWED_OVERRIDE_MODES = frozenset({"AUTO", "CHARGE", "HOLD", "DISCHARGE", "EXPORT"})

_API_DESCRIPTION = (
    "Local LAN HTTP API for **VenusPilot**, the 15-minute EPEX & PV strategic controller "
    "for the Marstek Venus E 3.0 home battery (focused on the Netherlands: Dutch 2027 dynamic tariffs, "
    "EPEX SPOT NL, and DSMR P1 smart meters; costs and optimization behavior may differ in other countries).\n\n"
    "### Security & Local Operation\n"
    "- All services run strictly on your local network (LAN / Tailscale).\n"
    "- Protected endpoints (`POST /api/ev`, `POST /api/pv`, `POST /api/override`, `GET /api/logs`) authenticate "
    "exclusively via the **`X-API-Key`** HTTP header using `WEBHOOK_SECRET` (query parameters are rejected).\n"
    "- In live mode (`DRY_RUN=false`), protected endpoints fail closed with HTTP `503` if `WEBHOOK_SECRET` is empty."
)

_OPENAPI_TAGS = [
    {
        "name": "Monitoring",
        "description": "Liveness health check, live battery/calibration status, and the 36-hour strategic schedule.",
    },
    {
        "name": "Control",
        "description": "EV charging session webhooks, solar PV telemetry pushes, and temporary manual battery mode overrides (`X-API-Key` required).",
    },
    {
        "name": "Logs",
        "description": "Bounded in-memory ring buffer and persistent SQLite event logs (`X-API-Key` required).",
    },
    {
        "name": "Dashboard",
        "description": "Self-contained HTML/SVG dashboards designed for browsers and smart-home iframes.",
    },
]

_api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="Shared `WEBHOOK_SECRET` passed via the `X-API-Key` HTTP header.",
)


# ----------------------------------------------------------------------
# Request & Response Schemas (OpenAPI / Swagger)
# ----------------------------------------------------------------------
class ErrorDetailResponse(BaseModel):
    detail: Any = Field(..., description="Human-readable error message or structured validation details.")


class EvWebhookPayload(BaseModel):
    model_config = ConfigDict(
        allow_inf_nan=False,
        json_schema_extra={
            "examples": [
                {"charging": True, "power_w": 7400.0},
                {"charging": False},
            ]
        },
    )

    charging: bool = Field(..., description="True when EV charging starts (immediate EV_PAUSE); False when stopped.")
    power_w: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="Optional current EV charger power in Watts (for logging and status display).",
        examples=[7400.0],
    )


class HomeStatePayload(BaseModel):
    state: Literal["home", "away"] = Field(
        ...,
        description="Occupancy state: `home` (normal 5-block load profile) or `away` (uses `night` standby load for all hours).",
        examples=["away"],
    )
    ttl_hours: float | None = Field(
        default=None,
        gt=0.0,
        le=720.0,
        description="Optional auto-expiry duration in hours for `away` (prevents getting stuck if a `home` webhook is missed).",
        examples=[48.0],
    )


class HomeStateResponse(BaseModel):
    home_state: str = Field(..., description="Active occupancy state (`home` or `away`).")
    home_state_until_utc: str | None = Field(
        default=None, description="ISO-8601 UTC timestamp when `away` auto-expires, or null if indefinite."
    )


class EvWebhookResponse(BaseModel):
    ev_charging: bool = Field(..., description="Whether EV_PAUSE is currently active.")
    debounce_pending: bool = Field(..., description="True while the 45-second EV stop release debounce is counting down.")
    active_mode: str = Field(..., description="Current effective battery mode (`CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`, `EV_PAUSE`).")
    release_in_s: int | None = Field(
        default=None,
        description="Remaining debounce delay in seconds before EV_PAUSE releases (only when `debounce_pending=true`).",
    )


class PvSlotPayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    start_utc: datetime = Field(..., description="15-minute slot start timestamp (ISO-8601 UTC or timezone-aware).")
    avg_w: float = Field(..., ge=0.0, le=100000.0, allow_inf_nan=False, description="Average solar power for the 15-minute slot (W).")


class PvPushPayload(BaseModel):
    model_config = ConfigDict(
        allow_inf_nan=False,
        json_schema_extra={
            "examples": [
                {"power_w": 1450.0},
                {"slots": [{"start_utc": "2027-06-15T10:00:00Z", "avg_w": 1200.0}]},
            ]
        },
    )

    power_w: float | None = Field(
        default=None,
        ge=0.0,
        le=100000.0,
        allow_inf_nan=False,
        description="Current live solar generation power in Watts (fresh for 120s).",
        examples=[1450.0],
    )
    slots: list[PvSlotPayload] | None = Field(
        default=None,
        max_length=1000,
        description="Optional list of 15-minute historical PV power slots to backfill into SQLite without overwriting live data.",
    )

    @model_validator(mode="after")
    def _require_power_or_slots(self) -> PvPushPayload:
        if self.power_w is None and not self.slots:
            raise ValueError("Provide at least one of `power_w` or non-empty `slots`")
        return self


class PvPushResponse(BaseModel):
    latest_pv_w: float | None = Field(..., description="Latest live PV power cached in RAM (W).")
    updated_at: str | None = Field(..., description="ISO-8601 UTC timestamp of latest live PV push.")
    slots_filled: int = Field(..., ge=0, description="Number of 15-minute historical PV rows inserted or filled.")


class OverridePayload(BaseModel):
    model_config = ConfigDict(
        allow_inf_nan=False,
        json_schema_extra={
            "examples": [
                {"mode": "CHARGE", "duration_minutes": 120, "charge_power_w": 800, "target_soc_pct": 95},
                {"mode": "HOLD", "duration_minutes": 60},
                {"mode": "AUTO"},
            ]
        },
    )

    mode: str = Field(
        ...,
        description="Target mode: `AUTO` (clear override), `CHARGE`, `HOLD`, `DISCHARGE`, or `EXPORT` (`EV_PAUSE` is rejected).",
        examples=["CHARGE"],
    )
    duration_minutes: int = Field(
        default=60,
        ge=1,
        le=1440,
        description="Duration in minutes before automatically returning to `AUTO` (1–1440).",
        examples=[60],
    )
    charge_power_w: int | None = Field(
        default=None,
        ge=0,
        le=10000,
        description="Optional grid-charge power in Watts for `CHARGE` (defaults to configured `max_charge_w`; 0 is rejected).",
        examples=[800],
    )
    discharge_power_w: int | None = Field(
        default=None,
        ge=0,
        le=10000,
        description="Optional force-discharge power in Watts for `EXPORT` (defaults to configured `max_discharge_w`; 0 is rejected).",
        examples=[800],
    )
    target_soc_pct: int | None = Field(
        default=None,
        ge=10,
        le=100,
        description="Optional hardware stop-SoC target (`42011 TARGET_SOC`) in percent (10–100).",
        examples=[95],
    )
    force: bool = Field(
        default=False,
        description="Set true to explicitly bypass the HTTP 409 fuse guard when overriding to `CHARGE` during active EV charging.",
    )

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, val: str) -> str:
        norm = val.strip().upper()
        if norm not in _ALLOWED_OVERRIDE_MODES:
            raise ValueError(
                f"Unsupported override mode {val!r}; allowed: AUTO, CHARGE, HOLD, DISCHARGE, EXPORT"
            )
        return norm

    @model_validator(mode="after")
    def _validate_charge_power(self) -> OverridePayload:
        if self.mode == "CHARGE" and self.charge_power_w == 0:
            raise ValueError("charge_power_w cannot be 0 when mode is CHARGE; use HOLD instead")
        if self.mode == "EXPORT" and self.discharge_power_w == 0:
            raise ValueError("discharge_power_w cannot be 0 when mode is EXPORT; use HOLD instead")
        return self


class OverrideSummary(BaseModel):
    mode: str = Field(..., description="Active overridden mode (`CHARGE`, `HOLD`, `DISCHARGE`, or `EXPORT`).")
    until_utc: str = Field(..., description="ISO-8601 UTC timestamp when the manual override expires.")


class OverrideResponse(BaseModel):
    override: OverrideSummary | None = Field(..., description="Active manual override details, or null when `AUTO`.")
    active_mode: str = Field(..., description="Effective active battery mode after applying the override.")
    ev_charging_active: bool = Field(..., description="True if an EV charging session is currently active.")


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: Literal["ok", "unhealthy"] = Field(..., description="Overall process liveness status.")
    dry_run: bool = Field(..., description="True when running in Shadow Mode (`DRY_RUN=true`).")
    active_mode: str = Field(..., description="Current effective battery mode.")
    block_pv_charge: bool = Field(default=False, description="True when HOLD is blocking PV absorption (RAM Standby) to export solar at a better price.")
    pv_charging: bool = Field(default=False, description="True when the battery is currently charging from solar PV surplus (> 25 W).")
    pv_charge_w: float = Field(default=0.0, description="Estimated battery charging power coming from solar PV surplus (W).")
    marginal_energy_value_eur_kwh: float | None = Field(default=None, description="LP shadow price (lambda_0) of 1 kWh AC-out stored in the battery right now (€/kWh).")
    curtail_pv_recommended: bool = Field(default=False, description="True when export price is negative and battery is full or grid export exceeds 100 W.")
    has_plan: bool = Field(..., description="True once at least one strategic plan has been computed.")
    has_telemetry: bool = Field(..., description="True once at least one Modbus telemetry poll has succeeded.")
    tasks_ok: bool = Field(..., description="True when all background scheduler loops are alive.")
    dead_tasks: list[str] = Field(..., description="Names of any unexpectedly exited background tasks.")
    poll_age_s: float | None = Field(..., description="Seconds since the last poll loop attempt (monotonic).")
    last_poll_attempt_age_s: float | None = Field(..., description="Alias of `poll_age_s`.")
    last_poll_success_utc: str | None = Field(..., description="ISO-8601 UTC timestamp of last successful Modbus poll.")
    plan_age_s: float | None = Field(..., description="Seconds since the last planner loop attempt (monotonic).")
    last_plan_attempt_age_s: float | None = Field(..., description="Alias of `plan_age_s`.")
    last_plan_success_utc: str | None = Field(..., description="ISO-8601 UTC timestamp of last successful LP plan.")
    in_startup_grace: bool = Field(..., description="True during the initial 120-second startup grace period.")
    modbus_drift_circuit_open: bool = Field(..., description="True when the EEPROM drift circuit breaker is OPEN.")


class BatteryStatusModel(BaseModel):
    type: str | None = Field(default=None, description="Configured battery adapter type (e.g. `marstek_venus_e3`, `simulator`).")
    configured: bool | None = Field(default=None, description="True when a battery driver host/simulator is configured.")
    simulated: bool | None = Field(default=None, description="True when running with the in-memory virtual simulator battery.")
    min_soc_pct: float | None = Field(default=None, description="Configured minimum SoC reserve (%).")
    max_soc_pct: float | None = Field(default=None, description="Configured maximum SoC ceiling (%).")
    usable_capacity_kwh: float | None = Field(default=None, description="Configured AC-dischargeable capacity across [min_soc_pct, max_soc_pct] (kWh).")
    max_charge_w: int | None = Field(default=None, description="Configured maximum battery charge power (W).")
    max_discharge_w: int | None = Field(default=None, description="Configured maximum battery discharge power (W).")
    charge_low_tier_w: int | None = Field(default=None, description="Efficient low-tier charge power ceiling (W).")
    charge_high_tier_rte_penalty: float | None = Field(default=None, description="Extra RTE loss above charge_low_tier_w (0.0 = single-tier).")
    discharge_low_tier_w: int | None = Field(default=None, description="Efficient low-tier discharge power ceiling (W).")
    discharge_high_tier_rte_penalty: float | None = Field(default=None, description="Extra RTE loss above discharge_low_tier_w (0.0 = single-tier).")
    soc_pct: float | None = Field(default=None, description="Glitch-filtered battery State of Charge (%).")
    soc_raw_pct: float | None = Field(default=None, description="Raw battery SoC (%).")
    ac_power_w: int | None = Field(default=None, description="Inverter AC power in Watts (+ charging / - discharging).")
    voltage_v: float | None = Field(default=None, description="Battery DC voltage (V).")
    total_charge_kwh: float | None = Field(default=None, description="Cumulative charged energy counter (kWh).")
    total_discharge_kwh: float | None = Field(default=None, description="Cumulative discharged energy counter (kWh).")
    last_poll_utc: str | None = Field(default=None, description="ISO-8601 UTC timestamp of last battery reading.")
    age_s: float | None = Field(default=None, description="Seconds since last battery poll.")
    modbus_uptime_pct: float | None = Field(default=None, description="Battery poll uptime percentage since last daily reset.")
    circuit_breaker_open: bool | None = Field(default=None, description="True if battery drift circuit breaker is OPEN.")


class CalibrationStatusModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    base_load_w: float = Field(..., description="Night-block household base load (W).")
    load_profile_w: dict[str, float] = Field(..., description="Calibrated 5-block daily household load profile (W, recency-weighted P25/P50/P75 trimean).")
    load_profile_quantiles: dict[str, dict[str, float]] = Field(default_factory=dict, description="Recency-weighted P25/P50/P75 load quantiles per daily block (W).")
    block_defaults_w: dict[str, float] = Field(default_factory=dict, description="Configured default Watt values per daily block.")
    block_bounds_w: dict[str, list[float]] = Field(default_factory=dict, description="Configured [min_w, max_w] clamp bounds per daily block.")
    block_hours: dict[str, list[int]] = Field(default_factory=dict, description="Configured [start_hour, end_hour] local hours per daily block.")
    calibrated_blocks: list[str] = Field(default_factory=list, description="Block names that have completed calibration from live telemetry.")
    accuracy: dict[str, Any] = Field(default_factory=dict, description="24h and 7d predicted-vs-actual household load accuracy summary.")
    pv_factor: float = Field(..., description="Physical solar yield calibration factor vs. Open-Meteo GTI.")
    measured_rte: float | None = Field(default=None, description="Measured round-trip efficiency fraction (0.74–0.86).")
    measured_rte_pct: float = Field(..., description="Measured round-trip efficiency percentage (74.0–86.0).")
    last_full_balance_at: str | None = Field(default=None, description="ISO-8601 UTC timestamp of last 100% LFP cell balance.")
    days_since_balance: float | None = Field(default=None, description="Elapsed days since last completed 100% balance.")


class LiveResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    timestamp_utc: str = Field(..., description="ISO-8601 UTC timestamp of this live snapshot.")
    timezone: str = Field(..., description="Configured IANA local timezone.")
    dry_run: bool = Field(..., description="True when running in Shadow Mode.")
    webhook_secret_configured: bool = Field(..., description="True when WEBHOOK_SECRET is set (required before DRY_RUN=false).")
    active_mode: str = Field(..., description="Current effective battery mode.")
    block_pv_charge: bool = Field(default=False, description="True when HOLD is blocking PV absorption (RAM Standby) to export solar at a better price.")
    pv_charging: bool = Field(default=False, description="True when the battery is currently charging from solar PV surplus (> 25 W).")
    pv_charge_w: float = Field(default=0.0, description="Estimated battery charging power coming from solar PV surplus (W).")
    marginal_energy_value_eur_kwh: float | None = Field(default=None, description="LP shadow price (lambda_0) of 1 kWh AC-out stored in the battery right now (€/kWh).")
    curtail_pv_recommended: bool = Field(default=False, description="True when export price is negative and battery is full or grid export exceeds 100 W.")
    ev_charging: bool = Field(..., description="True while EV_PAUSE is active.")
    ev_power_w: float = Field(..., description="Last reported EV charging power (W).")
    home_state: str = Field(default="home", description="Active occupancy state (`home` or `away`).")
    home_state_until_utc: str | None = Field(default=None, description="ISO-8601 UTC expiry of `away` state, or null.")
    override_active: bool = Field(..., description="True while a non-expired manual override is active.")
    override: OverrideSummary | None = Field(..., description="Active manual override details, or null.")
    circuit_breaker_open: bool = Field(..., description="True when battery drift circuit breaker is OPEN.")
    alarms: AlarmsStatusModel = Field(..., description="Structured operational alarm flags.")
    p1: dict[str, Any] | None = Field(..., description="Fresh 1-second smart-meter snapshot (or cached fallback).")
    simulated_grid_w: float | None = Field(default=None, description="Effective net grid power (W) including the simulated battery (only when `battery.simulated=true`).")
    latest_pv_w: float | None = Field(default=None, description="Latest live solar power pushed via POST /api/pv (W), or null if stale/absent.")
    pv: dict[str, Any] | None = Field(default=None, description="Solar PV summary (live power, current forecast, today/tomorrow kWh totals, pv_factor).")
    home_net_load_w: float | None = Field(default=None, description="Derived net home load (W).")
    home_load_includes_pv: bool = Field(..., description="True when `latest_pv_w` is included in `home_net_load_w`.")
    battery: BatteryStatusModel = Field(..., description="RAM-cached battery telemetry (zero extra Modbus polls).")


class AlarmsStatusModel(BaseModel):
    any_active: bool = Field(..., description="True if any operational alarm is currently active.")
    battery_unreachable: bool = Field(..., description="True when the battery driver has been unreachable past its outage threshold.")
    circuit_breaker_open: bool = Field(..., description="True when the battery drift circuit breaker is OPEN (60m EEPROM pause).")
    meter_stale: bool = Field(..., description="True when smart-meter telemetry has been stale past the alert threshold.")
    epex_fallback: bool = Field(..., description="True when the price cache is exhausted and the planner is in safe fallback mode.")
    planner_error: bool = Field(..., description="True when the last LP optimization raised an error and fell back safely.")


class TodaySummaryModel(BaseModel):
    charged_kwh: float = Field(..., description="Battery AC energy charged today (kWh).")
    discharged_kwh: float = Field(..., description="Battery AC energy discharged today (kWh).")
    pv_kwh: float = Field(..., description="Measured solar PV generation today (kWh).")
    grid_import_kwh: float = Field(..., description="Net grid import today (kWh).")
    grid_export_kwh: float = Field(..., description="Net grid export today (kWh).")
    savings_eur: float = Field(..., description="Estimated gross bill savings today (€).")


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    dry_run: bool = Field(..., description="True when running in Shadow Mode (zero Modbus writes).")
    webhook_secret_configured: bool = Field(..., description="True when WEBHOOK_SECRET is set (required before DRY_RUN=false).")
    active_mode: str = Field(..., description="Current effective battery mode.")
    block_pv_charge: bool = Field(default=False, description="True when HOLD is blocking PV absorption (RAM Standby) to export solar at a better price.")
    ev_charging: bool = Field(..., description="True while EV charging / EV_PAUSE is active.")
    ev_power_w: float = Field(..., description="Last reported EV charging power (W).")
    home_state: str = Field(default="home", description="Active occupancy state (`home` or `away`).")
    home_state_until_utc: str | None = Field(default=None, description="ISO-8601 UTC expiry of `away` state, or null.")
    override_active: bool = Field(..., description="True while a non-expired manual override is active.")
    override: OverrideSummary | None = Field(..., description="Active manual override details, or null.")
    circuit_breaker_open: bool = Field(..., description="True when Modbus drift circuit breaker is OPEN.")
    days_since_balance: float | None = Field(..., description="Days since last 100% LFP cell balance.")
    alarms: AlarmsStatusModel = Field(..., description="Structured operational alarm flags for external monitoring and smart-home hubs.")
    battery: BatteryStatusModel = Field(..., description="Latest Marstek Venus E 3.0 Modbus telemetry.")
    p1: dict[str, Any] | None = Field(..., description="Latest P1-Bridge smart-meter snapshot.")
    pv: dict[str, Any] | None = Field(default=None, description="Solar PV summary (live power, forecast, today/tomorrow kWh totals).")
    today: TodaySummaryModel = Field(..., description="Cumulative energy & savings totals for today (local 00:00–24:00).")
    marginal_energy_value_eur_kwh: float | None = Field(default=None, description="LP shadow price (lambda_0) of 1 kWh AC-out stored in the battery right now (€/kWh).")
    expected_solar_spill_today_kwh: float = Field(default=0.0, description="Remaining predicted PV surplus today that will not fit in the battery (kWh).")
    curtail_pv_recommended: bool = Field(default=False, description="True when export price is negative and battery is full or grid export exceeds 100 W.")
    calibration: CalibrationStatusModel = Field(..., description="Active self-calibration snapshot.")
    savings_today_eur: float = Field(..., description="Estimated gross bill savings today (€).")
    tomorrow_prices_available: bool = Field(..., description="True once tomorrow's 96 EPEX quarters are loaded.")
    timezone: str = Field(..., description="Configured IANA local timezone (e.g. `Europe/Amsterdam`).")


class PlannedSlotModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    start_utc: str = Field(..., description="Quarter start timestamp (ISO-8601 UTC).")
    end_utc: str = Field(..., description="Quarter end timestamp (ISO-8601 UTC).")
    mode: str = Field(..., description="Planned mode (`CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`, `EV_PAUSE`).")
    target_charge_w: int = Field(..., description="Planned grid charge setpoint in Watts (0 if not charging).")
    target_discharge_w: int = Field(default=0, description="Planned force-discharge setpoint in Watts for `EXPORT` (0 otherwise).")
    target_soc_pct: float = Field(..., description="Hardware crash-safety target SoC (`42011`) for `CHARGE` blocks.")
    expected_soc_pct: float = Field(..., description="Expected SoC (%) at the end of this quarter.")
    price_spot_eur: float = Field(..., description="Bare EPEX spot price (€/kWh).")
    price_buy_eur: float = Field(..., description="All-in import price (€/kWh).")
    price_sell_eur: float = Field(..., description="Export tariff (€/kWh, allows negative).")
    pv_pred_w: float = Field(..., description="Calibrated expected PV generation (W).")
    base_load_w: float = Field(..., description="Expected household load from the active daily block (W).")
    charge_grid_kwh: float = Field(..., description="Planned AC energy charged from grid (kWh).")
    charge_pv_kwh: float = Field(..., description="Planned AC energy charged from PV surplus (kWh).")
    discharge_kwh: float = Field(..., description="Planned AC energy discharged to cover house load (kWh).")
    export_kwh: float = Field(default=0.0, description="Planned AC energy force-discharged to grid for trading (kWh).")
    block_pv_charge: bool = Field(default=False, description="True when HOLD blocks PV absorption via RAM Standby to export solar now and save headroom.")
    marginal_energy_value_eur_kwh: float | None = Field(default=None, description="LP shadow price (lambda_t) of 1 kWh AC-out stored in the battery at this quarter (€/kWh).")
    is_predicted: bool = Field(default=False, description="True when this quarter's price comes from an ML forecast tail (e.g. EpexPredictor) rather than official EPEX Day-Ahead.")
    reason: str = Field(..., description="Human-readable explanation shown in the `/schedule` dashboard.")


class ScheduleResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    generated_at: str | None = Field(default=None, description="Plan generation timestamp (ISO-8601 UTC).")
    current_soc_pct: float | None = Field(default=None, description="Battery SoC (%) used as initial LP state.")
    horizon_quarters: int | None = Field(default=None, description="Number of 15-minute quarters planned (up to 672).")
    predicted_quarters: int = Field(default=0, description="Number of tail quarters sourced from an ML price forecast.")
    tomorrow_available: bool | None = Field(default=None, description="True if tomorrow's EPEX prices were included.")
    terminal_value_eur_kwh: float | None = Field(default=None, description="Conservative terminal energy value `v_end` (€/kWh).")
    marginal_energy_value_eur_kwh: float | None = Field(default=None, description="LP shadow price (lambda_0) of 1 kWh AC-out stored in the battery right now (€/kWh).")
    expected_solar_spill_today_kwh: float | None = Field(default=None, description="Remaining predicted PV surplus today that will not fit in the battery (kWh).")
    balancing_active: bool | None = Field(default=None, description="True when 7–14 day 100% LFP balancing is active.")
    slots: list[PlannedSlotModel] = Field(default_factory=list, description="Chronological list of planned 15-minute slots.")
    dry_run: bool = Field(..., description="True when running in Shadow Mode.")
    webhook_secret_configured: bool = Field(..., description="True when WEBHOOK_SECRET is set (required before DRY_RUN=false).")
    active_mode: str = Field(..., description="Current effective battery mode.")
    block_pv_charge: bool = Field(default=False, description="True when HOLD is blocking PV absorption (RAM Standby) to export solar at a better price.")
    pv_charging: bool = Field(default=False, description="True when the battery is currently charging from solar PV surplus (> 25 W).")
    pv_charge_w: float = Field(default=0.0, description="Estimated battery charging power coming from solar PV surplus (W).")
    curtail_pv_recommended: bool = Field(default=False, description="True when export price is negative and battery is full or grid export exceeds 100 W.")
    timezone: str = Field(..., description="Configured local timezone.")
    ev_charging: bool = Field(..., description="True while EV charging is active.")
    home_state: Literal["home", "away"] = Field(default="home", description="Active household occupancy state.")
    home_state_until_utc: str | None = Field(default=None, description="ISO-8601 UTC expiry of temporary `away` state, or null.")
    override_active: bool = Field(..., description="True while a manual override is active.")
    override: OverrideSummary | None = Field(..., description="Active manual override, or null.")
    circuit_breaker_open: bool = Field(..., description="True when Modbus drift circuit breaker is OPEN.")
    load_profile_w: dict[str, float] = Field(..., description="Calibrated 5-block load profile (W).")
    days_since_balance: float | None = Field(..., description="Days elapsed since last 100% LFP cell balance.")
    battery: dict[str, Any] = Field(..., description="Compact live battery telemetry (`soc_pct`, `ac_power_w`).")
    pv: dict[str, Any] | None = Field(default=None, description="Solar PV summary (live power, forecast, today/tomorrow kWh totals).")
    calibration: dict[str, Any] = Field(..., description="Compact calibration summary for the dashboard widget.")
    savings_today_eur: float = Field(..., description="Estimated gross bill savings today (€).")


class LogItemModel(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "source": "memory",
                    "first_seen_utc": "2027-01-15T12:00:05Z",
                    "last_seen_utc": "2027-01-15T12:03:05Z",
                    "count": 3,
                    "level": "WARNING",
                    "component": "modbus",
                    "event": None,
                    "message": "Modbus read-back mismatch on register 44003",
                    "traceback": None,
                }
            ]
        }
    )

    source: Literal["memory", "db"] = Field(..., description="Origin of this log item (`memory` ring buffer or `db` SQLite `event_log`).")
    first_seen_utc: str = Field(..., description="ISO-8601 UTC timestamp when this deduplicated event was first observed.")
    last_seen_utc: str = Field(..., description="ISO-8601 UTC timestamp when this event was most recently observed.")
    count: int = Field(..., ge=1, description="Number of occurrences merged within the 5-minute deduplication window.")
    level: Literal["INFO", "WARNING", "ERROR", "CRITICAL"] = Field(..., description="Log severity level.")
    component: str = Field(..., description="Short component/logger name (e.g. `modbus`, `planner`, `scheduler`, `api`).")
    event: str | None = Field(default=None, description="Optional fixed milestone event name (e.g. `mode_change`, `ev_pause`).")
    message: str = Field(..., description="Secret-sanitized log message.")
    traceback: str | None = Field(default=None, description="Compact sanitized traceback (at most the last 15 lines, no locals).")


class LogsResponse(BaseModel):
    source: Literal["all", "memory", "db", "docker"] = Field(..., description="Requested log source.")
    count: int = Field(..., ge=0, description="Number of log items returned.")
    items: list[LogItemModel] = Field(default_factory=list, description="Matching log items sorted newest first (`last_seen_utc DESC`).")
    note: str | None = Field(
        default=None,
        description="Optional operational note (populated for `source=docker` with host CLI instructions).",
    )


def _sanitize_json_value(obj: Any) -> Any:
    """Replace non-finite floats (NaN/Inf) and exceptions so 422 JSON serialization never crashes."""
    if isinstance(obj, float):
        return str(obj) if not math.isfinite(obj) else obj
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, BaseException):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return obj


def create_app(
    engine: VenusPilotEngine,
    *,
    manage_lifecycle: bool = True,
) -> FastAPI:
    """Build the VenusPilot FastAPI application bound to `engine`."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if manage_lifecycle:
            await engine.start()
        try:
            yield
        finally:
            if manage_lifecycle:
                await engine.stop()

    app = FastAPI(
        title="VenusPilot API",
        version=__version__,
        description=_API_DESCRIPTION,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        openapi_tags=_OPENAPI_TAGS,
        lifespan=lifespan,
    )
    schedule_html = (_STATIC_DIR / "schedule.html").read_text(encoding="utf-8")
    live_html = (_STATIC_DIR / "live.html").read_text(encoding="utf-8")

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": _sanitize_json_value(exc.errors())})

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled API exception on %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

    async def verify_secret(
        x_api_key: str | None = Security(_api_key_header),
    ) -> None:
        secret = engine.settings.api.webhook_secret
        if not secret:
            if not engine.settings.modbus.dry_run:
                raise HTTPException(
                    status_code=503,
                    detail="WEBHOOK_SECRET must be configured in live mode (DRY_RUN=false)",
                )
            return
        if not x_api_key or not hmac.compare_digest(
            x_api_key.encode("utf-8"), secret.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")

    @app.get(
        "/health",
        tags=["Monitoring"],
        summary="Process and scheduler loop liveness check",
        description=(
            "Returns HTTP `200` while all background scheduler tasks are alive and recent poll/plan "
            "attempts are within staleness bounds (or within the 120s startup grace period). "
            "Returns HTTP `503` if a loop stalls or exits unexpectedly."
        ),
        response_model=HealthResponse,
        responses={
            200: {"description": "Engine loops are healthy", "model": HealthResponse},
            503: {"description": "One or more background tasks stalled or exited", "model": HealthResponse},
        },
    )
    async def health() -> JSONResponse:
        healthy, payload = engine.health_check()
        return JSONResponse(status_code=200 if healthy else 503, content=payload)

    @app.get(
        "/api/live",
        tags=["Monitoring"],
        summary="Real-time 1-second grid meter, derived home load, and cached battery snapshot",
        description=(
            "Fast LAN polling endpoint backing the `/live` dashboard. Reads fresh 1-second P1 meter data "
            "(1.0 s timeout with silent cache fallback) and combines it with RAM-cached battery telemetry "
            "without performing any extra Modbus TCP polls."
        ),
        response_model=LiveResponse,
    )
    async def api_live() -> dict[str, Any]:
        return await engine.live_dict()

    @app.get(
        "/api/status",
        tags=["Monitoring"],
        summary="Live battery, P1, calibration, and savings status",
        description=(
            "Returns the current battery mode, EV state, active manual override, Modbus drift circuit "
            "breaker status, live Marstek telemetry, P1-Bridge reading, 5-block calibration profile, "
            "and estimated gross bill savings for today."
        ),
        response_model=StatusResponse,
    )
    async def api_status() -> dict[str, Any]:
        return await asyncio.to_thread(engine.status_dict)

    @app.get(
        "/api/schedule",
        tags=["Monitoring"],
        summary="Current 36-hour LP schedule and dashboard status",
        description=(
            "Single-request JSON payload backing the `/schedule` widget, containing all planned "
            "15-minute quarters (`slots`), EPEX prices, expected SoC curve, reasons, and status flags."
        ),
        response_model=ScheduleResponse,
    )
    async def api_schedule() -> dict[str, Any]:
        return await asyncio.to_thread(engine.schedule_dict)

    @app.get(
        "/api/logs",
        tags=["Logs"],
        summary="Query bounded in-memory and persistent SQLite logs",
        description=(
            "Read-only log query endpoint authenticated with `X-API-Key`. Combines the in-memory "
            "500-item ring buffer (`memory`) and the bounded persistent SQLite `event_log` table "
            "(`db`, max 1,000 rows / 30 days) with 5-minute deduplication and automatic secret masking. "
            "For `source=docker`, returns host CLI instructions without accessing the Docker socket."
        ),
        response_model=LogsResponse,
        dependencies=[Depends(verify_secret)],
        responses={
            401: {"description": "Missing or invalid X-API-Key header", "model": ErrorDetailResponse},
            422: {"description": "Invalid query parameters", "model": ErrorDetailResponse},
            503: {"description": "WEBHOOK_SECRET is empty in live mode (fail-closed)", "model": ErrorDetailResponse},
        },
    )
    async def api_logs(
        source: Literal["all", "memory", "db", "docker"] = Query(
            default="all",
            description="Log source to query: `all` (merged, deduplicated), `memory`, `db`, or `docker` (host instructions only).",
        ),
        level: Literal["INFO", "WARNING", "ERROR", "CRITICAL"] = Query(
            default="WARNING",
            description="Minimum severity level to return (`INFO`, `WARNING`, `ERROR`, `CRITICAL`).",
        ),
        component: str | None = Query(
            default=None,
            description="Optional component/logger filter (e.g. `modbus`, `planner`, `scheduler`, `api`).",
            examples=["modbus"],
        ),
        limit: int = Query(
            default=100,
            ge=1,
            description="Maximum number of log items to return (hard cap: 500; larger values are clamped).",
            examples=[100],
        ),
    ) -> dict[str, Any]:
        effective_limit = min(limit, RING_BUFFER_MAXLEN)

        if source == "docker":
            return {
                "source": "docker",
                "count": 0,
                "items": [],
                "note": (
                    "Docker stdout/stderr logs are not read via the Docker socket for security reasons. "
                    "Inspect rotated container logs on the Docker host with: "
                    "docker compose logs --tail=200 venuspilot p1-bridge astrameter"
                ),
            }

        memory_items: list[dict[str, Any]] = []
        db_items: list[dict[str, Any]] = []

        if source in ("all", "memory"):
            memory_items = engine.log_handler.query(
                min_level=level,
                component=component,
                limit=effective_limit,
            )

        if source in ("all", "db"):
            await asyncio.to_thread(engine.log_handler.flush, 0.5)
            db_items = await asyncio.to_thread(
                engine.storage.get_event_logs,
                min_level=level,
                component=component,
                limit=effective_limit,
            )

        if source == "memory":
            items = memory_items
        elif source == "db":
            items = db_items
        else:
            items = merge_and_deduplicate_logs(memory_items, db_items, limit=effective_limit)

        return {
            "source": source,
            "count": len(items),
            "items": items,
            "note": None,
        }

    @app.post(
        "/api/ev",
        tags=["Control"],
        summary="Notify EV charging start or stop",
        description=(
            "Called by an external hub or script when the EV charger starts or stops. `charging: true` immediately (< 1 s) "
            "switches to `EV_PAUSE`; `charging: false` schedules a persisted release debounce (default 45 s)."
        ),
        response_model=EvWebhookResponse,
        dependencies=[Depends(verify_secret)],
        responses={
            401: {"description": "Missing or invalid X-API-Key header", "model": ErrorDetailResponse},
            422: {"description": "Invalid payload (e.g. NaN power_w)", "model": ErrorDetailResponse},
            503: {"description": "WEBHOOK_SECRET is empty in live mode (fail-closed)", "model": ErrorDetailResponse},
        },
    )
    async def api_ev(payload: EvWebhookPayload) -> dict[str, Any]:
        return await engine.handle_ev_event(
            charging=payload.charging,
            power_w=payload.power_w,
        )

    @app.post(
        "/api/state",
        tags=["Control"],
        summary="Set home/away occupancy state (vacation mode)",
        description=(
            "Sets the occupancy state to `home` or `away`. While `away`, the planner uses the `night` "
            "standby load across all hours and excludes `away` quarters from normal load-profile calibration. "
            "Pass optional `ttl_hours` so `away` automatically expires back to `home` if a return webhook is missed."
        ),
        response_model=HomeStateResponse,
        dependencies=[Depends(verify_secret)],
        responses={
            401: {"description": "Missing or invalid X-API-Key header", "model": ErrorDetailResponse},
            422: {"description": "Invalid state or ttl_hours", "model": ErrorDetailResponse},
            503: {"description": "WEBHOOK_SECRET is empty in live mode (fail-closed)", "model": ErrorDetailResponse},
        },
    )
    async def api_state(payload: HomeStatePayload) -> dict[str, Any]:
        return await engine.handle_home_state(
            state=payload.state,
            ttl_hours=payload.ttl_hours,
        )

    @app.post(
        "/api/pv",
        tags=["Control"],
        summary="Push live solar generation power or backfill 15m PV history",
        description=(
            "Optional solar telemetry input for `pv_factor` and daytime load-profile calibration without "
            "built-in smart-home integrations. Accepts live `power_w` (fresh for 120 s) and/or 15-minute "
            "`slots` to backfill into SQLite without overwriting existing live data."
        ),
        response_model=PvPushResponse,
        dependencies=[Depends(verify_secret)],
        responses={
            401: {"description": "Missing or invalid X-API-Key header", "model": ErrorDetailResponse},
            422: {"description": "Invalid payload (e.g. negative or NaN power_w)", "model": ErrorDetailResponse},
            503: {"description": "WEBHOOK_SECRET is empty in live mode (fail-closed)", "model": ErrorDetailResponse},
        },
    )
    async def api_pv(payload: PvPushPayload) -> dict[str, Any]:
        parsed_slots: list[tuple[datetime, float]] | None = None
        if payload.slots:
            parsed_slots = [
                (
                    (
                        s.start_utc.replace(tzinfo=timezone.utc)
                        if s.start_utc.tzinfo is None
                        else s.start_utc.astimezone(timezone.utc)
                    ),
                    float(s.avg_w),
                )
                for s in payload.slots
            ]
        return await engine.handle_pv_push(
            power_w=payload.power_w,
            slots=parsed_slots,
        )

    @app.post(
        "/api/override",
        tags=["Control"],
        summary="Set or clear a temporary manual battery mode override",
        description=(
            "Temporarily overrides the LP planner to `CHARGE`, `HOLD`, `DISCHARGE`, or `EXPORT`, or clears "
            "the override with `AUTO`. Resets the Modbus drift circuit breaker. Rejects `EV_PAUSE` "
            "and `CHARGE`/`EXPORT` with 0 W (`422`), and rejects `CHARGE` (when `ev_block_grid_charging=true`) "
            "or `DISCHARGE`/`EXPORT` during active EV charging (`409` unless `force=true`)."
        ),
        response_model=OverrideResponse,
        dependencies=[Depends(verify_secret)],
        responses={
            400: {"description": "Invalid override request", "model": ErrorDetailResponse},
            401: {"description": "Missing or invalid X-API-Key header", "model": ErrorDetailResponse},
            409: {"description": "Fuse protection conflict (`CHARGE` blocked during active EV charging)", "model": ErrorDetailResponse},
            422: {"description": "Validation error (e.g. `EV_PAUSE` or `CHARGE` at 0 W)", "model": ErrorDetailResponse},
            503: {"description": "WEBHOOK_SECRET is empty in live mode (fail-closed)", "model": ErrorDetailResponse},
        },
    )
    async def api_override(payload: OverridePayload) -> dict[str, Any]:
        try:
            return await engine.set_override(
                mode=payload.mode,
                duration_minutes=payload.duration_minutes,
                charge_power_w=payload.charge_power_w,
                discharge_power_w=payload.discharge_power_w,
                target_soc_pct=payload.target_soc_pct,
                force=payload.force,
            )
        except OverrideConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get(
        "/live",
        tags=["Dashboard"],
        summary="Real-time energy flow, 10-minute rolling chart, and calibration dashboard",
        description="Lightweight, zero-CDN HTML/SVG live dashboard page (polls `/api/live` every 1.5 s, auto-pauses in background tabs).",
        response_class=HTMLResponse,
    )
    async def live_dashboard() -> HTMLResponse:
        return HTMLResponse(content=live_html)

    @app.get(
        "/schedule",
        tags=["Dashboard"],
        summary="Interactive 36-hour schedule HTML/SVG widget",
        description="Lightweight, zero-CDN HTML/SVG schedule dashboard page.",
        response_class=HTMLResponse,
    )
    async def schedule_widget() -> HTMLResponse:
        return HTMLResponse(content=schedule_html)

    return app
