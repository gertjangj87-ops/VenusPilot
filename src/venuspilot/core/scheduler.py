"""Async runtime orchestrator for VenusPilot.

Coordinates:
- 30s battery + smart-meter polling & 15-min bucket aggregation
- :00/:15/:30/:45 + 3s strategic LP planning & battery mode switching
- Immediate EV_PAUSE on `charging: true`, debounced release (30-60s) on `charging: false`
- Live PV push & optional 15m backfill via `POST /api/pv`
- 03:15 local daily calibration + summary & 03:20 WAL-safe SQLite backup
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import signal
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from venuspilot.adapters.batteries.base import BatteryDriver
from venuspilot.adapters.meters.base import MeterProvider
from venuspilot.adapters.prices.base import PriceProvider
from venuspilot.adapters.prices.tariffs import is_daylight_utc
from venuspilot.adapters.registry import (
    create_battery_driver,
    create_meter_provider,
    create_price_provider,
    create_solar_provider,
)
from venuspilot.adapters.solar.base import SolarProvider
from venuspilot.core.calibration import (
    build_daily_summary,
    calibrate_load_profile_w,
    calibrate_measured_rte,
    calibrate_pv_factor_for_day,
    calibrate_pv_multiplane,
    calibrate_standby_loss_w,
    calibrate_usable_capacity_kwh,
    compute_savings_eur,
    count_idle_hours_in_range,
    record_bms_drift,
)
from venuspilot.core.config import Settings
from venuspilot.core.logging_utils import (
    RingBufferLogHandler,
    attach_ring_buffer_handler,
    detach_ring_buffer_handler,
)
from venuspilot.core.models import (
    BatteryMode,
    BatteryTelemetry,
    CalibrationSnapshot,
    PlanResult,
    PriceSlot,
    PvForecastSlot,
)
from venuspilot.core.planner import (
    _dedup_finite_reference_slots,
    _normalize_contiguous_slots,
    build_plan,
)
from venuspilot.core.safety import ModeCommand
from venuspilot.core.storage import Storage, _parse_iso

logger = logging.getLogger("venuspilot.scheduler")


def floor_quarter(dt: datetime) -> datetime:
    utc = dt.astimezone(timezone.utc)
    return utc.replace(minute=(utc.minute // 15) * 15, second=0, microsecond=0)


def format_plan_snapshot(plan: PlanResult, tz: ZoneInfo, *, max_slots: int = 8) -> str:
    """Compact human-readable plan snapshot for horizon-jump Shadow Mode diagnostics."""
    n_charge = sum(1 for s in plan.slots if s.mode == BatteryMode.CHARGE)
    n_discharge = sum(1 for s in plan.slots if s.mode == BatteryMode.DISCHARGE)
    n_export = sum(1 for s in plan.slots if s.mode == BatteryMode.EXPORT)
    n_hold = sum(1 for s in plan.slots if s.mode == BatteryMode.HOLD)
    n_ev = sum(1 for s in plan.slots if s.mode == BatteryMode.EV_PAUSE)
    head_lines = [
        f"    {s.start_utc.astimezone(tz).strftime('%H:%M')} "
        f"{s.mode.value:<9} (€{s.price_buy_eur:.3f}) — {s.reason}"
        for s in plan.slots[:max_slots]
    ]
    header = (
        f"horizon={plan.horizon_quarters}q, tomorrow={plan.tomorrow_available}, "
        f"v_end=€{plan.terminal_value_eur_kwh:.3f}/kWh, "
        f"counts(CHARGE={n_charge}, DISCHARGE={n_discharge}, EXPORT={n_export}, HOLD={n_hold}, EV={n_ev})"
    )
    return header + ("\n" + "\n".join(head_lines) if head_lines else "")


def extract_net_meter_kwh(p1_data: dict[str, Any] | None) -> float | None:
    """Compute cumulative net meter energy `(1.8.1 + 1.8.2 - 2.8.1 - 2.8.2)` in kWh."""
    if not isinstance(p1_data, dict):
        return None
    keys = ("import_t1_kwh", "import_t2_kwh", "export_t1_kwh", "export_t2_kwh")
    vals: list[float] = []
    for k in keys:
        v = p1_data.get(k)
        if v is None:
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f) or f < 0.0:
            return None
        vals.append(f)
    return (vals[0] + vals[1]) - (vals[2] + vals[3])


def compute_grid_avg_w_from_counters(
    start_net_kwh: float | None,
    end_net_kwh: float | None,
    fallback_samples: list[float],
    *,
    elapsed_s: float = 900.0,
    max_elapsed_s: float = 960.0,
    max_delta_kwh: float = 10.0,
) -> float | None:
    """Compute exact quarter-hour average grid power (W) from DSMR kWh counter delta.

    Uses `delta_kwh * 3_600_000 / elapsed_s` ONLY when counters span a valid quarter
    (`720 <= elapsed_s <= 960`) and `|delta_kwh| <= max_delta_kwh`; otherwise falls back cleanly to 30s samples.
    """
    if (
        start_net_kwh is not None
        and end_net_kwh is not None
        and 720.0 <= elapsed_s <= max_elapsed_s
    ):
        delta_kwh = end_net_kwh - start_net_kwh
        if abs(delta_kwh) <= max_delta_kwh:
            return round(delta_kwh * 3_600_000.0 / elapsed_s, 1)
        logger.warning(
            "Implausible DSMR counter delta (%.3f kWh); falling back to 30s sample average",
            delta_kwh,
        )
    return round(sum(fallback_samples) / len(fallback_samples), 1) if fallback_samples else None


@dataclass
class QuarterAccumulator:
    """Accumulates 30s samples and DSMR kWh counter boundaries within the current 15m slot."""

    slot_start: datetime
    grid_samples: list[float] = field(default_factory=list)
    pv_samples: list[float] = field(default_factory=list)
    batt_ac_samples: list[float] = field(default_factory=list)
    start_net_meter_kwh: float | None = None
    start_meter_ts: datetime | None = None
    start_meter_mono: float | None = None
    end_net_meter_kwh: float | None = None
    end_meter_ts: datetime | None = None
    end_meter_mono: float | None = None
    soc_start: float | None = None
    soc_end: float | None = None
    chg_kwh_counter: float | None = None
    dis_kwh_counter: float | None = None
    ev_seen: bool = False
    away_seen: bool = False
    modbus_writes: int = 0
    modbus_eeprom_writes: int = 0
    modbus_shadow_writes: int = 0
    modbus_errors: int = 0

    def add(
        self,
        *,
        grid_w: float | None,
        pv_w: float | None,
        batt_ac_w: float | None,
        soc_pct: float | None,
        chg_kwh: float | None,
        dis_kwh: float | None,
        ev_charging: bool,
        home_state: str = "home",
        net_meter_kwh: float | None = None,
        sample_ts: datetime | None = None,
        sample_mono: float | None = None,
    ) -> None:
        if grid_w is not None:
            self.grid_samples.append(grid_w)
        if net_meter_kwh is not None:
            ts = sample_ts or datetime.now(timezone.utc)
            if self.start_net_meter_kwh is None:
                self.start_net_meter_kwh = net_meter_kwh
                self.start_meter_ts = ts
                self.start_meter_mono = sample_mono
            self.end_net_meter_kwh = net_meter_kwh
            self.end_meter_ts = ts
            self.end_meter_mono = sample_mono
        if pv_w is not None:
            self.pv_samples.append(pv_w)
        if batt_ac_w is not None:
            self.batt_ac_samples.append(batt_ac_w)
        if soc_pct is not None:
            if self.soc_start is None:
                self.soc_start = soc_pct
            self.soc_end = soc_pct
        if chg_kwh is not None:
            self.chg_kwh_counter = chg_kwh
        if dis_kwh is not None:
            self.dis_kwh_counter = dis_kwh
        if ev_charging:
            self.ev_seen = True
        if home_state == "away":
            self.away_seen = True

    @staticmethod
    def _avg(vals: list[float]) -> float | None:
        return round(sum(vals) / len(vals), 1) if vals else None

    def flush(
        self,
        storage: Storage,
        *,
        final: bool = False,
        closing_net_meter_kwh: float | None = None,
        closing_ts: datetime | None = None,
        closing_mono: float | None = None,
        max_plausible_power_w: float = 30000.0,
        poll_interval_s: float = 30.0,
    ) -> None:
        if (
            not self.grid_samples
            and not self.pv_samples
            and not self.batt_ac_samples
            and self.soc_end is None
            and self.start_net_meter_kwh is None
            and self.modbus_writes == 0
            and self.modbus_shadow_writes == 0
            and self.modbus_errors == 0
        ):
            return
        max_boundary_skew_s = max(90.0, 2.5 * float(poll_interval_s))
        if final:
            expected_end = self.slot_start + timedelta(minutes=15)
            use_closing = closing_net_meter_kwh is not None
            if use_closing and closing_ts is not None:
                # Outage guard: closing meter reading MUST lie within ±max_boundary_skew_s of quarter boundary!
                if abs((closing_ts - expected_end).total_seconds()) > max_boundary_skew_s:
                    logger.warning(
                        "Discarding post-outage closing meter reading for %s (closing_ts=%s >%.0fs from %s); "
                        "falling back to poll samples",
                        self.slot_start.isoformat(),
                        closing_ts.isoformat(),
                        max_boundary_skew_s,
                        expected_end.isoformat(),
                    )
                    use_closing = False

            end_kwh = closing_net_meter_kwh if use_closing else self.end_net_meter_kwh
            end_ts = closing_ts if use_closing else self.end_meter_ts
            end_mono = closing_mono if use_closing else self.end_meter_mono
            if end_mono is not None and self.start_meter_mono is not None:
                elapsed_s = end_mono - self.start_meter_mono
            elif end_ts is not None and self.start_meter_ts is not None:
                elapsed_s = (end_ts - self.start_meter_ts).total_seconds()
            else:
                elapsed_s = 0.0
            max_delta_kwh = max(10.0, (max_plausible_power_w * 0.25 / 1000.0) * 1.25)
            grid_avg_w = compute_grid_avg_w_from_counters(
                self.start_net_meter_kwh,
                end_kwh,
                self.grid_samples,
                elapsed_s=elapsed_s,
                max_elapsed_s=900.0 + max_boundary_skew_s,
                max_delta_kwh=max_delta_kwh,
            )
        else:
            grid_avg_w = self._avg(self.grid_samples)

        batt_ac_avg_w = self._avg(self.batt_ac_samples)
        expected_polls = max(2, int(round(900.0 / max(1.0, float(poll_interval_s)))))
        min_grid_samples = max(2, int(round(0.2 * expected_polls)))
        if (
            final
            and batt_ac_avg_w is not None
            and len(self.grid_samples) >= min_grid_samples
            and len(self.batt_ac_samples) < 0.5 * len(self.grid_samples)
        ):
            logger.warning(
                "Discarding partial-quarter batt_ac_avg_w for %s (%d/%d polls); prevents mismatch "
                "against full-quarter DSMR grid_avg_w",
                self.slot_start.isoformat(),
                len(self.batt_ac_samples),
                len(self.grid_samples),
            )
            batt_ac_avg_w = None

        storage.upsert_telemetry_15m(
            self.slot_start,
            grid_avg_w=grid_avg_w,
            pv_actual_w=self._avg(self.pv_samples),
            batt_ac_avg_w=batt_ac_avg_w,
            soc_start_pct=self.soc_start,
            soc_end_pct=self.soc_end,
            chg_kwh_counter=self.chg_kwh_counter,
            dis_kwh_counter=self.dis_kwh_counter,
            ev_charging=self.ev_seen,
            home_state="away" if self.away_seen else "home",
            modbus_writes=self.modbus_writes,
            modbus_eeprom_writes=self.modbus_eeprom_writes,
            modbus_shadow_writes=self.modbus_shadow_writes,
            modbus_errors=self.modbus_errors,
        )
        # Reset flushed Modbus deltas so subsequent flush() calls in the same quarter never double-count
        self.modbus_writes = 0
        self.modbus_eeprom_writes = 0
        self.modbus_shadow_writes = 0
        self.modbus_errors = 0


class OverrideConflictError(Exception):
    """Raised when a manual override conflicts with active EV charging safety interlocks."""


@dataclass
class ManualOverride:
    mode: BatteryMode
    until_utc: datetime
    charge_power_w: int = 0
    discharge_power_w: int = 0
    target_soc_pct: int = 100
    forced: bool = False


class VenusPilotEngine:
    """Core runtime state and background scheduler loops."""

    def __init__(
        self,
        settings: Settings,
        *,
        storage: Storage | None = None,
        battery: BatteryDriver | None = None,
        prices: PriceProvider | None = None,
        solar: SolarProvider | None = None,
        meter: MeterProvider | None = None,
        modbus: BatteryDriver | None = None,
        http_client: httpx.AsyncClient | None = None,
        log_handler: RingBufferLogHandler | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage or Storage(settings.storage.db_path)
        self.log_handler: RingBufferLogHandler = log_handler or RingBufferLogHandler()
        self.log_handler.register_secrets(settings.api.webhook_secret)
        self.log_handler.attach_storage(self.storage)
        attach_ring_buffer_handler(self.log_handler, logger_name="venuspilot")
        self._http = http_client or httpx.AsyncClient(timeout=settings.http_timeout_s)
        self._owns_http = http_client is None
        self.battery: BatteryDriver = battery or modbus or create_battery_driver(settings)
        self.prices: PriceProvider = prices or create_price_provider(settings)
        self.solar: SolarProvider = solar or create_solar_provider(settings)
        self.meter: MeterProvider = meter or create_meter_provider(settings)

        self.tz = ZoneInfo(settings.location.timezone)

        # Live runtime state (restore persisted active_mode across restarts so mid-block CHARGE isn't suppressed)
        self.latest_telemetry: BatteryTelemetry | None = None
        self.latest_p1: dict[str, Any] | None = None
        self.latest_plan: PlanResult | None = None
        persisted_mode_raw = self.storage.get_state_text("active_mode")
        restored_mode = BatteryMode.HOLD
        if persisted_mode_raw:
            cleaned_mode = persisted_mode_raw.removeprefix("SHADOW:").strip()
            try:
                restored_mode = BatteryMode(cleaned_mode)
            except ValueError:
                restored_mode = BatteryMode.HOLD
        self.active_mode: BatteryMode = restored_mode
        self.ev_charging: bool = bool(self.storage.get_state_num("ev_charging", 0.0))
        self.ev_charging_since: datetime | None = _parse_iso(
            self.storage.get_state_text("ev_charging_since")
        )
        self.ev_release_at_utc: datetime | None = _parse_iso(
            self.storage.get_state_text("ev_release_at_utc")
        )
        if self.ev_charging and self.ev_charging_since is None:
            now_init = datetime.now(timezone.utc)
            self.ev_charging_since = now_init
            self.storage.set_state(
                "ev_charging_since",
                value_text=now_init.strftime("%Y-%m-%dT%H:%M:%SZ"),
                now_utc=now_init,
            )
        self.ev_power_w: float = 0.0
        self.override: ManualOverride | None = None

        # Live PV push state (via POST /api/pv; staleness TTL from solar.live_pv_stale_after_s)
        self.latest_pv_w: float | None = None
        self.latest_pv_updated_at: datetime | None = None
        self._latest_pv_mono: float | None = None
        self._pv_stale_after_s: float = settings.solar.live_pv_stale_after_s

        # Structured operational alarm flags (exposed via GET /api/status)
        self._alarm_battery_unreachable: bool = False
        self._alarm_epex_fallback: bool = False
        self._alarm_planner_error: bool = False

        # Restore persisted 100%-balance timeout progress across restarts
        persisted_bal_s = self.storage.get_state_num("balance_high_soc_elapsed_s", 0.0)
        if persisted_bal_s > 0.0:
            self.battery.balance_monitor.restore_high_soc_elapsed_s(persisted_bal_s)
        self._persisted_balance_elapsed_s: float = persisted_bal_s
        self._persisted_active_mode_label: str | None = self.storage.get_state_text("active_mode")
        self._last_actual_mode_quarter: datetime | None = None

        # Restore persisted home/away state (with optional TTL expiry)
        raw_home_state = self.storage.get_state_text("home_state")
        self.home_state: str = "away" if raw_home_state == "away" else "home"
        self.home_state_until_utc: datetime | None = _parse_iso(
            self.storage.get_state_text("home_state_until_utc")
        )
        if self.home_state == "away" and self.home_state_until_utc is not None:
            if datetime.now(timezone.utc) >= self.home_state_until_utc:
                self.home_state = "home"
                self.home_state_until_utc = None

        # External data caches (keeps full calendar day slots for drift-free v_end & peaks)
        self._price_slots: list[PriceSlot] = []
        self._tomorrow_available: bool = False
        self._prices_fetched_at: datetime | None = None
        self._pv_forecast: dict[datetime, PvForecastSlot] = {}
        self._pv_fetched_at: datetime | None = None

        # Monotonic & wall-clock liveness timestamps & internal coordination
        self._started_at: datetime | None = None
        self._started_mono: float | None = None
        self.last_poll_attempt_at: datetime | None = None
        self.last_poll_success_at: datetime | None = None
        self.last_poll_at: datetime | None = None
        self._last_poll_attempt_mono: float | None = None
        self.last_plan_attempt_at: datetime | None = None
        self._last_plan_attempt_mono: float | None = None
        self.last_plan_at: datetime | None = None
        self._last_plan_at_mono: float | None = None
        self._unhealthy_since_mono: float | None = None
        self._watchdog_restart_after_s: float = max(
            float(settings.watchdog_restart_after_s),
            6.0 * float(settings.modbus.poll_interval_s),
        )
        self._fetch_lock = asyncio.Lock()
        self._plan_lock = asyncio.Lock()
        self._ev_release_task: asyncio.Task[None] | None = None
        self._forecast_retry_task: asyncio.Task[None] | None = None
        self._bms_drift_anchor_soc: float | None = None
        self._bms_drift_anchor_chg_kwh: float | None = None
        self._accumulator = QuarterAccumulator(slot_start=floor_quarter(datetime.now(timezone.utc)))
        self._p1_stale_since_mono: float | None = None
        self._last_p1_stale_tick_mono: float | None = None
        self._p1_stale_alerted: bool = False
        self._daily_counters: dict[str, dict[str, int]] = self.storage.load_daily_counters()
        self._balanced_local_day: str | None = None
        self._last_calibration_day: str | None = self.storage.get_state_text("last_calibration_day")
        self._last_backup_day: str | None = self.storage.get_state_text("last_backup_day")
        self._reset_rte_anchor_if_battery_type_changed()
        self._restore_simulator_state_sync()
        self._restore_override_state_sync()
        self._stop_event = asyncio.Event()
        self._os_watchdog_stop = threading.Event()
        self._os_watchdog_thread: threading.Thread | None = None
        self._tasks: list[asyncio.Task[None]] = []

        # Restore persisted EPEX & PV caches from SQLite so restarts during API outages keep planning
        self._restore_forecast_caches()

    def _restore_forecast_caches(self, *, now_utc: datetime | None = None) -> None:
        """Load persisted EPEX & PV caches at boot, normalizing active & past slots separately.

        Splitting at `current_q` ensures an old gap earlier today (e.g. 03:00-05:00) NEVER
        truncates valid active prices from now through tomorrow, while preserving today's past
        slots for `day_reference_slots` (`v_end` & peak detection).
        """
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        local_today = ts_now.astimezone(self.tz).date()
        today_start_utc = datetime(
            local_today.year, local_today.month, local_today.day, 0, 0, tzinfo=self.tz
        ).astimezone(timezone.utc)
        current_q = floor_quarter(ts_now)

        try:
            raw_prices = self.storage.load_cached_price_slots()
        except sqlite3.Error as exc:
            logger.warning("SQLite error loading cached EPEX prices at boot: %s", exc)
            raw_prices = []
        recent_prices = [s for s in raw_prices if s.start_utc >= today_start_utc]
        if recent_prices:
            past_raw = [s for s in recent_prices if s.start_utc < current_q]
            active_raw = [s for s in recent_prices if s.start_utc >= current_q]
            past_clean = _dedup_finite_reference_slots(past_raw)
            active_clean, _ = _normalize_contiguous_slots(
                active_raw, max_quarters=max(200, self.settings.planner.horizon_quarters)
            )
            combined = past_clean + active_clean
            if combined:
                self._price_slots = combined
                self._tomorrow_available = any(
                    (not s.is_predicted) and (s.start_utc.astimezone(self.tz).date() > local_today)
                    for s in active_clean
                )
                logger.info(
                    "Restored %d cached EPEX slots from SQLite (past=%d, active=%d, tomorrow_available=%s)",
                    len(combined),
                    len(past_clean),
                    len(active_clean),
                    self._tomorrow_available,
                )

        try:
            raw_pv = self.storage.load_cached_pv_forecast()
        except sqlite3.Error as exc:
            logger.warning("SQLite error loading cached PV forecast at boot: %s", exc)
            raw_pv = {}
        recent_pv = {dt: slot for dt, slot in raw_pv.items() if dt >= today_start_utc}
        if recent_pv:
            self._pv_forecast = recent_pv
            logger.info("Restored %d cached Open-Meteo PV slots from SQLite", len(recent_pv))

    def _ensure_counter_bucket(self, local_day: str) -> dict[str, int]:
        bucket = self._daily_counters.get(local_day)
        if bucket is None:
            bucket = {}
            self._daily_counters[local_day] = bucket
        for key in (
            "modbus_writes",
            "modbus_eeprom_writes",
            "modbus_ram_writes",
            "modbus_shadow_writes",
            "modbus_errors",
            "poll_errors",
            "write_errors",
            "readback_errors",
            "drift_events",
            "bms_glitches",
            "p1_stale_seconds",
        ):
            bucket.setdefault(key, 0)
        return bucket

    def _harvest_operational_counters(self, now_utc: datetime) -> str:
        """Fold live Modbus write/EEPROM/error & BMS glitch deltas into today's bucket and active quarter."""
        local_day = now_utc.astimezone(self.tz).strftime("%Y-%m-%d")
        bucket = self._ensure_counter_bucket(local_day)
        consume_stats = getattr(self.battery, "consume_modbus_stats", None)
        if callable(consume_stats):
            st = consume_stats()
            # Keep legacy write counter in sync (also honors direct `_write_register_calls` test increments)
            legacy_w = int(self.battery.consume_write_register_calls())
            w = max(int(st.get("writes", 0)), legacy_w)
            ee = int(st.get("eeprom_writes", 0))
            ram = max(int(st.get("ram_writes", 0)), max(0, w - ee))
            sh = int(st.get("shadow_writes", 0))
            pe = int(st.get("poll_errors", 0))
            we = int(st.get("write_errors", 0))
            re_cnt = int(st.get("readback_errors", 0))
            dr = int(st.get("drift_events", 0))
        else:
            w = int(self.battery.consume_write_register_calls())
            ee = 0
            ram = w
            sh = 0
            pe = we = re_cnt = dr = 0
        total_err = pe + we + re_cnt
        bucket["modbus_writes"] += w
        bucket["modbus_eeprom_writes"] += ee
        bucket["modbus_ram_writes"] += ram
        bucket["modbus_shadow_writes"] += sh
        bucket["modbus_errors"] += total_err
        bucket["poll_errors"] += pe
        bucket["write_errors"] += we
        bucket["readback_errors"] += re_cnt
        bucket["drift_events"] += dr
        bucket["bms_glitches"] += self.battery.soc_filter.consume_glitches_suppressed()

        # Fold into active QuarterAccumulator so the live 15m chart updates immediately
        if self._accumulator is not None:
            self._accumulator.modbus_writes += w
            self._accumulator.modbus_eeprom_writes += ee
            self._accumulator.modbus_shadow_writes += sh
            self._accumulator.modbus_errors += total_err
        return local_day

    def _snapshot_daily_counters(
        self,
        now_utc: datetime | None = None,
    ) -> tuple[dict[str, dict[str, int]], datetime]:
        """Harvest live counters on the main event loop and return a thread-safe deep copy."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        self._harvest_operational_counters(ts_now)
        kept = sorted(self._daily_counters.keys())[-3:]
        self._daily_counters = {d: self._daily_counters[d] for d in kept}
        snapshot = {d: dict(b) for d, b in self._daily_counters.items()}
        return snapshot, ts_now

    def _flush_daily_counters_sync(self, *, now_utc: datetime | None = None) -> None:
        snapshot, ts_now = self._snapshot_daily_counters(now_utc)
        self.storage.save_daily_counters(snapshot, max_days=3, now_utc=ts_now)

    def _on_background_task_done(self, task: asyncio.Task[None]) -> None:
        if self._stop_event.is_set() or task.cancelled():
            return
        exc = task.exception()
        logger.critical(
            "Background task '%s' exited unexpectedly (exc=%r); sending SIGTERM for clean restart",
            task.get_name(),
            exc,
            exc_info=exc,
        )
        os.kill(os.getpid(), signal.SIGTERM)

    async def start(self) -> None:
        """Initialize caches and launch background tasks."""
        self._stop_event.clear()
        self._started_at = datetime.now(timezone.utc)
        self._started_mono = time.monotonic()
        self._unhealthy_since_mono = None
        logger.info(
            "Starting VenusPilot engine (dry_run=%s, battery=%s, configured=%s)",
            self.settings.modbus.dry_run,
            self.settings.battery.type,
            self.battery.is_configured,
            extra={"event": "engine_start"},
        )
        if not self.battery.is_configured:
            logger.info(
                "No battery host configured — running in pre-hardware standby "
                "(P1 telemetry, calibration & LP schedule active; battery polls skipped)",
                extra={"event": "pre_hardware_standby"},
            )
        if not self.settings.api.webhook_secret:
            if self.settings.modbus.dry_run:
                logger.warning(
                    "WEBHOOK_SECRET is empty — POST /api/ev and /api/override are unprotected in Shadow Mode! "
                    "Set WEBHOOK_SECRET before switching to DRY_RUN=false."
                )
            else:
                logger.error(
                    "WEBHOOK_SECRET is empty while DRY_RUN=false — POST /api/ev and /api/override are "
                    "BLOCKED (fail-closed HTTP 503) until WEBHOOK_SECRET is configured!"
                )

        # Resume or finish any pending EV release debounce that was interrupted by a restart
        if self.ev_charging and self.ev_release_at_utc is not None:
            now_utc = datetime.now(timezone.utc)
            rem_s = (self.ev_release_at_utc - now_utc).total_seconds()
            if rem_s <= 0:
                logger.info("Persisted EV release debounce expired during restart -> releasing EV_PAUSE")
                await self._clear_ev_state_async(now_utc)
            else:
                logger.info("Resuming persisted EV release debounce (%.1fs remaining)", rem_s)
                self._ev_release_task = asyncio.create_task(
                    self._debounced_ev_release(rem_s),
                    name="ev-release-debounce",
                )

        # Non-fatal cold-start bootstrap
        await self._safe_run("startup_poll", self.poll_once)
        await self._safe_run("startup_plan", lambda: self.replan_and_apply(force_fetch=True))

        # If the optional EpexPredictor sidecar was still booting (e.g. after VM/Docker reboot),
        # retry in the background every 25s (up to 4x) without delaying startup or blocking /health.
        if self.settings.prices.forecast.enabled and not any(s.is_predicted for s in self._price_slots):
            self._forecast_retry_task = asyncio.create_task(
                self._retry_startup_forecast_tail(),
                name="vp-forecast-boot-retry",
            )

        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="vp-poll-loop"),
            asyncio.create_task(self._quarter_planner_loop(), name="vp-planner-loop"),
            asyncio.create_task(self._daily_maintenance_loop(), name="vp-daily-loop"),
            asyncio.create_task(self._watchdog_loop(), name="vp-watchdog-loop"),
        ]
        for task in self._tasks:
            task.add_done_callback(self._on_background_task_done)

        # M8: Lightweight OS-thread watchdog detects frozen asyncio event loops too
        self._os_watchdog_stop.clear()
        self._os_watchdog_thread = threading.Thread(
            target=self._os_watchdog_loop,
            name="vp-os-watchdog",
            daemon=True,
        )
        self._os_watchdog_thread.start()

    def _os_watchdog_loop(self) -> None:
        while not self._os_watchdog_stop.wait(timeout=30.0):
            try:
                self.check_watchdog_stall()
            except Exception:
                pass

    async def stop(self) -> None:
        self._stop_event.set()
        self._os_watchdog_stop.set()
        if self._os_watchdog_thread is not None and self._os_watchdog_thread.is_alive():
            self._os_watchdog_thread.join(timeout=1.0)
        self._os_watchdog_thread = None
        to_cancel = list(self._tasks)
        if self._ev_release_task and not self._ev_release_task.done():
            to_cancel.append(self._ev_release_task)
        if self._forecast_retry_task and not self._forecast_retry_task.done():
            to_cancel.append(self._forecast_retry_task)
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
        self._ev_release_task = None
        self._forecast_retry_task = None
        self._tasks.clear()
        try:
            self._persist_balance_progress_if_changed(force=True)
            self._persist_simulator_state_sync()
            self._flush_daily_counters_sync()
            self._accumulator.flush(self.storage, final=False)
        except sqlite3.Error as exc:
            logger.error("SQLite error during clean shutdown flush: %s", exc)
        logger.info("Stopping VenusPilot engine", extra={"event": "engine_stop"})
        await self.battery.close()
        if self._owns_http:
            await self._http.aclose()
        detach_ring_buffer_handler(self.log_handler, logger_name="venuspilot")
        self.log_handler.flush(timeout_s=2.0)
        self.log_handler.attach_storage(None)
        self.storage.close()

    def _persist_balance_progress_if_changed(
        self,
        *,
        force: bool = False,
        now_utc: datetime | None = None,
    ) -> None:
        cur_s = round(self.battery.balance_monitor.high_soc_elapsed_s, 1)
        changed = (
            (force and cur_s != self._persisted_balance_elapsed_s)
            or abs(cur_s - self._persisted_balance_elapsed_s) >= 60.0
            or (cur_s == 0.0 and self._persisted_balance_elapsed_s > 0.0)
        )
        if not changed:
            return
        self.storage.set_state("balance_high_soc_elapsed_s", value_num=cur_s, now_utc=now_utc)
        self._persisted_balance_elapsed_s = cur_s

    def _reset_rte_anchor_if_battery_type_changed(self) -> None:
        """Clear RTE anchor when switching battery adapter type (e.g. simulator -> marstek_venus_e3)."""
        cur_type = self.settings.battery.type
        prev_type = self.storage.get_state_text("last_battery_type")
        if prev_type is not None and prev_type != cur_type:
            logger.info(
                "Battery adapter type changed (%s -> %s); resetting RTE anchor so lifetime kWh "
                "counters are never mixed across drivers",
                prev_type,
                cur_type,
                extra={"event": "battery_type_change"},
            )
            self.storage.set_states_atomic(
                [
                    ("rte_anchor_ts", None, None),
                    ("rte_anchor_soc", None, None),
                    ("rte_anchor_chg_kwh", None, None),
                    ("rte_anchor_dis_kwh", None, None),
                    ("last_battery_type", None, cur_type),
                ]
            )
        elif prev_type is None:
            self.storage.set_state("last_battery_type", value_text=cur_type)

    def _restore_simulator_state_sync(self) -> None:
        if not getattr(self.battery.capabilities, "is_simulated", False):
            return
        restore_fn = getattr(self.battery, "restore_state", None)
        if restore_fn is None:
            return
        raw = self.storage.get_state_text("simulator_state_json")
        if not raw:
            # Brand-new simulator run: seed `last_full_balance_at` once so a fresh virtual battery
            # starts with `balancing_active=False` (days_since_balance=0.0) instead of force-charging
            # to 100% on day 0. After 7 days of running, normal soft/hard balancing triggers as usual.
            if self.storage.get_state_text("last_full_balance_at") is None:
                now_utc = datetime.now(timezone.utc)
                self.storage.set_state(
                    "last_full_balance_at",
                    value_text=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    now_utc=now_utc,
                )
            return
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                restore_fn(parsed)
                logger.info(
                    "Restored simulated battery state from SQLite (SoC=%.1f%%, chg=%.3f kWh, dis=%.3f kWh)",
                    float(parsed.get("soc_pct", 0.0)),
                    float(parsed.get("total_charge_kwh", 0.0)),
                    float(parsed.get("total_discharge_kwh", 0.0)),
                )
        except (ValueError, TypeError) as exc:
            logger.warning("Ignoring invalid persisted simulator_state_json: %s", exc)

    def _persist_simulator_state_sync(self, *, now_utc: datetime | None = None) -> None:
        if not getattr(self.battery.capabilities, "is_simulated", False):
            return
        export_fn = getattr(self.battery, "export_state", None)
        if export_fn is None:
            return
        state = export_fn()
        self.storage.set_state(
            "simulator_state_json",
            value_text=json.dumps(state, sort_keys=True),
            now_utc=now_utc,
        )

    async def _safe_run(self, label: str, coro_factory: Any) -> bool:
        try:
            await coro_factory()
            return True
        except Exception as exc:
            logger.exception("Error in %s: %s", label, exc)
            return False

    # ------------------------------------------------------------------
    # Live PV push & optional 15m backfill (POST /api/pv)
    # ------------------------------------------------------------------
    def _fresh_pv_w(self, *, now_mono: float | None = None) -> float | None:
        if self.latest_pv_w is None or self._latest_pv_mono is None:
            return None
        ts_mono = now_mono if now_mono is not None else time.monotonic()
        if (ts_mono - self._latest_pv_mono) <= self._pv_stale_after_s:
            return self.latest_pv_w
        return None

    async def handle_pv_push(
        self,
        *,
        power_w: float | None = None,
        slots: list[tuple[datetime, float]] | None = None,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """Accept live solar power and/or 15-minute historical PV slots via `POST /api/pv`."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts_mono = now_mono if now_mono is not None else time.monotonic()

        if power_w is not None:
            self.latest_pv_w = float(power_w)
            self.latest_pv_updated_at = ts_now
            self._latest_pv_mono = ts_mono

        slots_filled = 0
        if slots:
            slots_filled = await asyncio.to_thread(self.storage.backfill_pv_15m, slots)
            logger.info(
                "POST /api/pv backfilled %d/%d 15m PV slots",
                slots_filled,
                len(slots),
                extra={"event": "pv_backfill"},
            )

        return {
            "latest_pv_w": self.latest_pv_w,
            "updated_at": self.latest_pv_updated_at.isoformat() if self.latest_pv_updated_at else None,
            "slots_filled": slots_filled,
        }

    # ------------------------------------------------------------------
    # Home / Away state handler (POST /api/state)
    # ------------------------------------------------------------------
    async def _check_home_state_expiry(self, *, now_utc: datetime | None = None) -> bool:
        """Auto-expire `away` back to `home` when `home_state_until_utc` has passed."""
        if self.home_state != "away" or self.home_state_until_utc is None:
            return False
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if ts_now < self.home_state_until_utc:
            return False
        self.home_state = "home"
        self.home_state_until_utc = None
        await asyncio.to_thread(
            self.storage.set_states_atomic,
            [("home_state", None, "home"), ("home_state_until_utc", None, None)],
            now_utc=ts_now,
        )
        logger.info("Home state TTL expired — restored to 'home'", extra={"event": "home_state"})
        return True

    async def handle_home_state(
        self,
        *,
        state: str,
        ttl_hours: float | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Set `home` or `away` occupancy state (persisted in SQLite, optional TTL auto-expiry)."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        norm_state = "away" if state == "away" else "home"
        until_utc = (
            ts_now + timedelta(hours=float(ttl_hours))
            if (norm_state == "away" and ttl_hours is not None)
            else None
        )
        async with self._plan_lock:
            self.home_state = norm_state
            self.home_state_until_utc = until_utc
            await asyncio.to_thread(
                self.storage.set_states_atomic,
                [
                    ("home_state", None, norm_state),
                    (
                        "home_state_until_utc",
                        None,
                        until_utc.strftime("%Y-%m-%dT%H:%M:%SZ") if until_utc else None,
                    ),
                ],
                now_utc=ts_now,
            )
            logger.info(
                "Home state updated to %s (until=%s)",
                norm_state,
                until_utc.isoformat() if until_utc else "indefinite",
                extra={"event": "home_state"},
            )
            if self._price_slots:
                await self._replan_and_apply_locked()
        return {
            "home_state": self.home_state,
            "home_state_until_utc": (
                self.home_state_until_utc.isoformat() if self.home_state_until_utc else None
            ),
        }

    # ------------------------------------------------------------------
    # EV webhook handler (immediate block on true, 30-60s debounce on false)
    # ------------------------------------------------------------------
    def _clear_ev_state_memory(self) -> None:
        self.ev_charging = False
        self.ev_charging_since = None
        self.ev_release_at_utc = None
        self.ev_power_w = 0.0

    def _clear_ev_state_db(self, now_utc: datetime | None = None) -> None:
        self.storage.set_states_atomic(
            [
                ("ev_charging", 0.0, None),
                ("ev_charging_since", None, None),
                ("ev_release_at_utc", None, None),
            ],
            now_utc=now_utc,
        )

    def _clear_ev_state(self, now_utc: datetime | None = None) -> None:
        self._clear_ev_state_memory()
        self._clear_ev_state_db(now_utc)

    async def _clear_ev_state_async(self, now_utc: datetime | None = None) -> None:
        self._clear_ev_state_memory()
        await asyncio.to_thread(self._clear_ev_state_db, now_utc)

    async def handle_ev_event(self, *, charging: bool, power_w: float | None = None) -> dict[str, Any]:
        """Handle incoming `POST /api/ev` (serialized under `_plan_lock`).

        - `charging=True`: cancels any pending release debounce and immediately
          triggers replan + mode switch (<1s).
        - `charging=False`: persists `ev_release_at_utc` in SQLite and schedules release
          after `ev_release_debounce_s` (default 45s) so brief charger pauses do not cause
          mode flapping and restarts during debounce still release cleanly.
        """
        result: dict[str, Any]
        async with self._plan_lock:
            if power_w is not None:
                self.ev_power_w = float(power_w)

            now_utc = datetime.now(timezone.utc)
            if charging:
                if self._ev_release_task and not self._ev_release_task.done():
                    self._ev_release_task.cancel()
                    self._ev_release_task = None
                    logger.info("Cancelled pending EV release debounce (charging resumed)")

                was_charging = self.ev_charging
                self.ev_charging = True
                self.ev_release_at_utc = None
                state_items: list[tuple[str, float | None, str | None]] = [
                    ("ev_charging", 1.0, None),
                    ("ev_release_at_utc", None, None),
                ]
                if self.ev_charging_since is None:
                    self.ev_charging_since = now_utc
                    state_items.append(
                        ("ev_charging_since", None, now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))
                    )
                await asyncio.to_thread(self.storage.set_states_atomic, state_items, now_utc=now_utc)
                if not was_charging:
                    # H2/§3.4: Auto-abort conflicting non-forced overrides when EV charging starts
                    active_ov = self._active_override(now_utc)
                    if active_ov is not None and not active_ov.forced:
                        conflicts_ev = active_ov.mode in {BatteryMode.DISCHARGE, BatteryMode.EXPORT} or (
                            active_ov.mode == BatteryMode.CHARGE
                            and self.settings.planner.ev_block_grid_charging
                        )
                        if conflicts_ev:
                            logger.warning(
                                "EV charging started -> auto-aborting conflicting manual override %s",
                                active_ov.mode.value,
                                extra={"event": "ev_override_aborted"},
                            )
                            self.override = None
                    logger.info(
                        "EV charging started (%.0f W) -> immediate replan",
                        self.ev_power_w,
                        extra={"event": "ev_pause"},
                    )
                    await self._replan_and_apply_locked()
                result = {
                    "ev_charging": True,
                    "debounce_pending": False,
                    "active_mode": self.active_mode.value,
                }
            else:
                # charging == False -> debounced release
                delay_s = self.settings.planner.ev_release_debounce_s
                if not self.ev_charging:
                    result = {
                        "ev_charging": False,
                        "debounce_pending": False,
                        "active_mode": self.active_mode.value,
                    }
                elif delay_s <= 0:
                    await self._clear_ev_state_async(now_utc)
                    await self._replan_and_apply_locked()
                    result = {
                        "ev_charging": False,
                        "debounce_pending": False,
                        "active_mode": self.active_mode.value,
                    }
                else:
                    if self._ev_release_task and not self._ev_release_task.done():
                        self._ev_release_task.cancel()

                    release_at = now_utc + timedelta(seconds=delay_s)
                    self.ev_release_at_utc = release_at
                    await asyncio.to_thread(
                        self.storage.set_state,
                        "ev_release_at_utc",
                        value_text=release_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        now_utc=now_utc,
                    )
                    logger.info("EV charging stopped -> scheduling release after %ds debounce", delay_s)
                    self._ev_release_task = asyncio.create_task(
                        self._debounced_ev_release(float(delay_s)),
                        name="ev-release-debounce",
                    )
                    result = {
                        "ev_charging": True,
                        "debounce_pending": True,
                        "release_in_s": delay_s,
                        "active_mode": self.active_mode.value,
                    }

        return result

    async def _debounced_ev_release(self, delay_s: float) -> None:
        try:
            await asyncio.sleep(max(0.0, delay_s))
            async with self._plan_lock:
                if self.ev_charging and self.ev_release_at_utc is not None:
                    await self._clear_ev_state_async(datetime.now(timezone.utc))
                    logger.info(
                        "EV_PAUSE released after %.0fs debounce -> replanning",
                        delay_s,
                        extra={"event": "ev_resume"},
                    )
                    await self._replan_and_apply_locked()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.exception("Error during debounced EV release: %s", exc)

    async def check_ev_pause_safety(
        self,
        *,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
    ) -> bool:
        """Prevent stuck EV_PAUSE via persisted debounce deadline and max pause timeout.

        Returns `True` if EV state changed.
        """
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        _ = now_mono

        if not self.ev_charging:
            return False

        # 0. Persisted debounce release deadline (survives container restarts during 45s debounce!)
        if self.ev_release_at_utc is not None and ts_now >= self.ev_release_at_utc:
            released = False
            async with self._plan_lock:
                if self.ev_charging and self.ev_release_at_utc is not None and ts_now >= self.ev_release_at_utc:
                    if self._ev_release_task and not self._ev_release_task.done():
                        self._ev_release_task.cancel()
                        self._ev_release_task = None
                    logger.info("Persisted EV release deadline reached -> releasing EV_PAUSE and replanning")
                    await self._clear_ev_state_async(ts_now)
                    await self._replan_and_apply_locked()
                    released = True
            if released:
                return True

        # 1. Hard max pause timeout (persisted across container restarts via `ev_charging_since`)
        max_h = self.settings.planner.ev_max_pause_hours
        if self.ev_charging_since is not None:
            elapsed_h = (ts_now - self.ev_charging_since).total_seconds() / 3600.0
            if elapsed_h >= max_h:
                async with self._plan_lock:
                    if self._ev_release_task and not self._ev_release_task.done():
                        self._ev_release_task.cancel()
                        self._ev_release_task = None
                    await self._clear_ev_state_async(ts_now)
                    logger.warning(
                        "EV_PAUSE exceeded max timeout (%.1fh >= %.1fh); releasing and replanning",
                        elapsed_h,
                        max_h,
                        extra={"event": "ev_pause_timeout"},
                    )
                    await self._replan_and_apply_locked()
                return True

        return False

    # ------------------------------------------------------------------
    # Manual override
    # ------------------------------------------------------------------
    async def set_override(
        self,
        *,
        mode: str,
        duration_minutes: int = 60,
        charge_power_w: int | None = None,
        discharge_power_w: int | None = None,
        target_soc_pct: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        result: dict[str, Any]
        async with self._plan_lock:
            self.battery.reset_drift_circuit_breaker()
            upper_mode = mode.strip().upper()
            if upper_mode == "AUTO":
                self.override = None
                await asyncio.to_thread(
                    self.storage.set_state,
                    "override_json",
                    value_text=None,
                    now_utc=datetime.now(timezone.utc),
                )
                logger.info(
                    "Manual override cleared -> returning to AUTO",
                    extra={"event": "manual_override"},
                )
                await self._replan_and_apply_locked()
                result = {
                    "override": None,
                    "active_mode": self.active_mode.value,
                    "ev_charging_active": self.ev_charging,
                }
            else:
                if upper_mode == BatteryMode.EV_PAUSE.value:
                    raise ValueError("EV_PAUSE cannot be set via /api/override; use POST /api/ev")

                parsed_mode = BatteryMode(upper_mode)
                if parsed_mode == BatteryMode.CHARGE and charge_power_w == 0:
                    raise ValueError("charge_power_w cannot be 0 when mode is CHARGE; use HOLD instead")
                if parsed_mode == BatteryMode.EXPORT and discharge_power_w == 0:
                    raise ValueError("discharge_power_w cannot be 0 when mode is EXPORT; use HOLD instead")

                battery_caps = getattr(self.battery, "capabilities", None)
                if parsed_mode == BatteryMode.EXPORT and battery_caps is not None and not battery_caps.supports_export:
                    raise ValueError("EXPORT mode is not supported by the configured battery adapter")

                if self.ev_charging:
                    ev_conflict = parsed_mode in {BatteryMode.DISCHARGE, BatteryMode.EXPORT} or (
                        parsed_mode == BatteryMode.CHARGE and self.settings.planner.ev_block_grid_charging
                    )
                    if ev_conflict:
                        if not force:
                            raise OverrideConflictError(
                                f"Cannot override to {parsed_mode.value} while EV is charging "
                                "(pass force=true to bypass EV safety interlock)"
                            )
                        logger.warning(
                            "FORCED manual override %s accepted while EV is charging!",
                            parsed_mode.value,
                        )

                until = datetime.now(timezone.utc) + timedelta(minutes=max(1, duration_minutes))
                eff_charge_w = min(
                    self.settings.battery.max_charge_w,
                    self.settings.battery.max_charge_w
                    if charge_power_w is None
                    else max(0, int(charge_power_w)),
                )
                eff_discharge_w = min(
                    self.settings.battery.max_discharge_w,
                    self.settings.battery.max_discharge_w
                    if discharge_power_w is None
                    else max(0, int(discharge_power_w)),
                )
                default_target_soc = (
                    int(round(self.settings.battery.min_soc_pct))
                    if parsed_mode == BatteryMode.EXPORT
                    else int(self.settings.battery.max_soc_pct)
                )
                eff_target_soc = (
                    default_target_soc
                    if target_soc_pct is None
                    else int(target_soc_pct)
                )
                self.override = ManualOverride(
                    mode=parsed_mode,
                    until_utc=until,
                    charge_power_w=eff_charge_w,
                    discharge_power_w=eff_discharge_w,
                    target_soc_pct=eff_target_soc,
                    forced=bool(force),
                )
                await asyncio.to_thread(
                    self.storage.set_state,
                    "override_json",
                    value_text=json.dumps(
                        {
                            "mode": parsed_mode.value,
                            "until_utc": until.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "charge_power_w": eff_charge_w,
                            "discharge_power_w": eff_discharge_w,
                            "target_soc_pct": eff_target_soc,
                            "forced": bool(force),
                        }
                    ),
                    now_utc=datetime.now(timezone.utc),
                )
                if self.ev_charging:
                    logger.warning(
                        "Manual override %s set while EV_PAUSE is active (override takes precedence over EV_PAUSE!)",
                        parsed_mode.value,
                    )
                else:
                    logger.info(
                        "Manual override set: %s until %s",
                        parsed_mode.value,
                        until.isoformat(),
                        extra={"event": "manual_override"},
                    )
                await self._apply_current_command()
                result = {
                    "override": {"mode": parsed_mode.value, "until_utc": until.isoformat()},
                    "active_mode": self.active_mode.value,
                    "ev_charging_active": self.ev_charging,
                }

        return result

    # ------------------------------------------------------------------
    # Polling (Modbus + P1-bridge + optional live PV)
    # ------------------------------------------------------------------
    async def poll_once(self) -> None:
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        current_q = floor_quarter(now_utc)

        try:
            # 1. Poll configured MeterProvider first so closing meter reading is available for rollover
            grid_w: float | None = None
            net_meter_kwh: float | None = None
            try:
                reading = await self.meter.read(client=self._http)
                p1_data = {
                    "power_w": reading.power_w,
                    "import_w": reading.import_w,
                    "export_w": reading.export_w,
                    "import_t1_kwh": reading.import_t1_kwh,
                    "import_t2_kwh": reading.import_t2_kwh,
                    "export_t1_kwh": reading.export_t1_kwh,
                    "export_t2_kwh": reading.export_t2_kwh,
                    "updated_at": reading.updated_at.isoformat() if reading.updated_at else None,
                    "age_s": reading.age_s,
                    "stale": reading.stale,
                }
                self.latest_p1 = p1_data
                if not reading.stale and math.isfinite(reading.power_w):
                    grid_w = float(reading.power_w)
                    net_meter_kwh = extract_net_meter_kwh(p1_data)
                    self._p1_stale_since_mono = None
                    self._last_p1_stale_tick_mono = None
                    if self._p1_stale_alerted:
                        self._p1_stale_alerted = False
                        logger.info(
                            "Smart-meter data restored.",
                            extra={"event": "p1_stale"},
                        )
                else:
                    await self._track_p1_stale(now_mono, now_utc=now_utc)
            except Exception as exc:
                logger.debug("Meter poll error: %s", exc)
                await self._track_p1_stale(now_mono, now_utc=now_utc)

            is_sim = bool(getattr(self.battery.capabilities, "is_simulated", False))

            if current_q != self._accumulator.slot_start:
                old_acc = self._accumulator
                counter_snapshot, counter_ts = self._snapshot_daily_counters(now_utc)
                try:
                    await asyncio.to_thread(
                        old_acc.flush,
                        self.storage,
                        final=True,
                        closing_net_meter_kwh=None if is_sim else net_meter_kwh,
                        closing_ts=now_utc,
                        closing_mono=now_mono,
                        max_plausible_power_w=self.settings.p1_bridge.max_plausible_power_w,
                        poll_interval_s=float(self.settings.modbus.poll_interval_s),
                    )
                    await asyncio.to_thread(
                        self.storage.save_daily_counters,
                        counter_snapshot,
                        max_days=3,
                        now_utc=counter_ts,
                    )
                    if is_sim:
                        await asyncio.to_thread(self._persist_simulator_state_sync, now_utc=now_utc)
                except sqlite3.Error as exc:
                    logger.error(
                        "SQLite error flushing quarter %s: %s",
                        old_acc.slot_start.isoformat(),
                        exc,
                        extra={"event": "sqlite_error"},
                    )
                carry_kwh = (
                    None
                    if is_sim
                    else (
                        net_meter_kwh
                        if net_meter_kwh is not None
                        else old_acc.end_net_meter_kwh
                    )
                )
                carry_ts = (
                    now_utc
                    if net_meter_kwh is not None
                    else old_acc.end_meter_ts
                )
                carry_mono = (
                    now_mono
                    if net_meter_kwh is not None
                    else old_acc.end_meter_mono
                )
                self._accumulator = QuarterAccumulator(slot_start=current_q)
                carry_age_s = (
                    (now_mono - carry_mono)
                    if carry_mono is not None
                    else ((now_utc - carry_ts).total_seconds() if carry_ts is not None else 999.0)
                )
                max_carry_age_s = max(120.0, 3.5 * float(self.settings.modbus.poll_interval_s))
                if carry_kwh is not None and carry_ts is not None and 0.0 <= carry_age_s <= max_carry_age_s:
                    self._accumulator.start_net_meter_kwh = carry_kwh
                    self._accumulator.start_meter_ts = carry_ts
                    self._accumulator.start_meter_mono = carry_mono
                    self._accumulator.end_net_meter_kwh = carry_kwh
                    self._accumulator.end_meter_ts = carry_ts
                    self._accumulator.end_meter_mono = carry_mono

            # 2. Poll configured BatteryDriver (skip cleanly in pre-hardware standby)
            telemetry: BatteryTelemetry | None = None
            if self.battery.is_configured:
                if is_sim:
                    update_grid = getattr(self.battery, "update_grid_context", None)
                    if update_grid is not None:
                        update_grid(grid_w)
                try:
                    telemetry = await self.battery.poll(now_utc=now_utc, now_mono=now_mono)
                    self.latest_telemetry = telemetry
                    self.last_poll_success_at = now_utc
                    if self.battery.consume_drift():
                        async with self._plan_lock:
                            await self._apply_current_command()
                except Exception as exc:
                    logger.warning("Battery poll failed: %s", exc)

                # Clear expired manual overrides within 30s instead of waiting for next quarter replan
                if self.override is not None and now_utc >= self.override.until_utc:
                    async with self._plan_lock:
                        if self.override is not None and now_utc >= self.override.until_utc:
                            await self._apply_current_command()

                alert_down, alert_up = self.battery.check_outage(now_mono=now_mono)
                if alert_down:
                    self._alarm_battery_unreachable = True
                    logger.error(
                        "Battery driver (%s) unreachable (> %ds).",
                        self.settings.modbus.host,
                        self.settings.modbus.outage_alert_after_s,
                        extra={"event": "modbus_outage"},
                    )
                elif alert_up:
                    self._alarm_battery_unreachable = False
                    logger.info(
                        "Battery driver connection restored.",
                        extra={"event": "modbus_outage"},
                    )
            else:
                if self.override is not None and now_utc >= self.override.until_utc:
                    async with self._plan_lock:
                        if self.override is not None and now_utc >= self.override.until_utc:
                            await self._apply_current_command()

            # Digital-twin grid adjustment: real P1 meter does not include simulated battery power
            effective_grid_w = (
                grid_w + float(telemetry.ac_power_w)
                if (is_sim and grid_w is not None and telemetry is not None)
                else grid_w
            )

            # Observe 100% balancing completion (monotonic!) & fixed-anchor RTE
            if telemetry is not None:
                try:
                    cal = await asyncio.to_thread(self.storage.load_calibration, self.settings.calibration)
                    soft_bal, hard_bal = self.battery.balance_monitor.status(
                        cal.last_full_balance_at, now_utc=now_utc
                    )
                    pv_surplus_w = max(0.0, -(effective_grid_w or 0.0)) + max(0.0, float(telemetry.ac_power_w))
                    is_charging_ctx = self.active_mode == BatteryMode.CHARGE or (
                        self.active_mode in {BatteryMode.HOLD, BatteryMode.DISCHARGE}
                        and pv_surplus_w > 100.0
                    )
                    # Track coulomb-expected SoC during balance charge to measure BMS drift at max_soc
                    if (soft_bal or hard_bal) and is_charging_ctx:
                        if self._bms_drift_anchor_soc is None and telemetry.soc_filtered_pct < (
                            self.settings.battery.max_soc_pct - 4.0
                        ):
                            self._bms_drift_anchor_soc = telemetry.soc_filtered_pct
                            self._bms_drift_anchor_chg_kwh = telemetry.total_charge_kwh
                    elif not (soft_bal or hard_bal):
                        self._bms_drift_anchor_soc = None
                        self._bms_drift_anchor_chg_kwh = None

                    fw_reset_done = bool(telemetry.charge_stopped_by_bms)
                    just_balanced = False
                    if (soft_bal or hard_bal) and self.battery.balance_monitor.observe(
                        soc_pct=telemetry.soc_filtered_pct,
                        ac_power_w=telemetry.ac_power_w,
                        is_actively_charging_context=is_charging_ctx,
                        firmware_reset_done=fw_reset_done,
                        now_mono=now_mono,
                    ):
                        await asyncio.to_thread(
                            self.storage.set_state,
                            "last_full_balance_at",
                            value_text=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            now_utc=now_utc,
                        )
                        if (
                            self._bms_drift_anchor_soc is not None
                            and self._bms_drift_anchor_chg_kwh is not None
                        ):
                            d_chg = max(0.0, telemetry.total_charge_kwh - self._bms_drift_anchor_chg_kwh)
                            eff_usable = cal.measured_usable_kwh or self.settings.battery.usable_capacity_kwh
                            soc_span = self.settings.battery.soc_span_pct
                            if eff_usable > 0.0 and soc_span > 0.0:
                                exp_soc = self._bms_drift_anchor_soc + (d_chg * cal.measured_rte / eff_usable) * soc_span
                                drift_pct = telemetry.soc_filtered_pct - exp_soc
                                await asyncio.to_thread(
                                    record_bms_drift,
                                    self.storage,
                                    drift_pct=drift_pct,
                                    now_utc=now_utc,
                                )
                        self._bms_drift_anchor_soc = None
                        self._bms_drift_anchor_chg_kwh = None
                        self._balanced_local_day = now_utc.astimezone(self.tz).strftime("%Y-%m-%d")
                        just_balanced = True
                        logger.info(
                            "100%% LFP cell balance completed (SoC=%.1f%%, AC=%+d W)",
                            telemetry.soc_filtered_pct,
                            telemetry.ac_power_w,
                            extra={"event": "balance_complete"},
                        )

                    await asyncio.to_thread(self._persist_balance_progress_if_changed, now_utc=now_utc)

                    standby_w = cal.measured_standby_loss_w or 0.0
                    idle_h = 0.0
                    if standby_w > 0.0 and cal.rte_anchor_ts is not None:
                        idle_h = await asyncio.to_thread(
                            count_idle_hours_in_range,
                            self.storage,
                            cal.rte_anchor_ts,
                            now_utc,
                            idle_threshold_w=self.settings.calibration.battery_idle_threshold_w,
                        )
                    await asyncio.to_thread(
                        calibrate_measured_rte,
                        self.storage,
                        self.settings.calibration,
                        self.settings.battery,
                        current_soc_pct=telemetry.soc_filtered_pct,
                        current_chg_kwh=telemetry.total_charge_kwh,
                        current_dis_kwh=telemetry.total_discharge_kwh,
                        ac_power_w=telemetry.ac_power_w,
                        soc_is_clean=(
                            self.battery.soc_filter.is_settled
                            and telemetry.soc_raw_pct == telemetry.soc_filtered_pct
                        ),
                        force_post_balance=just_balanced,
                        standby_loss_w=standby_w,
                        idle_hours=idle_h,
                        now_utc=now_utc,
                    )
                except (sqlite3.Error, ValueError) as exc:
                    if isinstance(exc, sqlite3.Error):
                        logger.error(
                            "SQLite error during balance/RTE update: %s",
                            exc,
                            extra={"event": "sqlite_error"},
                        )
                    else:
                        logger.error("Balance/RTE update error: %s", exc)

            # 3. Check EV_PAUSE persisted release / max-pause timeout & home_state TTL expiry
            try:
                await self.check_ev_pause_safety(now_utc=now_utc, now_mono=now_mono)
                await self._check_home_state_expiry(now_utc=now_utc)
            except Exception as exc:
                logger.warning("EV pause / home_state safety check failed: %s", exc)

            # 4. Use latest live PV power pushed via POST /api/pv (if fresh within 120s)
            pv_live_w = self._fresh_pv_w(now_mono=now_mono)

            # 5. Accumulate in memory (flushed on quarter rollover & clean shutdown to minimize flash writes)
            self._accumulator.add(
                grid_w=effective_grid_w,
                pv_w=pv_live_w,
                batt_ac_w=float(telemetry.ac_power_w) if telemetry else None,
                soc_pct=telemetry.soc_filtered_pct if telemetry else None,
                chg_kwh=telemetry.total_charge_kwh if telemetry else None,
                dis_kwh=telemetry.total_discharge_kwh if telemetry else None,
                ev_charging=self.ev_charging,
                home_state=self.home_state,
                net_meter_kwh=None if is_sim else net_meter_kwh,
                sample_ts=now_utc,
                sample_mono=now_mono,
            )
        finally:
            # Always record loop liveness attempt timestamp (even if Modbus/P1 failed)
            attempt_now = datetime.now(timezone.utc)
            self.last_poll_attempt_at = attempt_now
            self.last_poll_at = attempt_now
            self._last_poll_attempt_mono = time.monotonic()

    async def _track_p1_stale(self, now_mono: float, *, now_utc: datetime | None = None) -> None:
        if self._p1_stale_since_mono is None:
            self._p1_stale_since_mono = now_mono
            self._last_p1_stale_tick_mono = now_mono
        elif self._last_p1_stale_tick_mono is not None:
            max_tick_s = max(120.0, 4.0 * float(self.settings.modbus.poll_interval_s))
            dt_s = max(0.0, min(max_tick_s, now_mono - self._last_p1_stale_tick_mono))
            self._last_p1_stale_tick_mono = now_mono
            ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
            local_day = ts_now.astimezone(self.tz).strftime("%Y-%m-%d")
            bucket = self._ensure_counter_bucket(local_day)
            bucket["p1_stale_seconds"] += int(round(dt_s))
        down_s = max(0.0, now_mono - self._p1_stale_since_mono)
        if down_s >= self.settings.p1_bridge.p1_stale_alert_after_s and not self._p1_stale_alerted:
            self._p1_stale_alerted = True
            logger.warning(
                "No fresh P1 data received from p1-bridge (> %ds).",
                int(down_s),
                extra={"event": "p1_stale"},
            )

    async def _retry_startup_forecast_tail(self, *, delay_s: float = 25.0, max_attempts: int = 4) -> None:
        """Retry fetching the optional ML forecast tail shortly after boot (e.g. after VM/Docker restart)."""
        for attempt in range(1, max_attempts + 1):
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay_s)
                return  # Engine stopping
            except asyncio.TimeoutError:
                pass
            if any(s.is_predicted for s in self._price_slots):
                return
            logger.info(
                "Retrying EpexPredictor forecast-tail fetch after boot (attempt %d/%d)",
                attempt,
                max_attempts,
            )
            await self._safe_run("forecast_boot_retry", lambda: self.replan_and_apply(force_fetch=True))
            if any(s.is_predicted for s in self._price_slots):
                logger.info("EpexPredictor forecast-tail active after boot retry %d/%d", attempt, max_attempts)
                return

    # ------------------------------------------------------------------
    # Planning & execution
    # ------------------------------------------------------------------
    async def _refresh_external_forecasts(self, *, force: bool = False) -> None:
        async with self._fetch_lock:
            now_utc = datetime.now(timezone.utc)
            local_now = now_utc.astimezone(self.tz)

            # Refresh EPEX if forced, empty, >60m old, after configured publish time when tomorrow is missing,
            # or after 2m when prices.forecast.enabled is on but the predicted tail is still missing.
            pub_h = self.settings.prices.day_ahead_publish_hour
            pub_m = self.settings.prices.day_ahead_publish_minute
            after_epex_pub = local_now.hour > pub_h or (local_now.hour == pub_h and local_now.minute >= pub_m)
            missing_forecast_tail = (
                self.settings.prices.forecast.enabled
                and not any(s.is_predicted for s in self._price_slots)
            )
            need_epex = (
                force
                or not self._price_slots
                or self._prices_fetched_at is None
                or (now_utc - self._prices_fetched_at)
                >= timedelta(minutes=self.settings.prices.refresh_interval_minutes)
                or (
                    not self._tomorrow_available
                    and after_epex_pub
                    and (now_utc - self._prices_fetched_at) >= timedelta(minutes=5)
                )
                or (missing_forecast_tail and (now_utc - self._prices_fetched_at) >= timedelta(minutes=2))
            )
            if need_epex:
                try:
                    slots, tomorrow_ok = await self.prices.fetch_prices(
                        now_utc=now_utc,
                        include_past_today=True,
                        client=self._http,
                    )
                    if slots:
                        self._price_slots = slots
                        self._tomorrow_available = tomorrow_ok
                        self._prices_fetched_at = now_utc
                        # Persist fresh EPEX slots to SQLite (only on actual fresh fetch, survives restarts!)
                        try:
                            await asyncio.to_thread(
                                self.storage.save_cached_price_slots, slots, now_utc=now_utc
                            )
                        except sqlite3.Error as db_exc:
                            logger.error("SQLite error caching EPEX price slots: %s", db_exc)
                        # Cache latest official full local calendar day (>=92q) in SQLite for incomplete-day v_end fallback
                        by_day_official: dict[str, list[float]] = {}
                        by_day_all: dict[str, list[float]] = {}
                        for s in slots:
                            d_key = s.start_utc.astimezone(self.tz).strftime("%Y-%m-%d")
                            by_day_all.setdefault(d_key, []).append(s.buy_eur_kwh)
                            if not s.is_predicted:
                                by_day_official.setdefault(d_key, []).append(s.buy_eur_kwh)
                        official_full = [d for d in sorted(by_day_official.keys()) if len(by_day_official[d]) >= 92]
                        all_full = [d for d in sorted(by_day_all.keys()) if len(by_day_all[d]) >= 92]
                        chosen_day_prices = (
                            by_day_official[official_full[-1]]
                            if official_full
                            else (by_day_all[all_full[-1]] if all_full else None)
                        )
                        if chosen_day_prices:
                            try:
                                await asyncio.to_thread(
                                    self.storage.save_last_full_day_prices,
                                    chosen_day_prices,
                                    now_utc=now_utc,
                                )
                            except sqlite3.Error as db_exc:
                                logger.error("SQLite error caching full-day EPEX prices: %s", db_exc)
                        logger.info(
                            "Fetched %d EPEX 15m slots (tomorrow_available=%s)",
                            len(slots),
                            tomorrow_ok,
                        )
                except Exception as exc:
                    logger.error("Failed to fetch EPEX prices: %s", exc)

            # Refresh solar PV forecast at configured interval (default 60 minutes)
            need_pv = (
                force
                or not self._pv_forecast
                or self._pv_fetched_at is None
                or (now_utc - self._pv_fetched_at)
                >= timedelta(minutes=self.settings.solar.refresh_interval_minutes)
            )
            if need_pv:
                try:
                    pv_days = min(7, max(3, math.ceil(self.settings.planner.horizon_quarters / 96) + 1))
                    try:
                        fresh_pv = await self.solar.fetch_forecast(forecast_days=pv_days, client=self._http)
                    except TypeError:
                        fresh_pv = await self.solar.fetch_forecast(client=self._http)
                    if fresh_pv:
                        self._pv_forecast = fresh_pv
                        self._pv_fetched_at = now_utc
                        try:
                            await asyncio.to_thread(
                                self.storage.save_cached_pv_forecast, fresh_pv, now_utc=now_utc
                            )
                            # Write-once freeze of tomorrow's day-ahead PV forecast (+ DNI/DHI) in telemetry_15m
                            loc_tmrw = now_utc.astimezone(self.tz).date() + timedelta(days=1)
                            tmrw_start = datetime(
                                loc_tmrw.year, loc_tmrw.month, loc_tmrw.day, 0, 0, tzinfo=self.tz
                            ).astimezone(timezone.utc)
                            tmrw_end = (
                                datetime(loc_tmrw.year, loc_tmrw.month, loc_tmrw.day, 0, 0, tzinfo=self.tz)
                                + timedelta(days=1)
                            ).astimezone(timezone.utc)
                            await asyncio.to_thread(
                                self.storage.freeze_day_ahead_pv_forecast,
                                fresh_pv,
                                start_utc=tmrw_start,
                                end_utc=tmrw_end,
                            )
                        except sqlite3.Error as db_exc:
                            logger.error("SQLite error caching PV forecast: %s", db_exc)
                        logger.info("Fetched %d Open-Meteo 15m GTI slots", len(self._pv_forecast))
                except Exception as exc:
                    logger.error("Failed to fetch Open-Meteo PV forecast: %s", exc)

    async def replan_and_apply(self, *, force_fetch: bool = False) -> PlanResult | None:
        # Run external HTTP fetches BEFORE acquiring `_plan_lock` so slow APIs never stall `POST /api/ev`
        await self._refresh_external_forecasts(force=force_fetch)
        async with self._plan_lock:
            plan, _ = await self._replan_and_apply_locked()
        return plan

    def _safe_fallback_command(self, reason: str, *, now_utc: datetime | None = None) -> ModeCommand:
        """Fail-closed fallback mode when prices or LP fail: respect EV_PAUSE and active HOLD overrides (H2)."""
        if self.ev_charging:
            return ModeCommand(mode=BatteryMode.EV_PAUSE, reason=f"{reason} (EV charging active)")
        active_ov = self._active_override(now_utc)
        if active_ov is not None and active_ov.mode == BatteryMode.HOLD:
            return ModeCommand(mode=BatteryMode.HOLD, reason=f"{reason} (HOLD override active)")
        return ModeCommand(mode=BatteryMode.DISCHARGE, reason=reason)

    async def _replan_and_apply_locked(self) -> tuple[PlanResult | None, bool]:
        now_utc = datetime.now(timezone.utc)
        try:
            current_q = floor_quarter(now_utc)
            active_prices = [s for s in self._price_slots if s.start_utc >= current_q]
            if not active_prices:
                self._alarm_epex_fallback = True
                fb_cmd = self._safe_fallback_command(
                    "Fallback — no current EPEX prices available", now_utc=now_utc
                )
                logger.warning(
                    "No active EPEX price slots available (cache exhausted); falling back safely to %s",
                    fb_cmd.mode.value,
                    extra={"event": "epex_cache_empty"},
                )
                await self._apply_command(fb_cmd)
                self.last_plan_at = now_utc
                self._last_plan_at_mono = time.monotonic()
                return None, True

            await self._check_home_state_expiry(now_utc=now_utc)
            cal = await asyncio.to_thread(self.storage.load_calibration, self.settings.calibration)
            current_soc = (
                self.latest_telemetry.soc_filtered_pct
                if self.latest_telemetry is not None
                else (self.settings.battery.min_soc_pct + self.settings.battery.max_soc_pct) / 2.0
            )
            soft_bal, hard_bal = self.battery.balance_monitor.status(
                cal.last_full_balance_at, now_utc=now_utc
            )

            prev_plan = self.latest_plan
            cached_full_day = await asyncio.to_thread(self.storage.load_last_full_day_prices)
            # Honor BatteryDriver capability declaration (disable EXPORT if battery doesn't support it)
            effective_planner_cfg = self.settings.planner
            battery_caps = getattr(self.battery, "capabilities", None)
            if battery_caps is not None and not battery_caps.supports_export and effective_planner_cfg.allow_grid_export_arbitrage:
                effective_planner_cfg = effective_planner_cfg.model_copy(
                    update={"allow_grid_export_arbitrage": False}
                )
            try:
                plan = await asyncio.to_thread(
                    build_plan,
                    price_slots=active_prices,
                    pv_forecast=self._pv_forecast,
                    current_soc_pct=current_soc,
                    calibration=cal,
                    battery_cfg=self.settings.battery,
                    planner_cfg=effective_planner_cfg,
                    calibration_cfg=self.settings.calibration,
                    tariff_cfg=self.settings.tariff,
                    day_reference_slots=self._price_slots,
                    cached_full_day_prices=cached_full_day,
                    prev_mode=self.active_mode,
                    ev_charging=self.ev_charging,
                    home_state=self.home_state,
                    home_state_until_utc=self.home_state_until_utc,
                    balancing_soft=soft_bal,
                    balancing_hard=hard_bal,
                    tomorrow_available=self._tomorrow_available,
                    forecast_uncertainty_eur_kwh=(
                        self.settings.prices.forecast.uncertainty_eur_kwh
                        if self.settings.prices.forecast.enabled
                        else 0.0
                    ),
                    absorbs_pv_in_hold=(
                        battery_caps.absorbs_pv_in_hold if battery_caps is not None else True
                    ),
                    supports_pv_block_in_hold=(
                        battery_caps.supports_pv_block_in_hold if battery_caps is not None else True
                    ),
                    tz_name=self.settings.location.timezone,
                    latitude=self.settings.location.latitude,
                    longitude=self.settings.location.longitude,
                    now_utc=now_utc,
                )
            except (RuntimeError, ValueError) as exc:
                self._alarm_planner_error = True
                fb_cmd = self._safe_fallback_command("Fallback — LP planner error", now_utc=now_utc)
                logger.error(
                    "LP planner failed (%s); falling back safely to %s",
                    exc,
                    fb_cmd.mode.value,
                    extra={"event": "planner_error"},
                )
                await self._apply_command(fb_cmd)
                self.last_plan_at = now_utc
                self._last_plan_at_mono = time.monotonic()
                return None, True

            self._alarm_epex_fallback = False
            self._alarm_planner_error = False
            if (
                prev_plan is not None
                and not prev_plan.tomorrow_available
                and plan.tomorrow_available
            ):
                logger.info(
                    "=== HORIZON-JUMP SNAPSHOT (tomorrow prices available) ===\n"
                    "  BEFORE: %s\n"
                    "  AFTER:  %s",
                    format_plan_snapshot(prev_plan, self.tz, max_slots=8),
                    format_plan_snapshot(plan, self.tz, max_slots=8),
                )

            self.latest_plan = plan
            self.last_plan_at = now_utc
            self._last_plan_at_mono = time.monotonic()
            try:
                await asyncio.to_thread(self.storage.save_last_plan, plan.to_dict(), now_utc=now_utc)
            except sqlite3.Error as exc:
                logger.error("SQLite error saving last_plan_json: %s", exc)

            # Record current quarter forecast + prices in telemetry_15m (keep NULL if PV forecast missing!)
            cur = plan.current_slot
            if cur is not None:
                fc_slot = self._pv_forecast.get(cur.start_utc)
                raw_pv: float | None = fc_slot.raw_w if fc_slot is not None else None
                dni_val: float | None = fc_slot.dni_w_m2 if fc_slot is not None else None
                dhi_val: float | None = fc_slot.dhi_w_m2 if fc_slot is not None else None
                try:
                    await asyncio.to_thread(
                        self.storage.upsert_telemetry_15m,
                        cur.start_utc,
                        pv_forecast_raw_w=raw_pv,
                        pv_forecast_da_w=raw_pv,
                        dni_w_m2=dni_val,
                        dhi_w_m2=dhi_val,
                        price_buy_eur=cur.price_buy_eur,
                        price_sell_eur=cur.price_sell_eur,
                        planned_mode=cur.mode.value,
                        reason=cur.reason,
                        planned_charge_w=cur.target_charge_w,
                        planned_discharge_w=cur.target_discharge_w,
                        planned_target_soc_pct=cur.target_soc_pct,
                    )
                except sqlite3.Error as exc:
                    logger.error("SQLite error persisting planned quarter: %s", exc)

            mode_changed = await self._apply_current_command()
            return plan, mode_changed
        finally:
            # Always record planner loop liveness attempt (even on unexpected SQLite/LP errors)
            attempt_now = datetime.now(timezone.utc)
            self.last_plan_attempt_at = attempt_now
            self._last_plan_attempt_mono = time.monotonic()

    async def _apply_current_command(self) -> bool:
        """Apply either manual override or active plan slot to the battery driver.

        Returns `True` if the active mode changed.
        """
        now_utc = datetime.now(timezone.utc)
        if self.override is not None and now_utc >= self.override.until_utc:
            logger.info("Manual override expired -> returning to AUTO")
            self.override = None

        if self.override is not None:
            cmd = ModeCommand(
                mode=self.override.mode,
                charge_power_w=self.override.charge_power_w,
                discharge_power_w=self.override.discharge_power_w,
                target_soc_pct=self.override.target_soc_pct,
                reason="Manual override",
            )
        elif self.latest_plan and self.latest_plan.current_slot:
            slot = self.latest_plan.current_slot
            cmd = ModeCommand(
                mode=slot.mode,
                charge_power_w=slot.target_charge_w,
                discharge_power_w=slot.target_discharge_w,
                target_soc_pct=int(round(slot.target_soc_pct)),
                block_pv_charge=bool(slot.block_pv_charge),
                reason=slot.reason,
            )
        else:
            return False

        return await self._apply_command(cmd)

    async def _apply_command(self, cmd: ModeCommand) -> bool:
        """Apply a concrete ModeCommand to the battery driver and update state/telemetry."""
        now_utc = datetime.now(timezone.utc)
        prev_mode = self.active_mode

        if not self.battery.is_configured:
            self.active_mode = cmd.mode
            actual_label = f"STANDBY:{cmd.mode.value}"
            cur_q = floor_quarter(now_utc)
            try:
                if actual_label != self._persisted_active_mode_label:
                    await asyncio.to_thread(
                        self.storage.set_state, "active_mode", value_text=actual_label, now_utc=now_utc
                    )
                    self._persisted_active_mode_label = actual_label
                if self.active_mode != prev_mode or self._last_actual_mode_quarter != cur_q:
                    await asyncio.to_thread(
                        self.storage.upsert_telemetry_15m, cur_q, actual_mode=actual_label
                    )
                    self._last_actual_mode_quarter = cur_q
            except sqlite3.Error as exc:
                logger.error("SQLite error persisting standby active_mode %s: %s", actual_label, exc)
            return self.active_mode != prev_mode

        try:
            verified_ok, _ = await self.battery.apply_mode(cmd)
        except Exception as exc:
            self._harvest_operational_counters(now_utc)
            if self.battery.consume_drift_circuit_alert():
                logger.critical(
                    "Battery apply failed 3x in a row for %s (%s); "
                    "drift circuit breaker OPEN (60m pause to protect flash/EEPROM).",
                    cmd.mode.value,
                    exc,
                    extra={"event": "modbus_drift_circuit_open"},
                )
            logger.error(
                "Failed to apply battery mode %s: %s",
                cmd.mode.value,
                exc,
                extra={"event": "modbus_write_error"},
            )
            return False

        self._harvest_operational_counters(now_utc)

        if not verified_ok:
            if self.battery.consume_drift_circuit_alert():
                logger.critical(
                    "Battery read-back failed 3x in a row for %s; "
                    "drift circuit breaker OPEN (60m pause to protect flash/EEPROM).",
                    cmd.mode.value,
                    extra={"event": "modbus_drift_circuit_open"},
                )
            else:
                logger.warning(
                    "Battery read-back verification failed for mode %s.",
                    cmd.mode.value,
                    extra={"event": "modbus_verify_error"},
                )
            return False

        self.active_mode = cmd.mode
        actual_label = f"SHADOW:{cmd.mode.value}" if self.settings.modbus.dry_run else cmd.mode.value
        cur_q = floor_quarter(now_utc)
        try:
            if actual_label != self._persisted_active_mode_label:
                await asyncio.to_thread(
                    self.storage.set_state, "active_mode", value_text=actual_label, now_utc=now_utc
                )
                self._persisted_active_mode_label = actual_label
            if self.active_mode != prev_mode or self._last_actual_mode_quarter != cur_q:
                await asyncio.to_thread(
                    self.storage.upsert_telemetry_15m, cur_q, actual_mode=actual_label
                )
                self._last_actual_mode_quarter = cur_q
        except sqlite3.Error as exc:
            logger.error("SQLite error persisting active_mode %s: %s", actual_label, exc)
        if self.active_mode != prev_mode:
            logger.info(
                "Mode changed: %s -> %s (%s)",
                prev_mode.value,
                self.active_mode.value,
                cmd.reason or "planned",
                extra={"event": "mode_change"},
            )
        return self.active_mode != prev_mode

    # ------------------------------------------------------------------
    # Daily Calibration (03:15) & Backup (03:20)
    # ------------------------------------------------------------------
    async def run_daily_calibration(self, *, target_day: str | None = None) -> None:
        now_utc = datetime.now(timezone.utc)
        local_yesterday = (now_utc.astimezone(self.tz).date() - timedelta(days=1)).strftime("%Y-%m-%d")
        day_str = target_day or local_yesterday
        uptime_pct = self.battery.uptime_pct
        balanced_local_day = self._balanced_local_day
        counter_snapshot, counter_ts = self._snapshot_daily_counters(now_utc)
        day_counters = dict(
            counter_snapshot.get(
                day_str, {"modbus_writes": 0, "bms_glitches": 0, "p1_stale_seconds": 0}
            )
        )

        def _do_db_work():
            calibrate_load_profile_w(
                self.storage,
                self.settings.calibration,
                max_discharge_w=self.settings.battery.max_discharge_w,
                tz_name=self.settings.location.timezone,
                latitude=self.settings.location.latitude,
                longitude=self.settings.location.longitude,
                now_utc=now_utc,
            )
            calibrate_usable_capacity_kwh(
                self.storage,
                self.settings.calibration,
                self.settings.battery,
                now_utc=now_utc,
            )
            standby_min_q = 16 if self.settings.modbus.soc_register_mode == "legacy_32104" else 8
            calibrate_standby_loss_w(
                self.storage,
                self.settings.calibration,
                self.settings.battery,
                min_quarters=standby_min_q,
                now_utc=now_utc,
            )
            _, pv_pred, pv_actual, pv_error = calibrate_pv_factor_for_day(
                self.storage,
                self.settings.calibration,
                day_str,
                tz_name=self.settings.location.timezone,
                now_utc=now_utc,
            )
            calibrate_pv_multiplane(
                self.storage,
                self.settings.calibration,
                latitude=self.settings.location.latitude,
                longitude=self.settings.location.longitude,
                tz_name=self.settings.location.timezone,
                pv_planes=self.settings.solar.planes,
                window_days=self.settings.storage.retention_days,
                now_utc=now_utc,
            )
            cal_after = self.storage.load_calibration(self.settings.calibration)
            last_bal_local_day = (
                cal_after.last_full_balance_at.astimezone(self.tz).strftime("%Y-%m-%d")
                if cal_after.last_full_balance_at is not None
                else None
            )
            balanced_full = (balanced_local_day == day_str) or (last_bal_local_day == day_str)
            summary = build_daily_summary(
                self.storage,
                self.settings.calibration,
                day_str,
                pv_pred_kwh=pv_pred,
                pv_actual_kwh=pv_actual,
                pv_error_kwh=pv_error,
                modbus_uptime_pct=uptime_pct,
                balanced_full=balanced_full,
                modbus_writes=day_counters.get("modbus_writes", 0),
                modbus_eeprom_writes=day_counters.get("modbus_eeprom_writes", 0),
                modbus_shadow_writes=day_counters.get("modbus_shadow_writes", 0),
                modbus_errors=day_counters.get("modbus_errors", 0),
                bms_glitches=day_counters.get("bms_glitches", 0),
                p1_stale_seconds=day_counters.get("p1_stale_seconds", 0),
                tz_name=self.settings.location.timezone,
            )
            self.storage.save_daily_counters(counter_snapshot, max_days=3, now_utc=counter_ts)
            pruned = self.storage.prune_old_telemetry(self.settings.storage.retention_days, now_utc=now_utc)
            self.storage.prune_event_log(
                max_rows=self.settings.storage.event_log_max_rows,
                retention_days=self.settings.storage.event_log_retention_days,
                now_utc=now_utc,
            )
            self.storage.wal_checkpoint_truncate()
            return summary, pruned

        summary, pruned = await asyncio.to_thread(_do_db_work)
        self.battery.reset_daily_uptime()
        if self._balanced_local_day == day_str:
            self._balanced_local_day = None
        logger.info(
            "Daily summary %s saved: savings=€%.2f, pv_actual=%.2f/%.2f kWh, modbus_writes=%d, pruned=%d old rows",
            summary.day,
            summary.savings_eur,
            summary.pv_actual_kwh,
            summary.pv_pred_kwh,
            summary.modbus_writes,
            pruned,
            extra={"event": "daily_calibration"},
        )

    async def run_daily_backup(self, *, day_str: str | None = None) -> Path | None:
        """Create a clean WAL-safe SQLite backup (03:20 daily) on a worker thread."""
        tag = day_str or datetime.now(self.tz).strftime("%Y-%m-%d")
        return await asyncio.to_thread(
            self.storage.create_backup,
            backup_dir=self.settings.storage.backup_dir or None,
            day_str=tag,
            retention_days=self.settings.storage.backup_retention_days,
        )

    # ------------------------------------------------------------------
    # Status, Alarms & Schedule Snapshots
    # ------------------------------------------------------------------
    def compute_today_savings(self) -> float:
        now_local = datetime.now(self.tz)
        day_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        rows = self.storage.get_telemetry_range(
            day_start.astimezone(timezone.utc),
            day_end.astimezone(timezone.utc),
        )
        savings, _, _ = compute_savings_eur(rows)
        return round(savings, 2)

    def alarms_dict(self) -> dict[str, bool]:
        battery_unreachable = self._alarm_battery_unreachable
        circuit_breaker_open = bool(self.battery.drift_circuit_open)
        meter_stale = bool(self._p1_stale_alerted)
        epex_fallback = self._alarm_epex_fallback
        planner_error = self._alarm_planner_error
        return {
            "any_active": (
                battery_unreachable
                or circuit_breaker_open
                or meter_stale
                or epex_fallback
                or planner_error
            ),
            "battery_unreachable": battery_unreachable,
            "circuit_breaker_open": circuit_breaker_open,
            "meter_stale": meter_stale,
            "epex_fallback": epex_fallback,
            "planner_error": planner_error,
        }

    def _days_since_balance(self, last_full_balance_at: datetime | None) -> float | None:
        if last_full_balance_at is None:
            return None
        elapsed_d = (datetime.now(timezone.utc) - last_full_balance_at).total_seconds() / 86400.0
        return round(max(0.0, elapsed_d), 1)

    def _active_override(self, now_utc: datetime | None = None) -> ManualOverride | None:
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if self.override is not None and ts_now < self.override.until_utc:
            return self.override
        return None

    def _compute_load_accuracy(
        self,
        load_profile_w: dict[str, float],
        *,
        hours: int,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Compare predicted block load vs. measured net household load (excl. EV) over last `hours`."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        rows = self.storage.get_telemetry_range(ts_now - timedelta(hours=hours), ts_now)
        cal_cfg = self.settings.calibration
        preds: list[float] = []
        actuals: list[float] = []
        for r in rows:
            if r.get("ev_charging"):
                continue
            if (r.get("home_state") or "home") == "away":
                continue
            grid_w = r.get("grid_avg_w")
            if grid_w is None or not math.isfinite(float(grid_w)):
                continue
            ts = _parse_iso(r.get("slot_start"))
            if ts is None:
                continue
            local_hr = ts.astimezone(self.tz).hour
            pv_act = r.get("pv_actual_w")
            pv_raw = r.get("pv_forecast_raw_w")
            if pv_act is not None and math.isfinite(float(pv_act)):
                pv_eff = max(0.0, float(pv_act))
            elif (pv_raw is not None and math.isfinite(float(pv_raw)) and float(pv_raw) < 20.0) or (
                not is_daylight_utc(
                    ts,
                    latitude=self.settings.location.latitude,
                    longitude=self.settings.location.longitude,
                )
            ):
                pv_eff = 0.0
            else:
                continue
            batt_w = r.get("batt_ac_avg_w")
            batt_eff = float(batt_w) if (batt_w is not None and math.isfinite(float(batt_w))) else 0.0
            actual_house_w = float(grid_w) + pv_eff - batt_eff
            if actual_house_w < 50.0:
                continue
            blk = cal_cfg.block_for_hour(local_hr)
            pred_w = float(load_profile_w.get(blk.name, blk.default_w))
            preds.append(pred_w)
            actuals.append(actual_house_w)

        if not preds:
            return {
                "avg_predicted_w": None,
                "avg_actual_w": None,
                "bias_w": None,
                "mae_w": None,
                "quarters_compared": 0,
            }
        n_q = len(preds)
        avg_pred = sum(preds) / n_q
        avg_act = sum(actuals) / n_q
        bias = avg_act - avg_pred
        mae = sum(abs(a - p) for a, p in zip(actuals, preds, strict=True)) / n_q
        return {
            "avg_predicted_w": round(avg_pred, 1),
            "avg_actual_w": round(avg_act, 1),
            "bias_w": round(bias, 1),
            "mae_w": round(mae, 1),
            "quarters_compared": n_q,
        }

    async def read_live_meter(self) -> dict[str, Any] | None:
        """Read fresh 1-second smart-meter snapshot with 1.0s timeout, falling back to cached `latest_p1`.

        Errors/timeouts are logged strictly at DEBUG level so high-frequency `/api/live` polling
        never spams the ring buffer or SQLite `event_log`.
        """
        try:
            reading = await asyncio.wait_for(
                self.meter.read(client=self._http),
                timeout=self.settings.meter.live_timeout_s,
            )
            p1_data = {
                "power_w": reading.power_w,
                "import_w": reading.import_w,
                "export_w": reading.export_w,
                "import_t1_kwh": reading.import_t1_kwh,
                "import_t2_kwh": reading.import_t2_kwh,
                "export_t1_kwh": reading.export_t1_kwh,
                "export_t2_kwh": reading.export_t2_kwh,
                "updated_at": reading.updated_at.isoformat() if reading.updated_at else None,
                "age_s": reading.age_s,
                "stale": reading.stale,
            }
            self.latest_p1 = p1_data
            return p1_data
        except Exception as exc:
            logger.debug("Live meter read fallback to cache: %s", exc)
            if self.latest_p1 is None:
                return None
            cached = dict(self.latest_p1)
            upd = _parse_iso(cached.get("updated_at")) if isinstance(cached.get("updated_at"), str) else None
            if upd is not None:
                age_s = round(max(0.0, (datetime.now(timezone.utc) - upd).total_seconds()), 1)
                cached["age_s"] = age_s
                if age_s > self.settings.p1_bridge.stale_after_s:
                    cached["stale"] = True
            return cached

    def _pv_summary_dict(
        self,
        *,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
        cal: CalibrationSnapshot | None = None,
        today_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Compact solar PV summary (live push, current forecast, today/tomorrow kWh totals)."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts_mono = now_mono if now_mono is not None else time.monotonic()
        live_w = self._fresh_pv_w(now_mono=ts_mono)
        pv_age_s: float | None = None
        if self._latest_pv_mono is not None:
            pv_age_s = round(max(0.0, ts_mono - self._latest_pv_mono), 1)

        pv_factor = (
            cal.pv_factor
            if cal is not None
            else self.storage.load_calibration(self.settings.calibration).pv_factor
        )
        cur_q = floor_quarter(ts_now)
        fc_now_w: float | None = None
        if cur_q in self._pv_forecast:
            fc_now_w = round(max(0.0, self._pv_forecast[cur_q].raw_w * pv_factor), 1)
        elif self.latest_plan is not None and self.latest_plan.slots:
            fc_now_w = round(max(0.0, self.latest_plan.slots[0].pv_pred_w), 1)

        local_today = ts_now.astimezone(self.tz).date()
        local_tomorrow = local_today + timedelta(days=1)
        today_pred_kwh = 0.0
        tomorrow_pred_kwh = 0.0
        for slot_dt, fc_slot in self._pv_forecast.items():
            d_loc = slot_dt.astimezone(self.tz).date()
            if d_loc == local_today:
                today_pred_kwh += max(0.0, fc_slot.raw_w * pv_factor) * 0.25 / 1000.0
            elif d_loc == local_tomorrow:
                tomorrow_pred_kwh += max(0.0, fc_slot.raw_w * pv_factor) * 0.25 / 1000.0

        if today_rows is None:
            day_start_local = datetime(local_today.year, local_today.month, local_today.day, 0, 0, tzinfo=self.tz)
            day_end_local = day_start_local + timedelta(days=1)
            today_rows = self.storage.get_telemetry_range(
                day_start_local.astimezone(timezone.utc),
                day_end_local.astimezone(timezone.utc),
            )
        today_actual_kwh: float | None = None
        act_sum = 0.0
        has_act = False
        for row in today_rows:
            v = row.get("pv_actual_w")
            if v is not None and math.isfinite(float(v)):
                has_act = True
                act_sum += max(0.0, float(v)) * 0.25 / 1000.0
        if has_act:
            today_actual_kwh = round(act_sum, 2)

        configured_kwp = round(sum(max(0.0, p.kwp) for p in self.settings.solar.planes), 2)
        return {
            "configured_kwp": configured_kwp,
            "live_w": round(live_w, 1) if live_w is not None else None,
            "age_s": pv_age_s,
            "forecast_now_w": fc_now_w,
            "today_pred_kwh": round(today_pred_kwh, 2),
            "today_actual_kwh": today_actual_kwh,
            "tomorrow_pred_kwh": round(tomorrow_pred_kwh, 2),
            "pv_factor": round(pv_factor, 4),
        }

    @staticmethod
    def _today_summary_dict(today_rows: list[dict[str, Any]]) -> dict[str, float]:
        """Compute today's cumulative energy & savings totals from local-day `telemetry_15m` rows."""
        savings, charged_kwh, discharged_kwh = compute_savings_eur(today_rows)
        pv_kwh = 0.0
        grid_import_kwh = 0.0
        grid_export_kwh = 0.0
        for row in today_rows:
            pv_v = row.get("pv_actual_w")
            if pv_v is not None and math.isfinite(float(pv_v)):
                pv_kwh += max(0.0, float(pv_v)) * 0.25 / 1000.0
            grid_v = row.get("grid_avg_w")
            if grid_v is not None and math.isfinite(float(grid_v)):
                g = float(grid_v)
                if g >= 0.0:
                    grid_import_kwh += g * 0.25 / 1000.0
                else:
                    grid_export_kwh += (-g) * 0.25 / 1000.0
        return {
            "charged_kwh": round(charged_kwh, 2),
            "discharged_kwh": round(discharged_kwh, 2),
            "pv_kwh": round(pv_kwh, 2),
            "grid_import_kwh": round(grid_import_kwh, 2),
            "grid_export_kwh": round(grid_export_kwh, 2),
            "savings_eur": round(savings, 2),
        }

    def _curtail_pv_recommended(
        self,
        *,
        grid_w: float | None,
        is_sim: bool,
        batt_ac_w: float,
        soc_pct: float | None,
    ) -> bool:
        """Return True when exporting PV overflow at a negative export price (full battery or >100 W grid export)."""
        if self.active_mode == BatteryMode.EXPORT:
            return False
        if self.latest_plan is None or self.latest_plan.current_slot is None:
            return False
        if self.latest_plan.current_slot.price_sell_eur >= 0.0:
            return False
        eff_grid_w = (grid_w + batt_ac_w) if (is_sim and grid_w is not None) else grid_w
        full_battery = soc_pct is not None and soc_pct >= (
            self.settings.battery.max_soc_pct - self.settings.planner.curtail_full_soc_margin_pct
        )
        exporting_overflow = (
            eff_grid_w is not None and eff_grid_w < -self.settings.planner.curtail_export_threshold_w
        )
        return bool(full_battery or exporting_overflow)

    def _battery_status_dict(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """Unified battery telemetry snapshot shared by `/api/live` and `/api/status`."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        tel = self.latest_telemetry
        batt_age_s: float | None = None
        if tel is not None:
            batt_age_s = round(max(0.0, (ts_now - tel.timestamp).total_seconds()), 1)
        return {
            "type": self.settings.battery.type,
            "configured": self.battery.is_configured,
            "simulated": bool(getattr(self.battery.capabilities, "is_simulated", False)),
            "min_soc_pct": self.settings.battery.min_soc_pct,
            "max_soc_pct": self.settings.battery.max_soc_pct,
            "usable_capacity_kwh": self.settings.battery.usable_capacity_kwh,
            "max_charge_w": self.settings.battery.max_charge_w,
            "max_discharge_w": self.settings.battery.max_discharge_w,
            "charge_low_tier_w": self.settings.battery.charge_low_tier_w,
            "charge_high_tier_rte_penalty": self.settings.battery.charge_high_tier_rte_penalty,
            "discharge_low_tier_w": self.settings.battery.discharge_low_tier_w,
            "discharge_high_tier_rte_penalty": self.settings.battery.discharge_high_tier_rte_penalty,
            "soc_pct": tel.soc_filtered_pct if tel else None,
            "soc_raw_pct": tel.soc_raw_pct if tel else None,
            "ac_power_w": tel.ac_power_w if tel else None,
            "voltage_v": tel.battery_voltage_v if tel else None,
            "total_charge_kwh": tel.total_charge_kwh if tel else None,
            "total_discharge_kwh": tel.total_discharge_kwh if tel else None,
            "last_poll_utc": tel.timestamp.isoformat() if tel else None,
            "age_s": batt_age_s,
            "modbus_uptime_pct": self.battery.uptime_pct,
            "circuit_breaker_open": self.battery.drift_circuit_open,
        }

    async def live_dict(self) -> dict[str, Any]:
        """Fast 1.5s live dashboard payload: fresh 1s meter + RAM-cached battery (ZERO extra Modbus polls!)."""
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        p1 = await self.read_live_meter()
        tel = self.latest_telemetry
        active_ov = self._active_override(now_utc)
        pv_w = self._fresh_pv_w(now_mono=now_mono)

        grid_w: float | None = (
            float(p1["power_w"])
            if (isinstance(p1, dict) and p1.get("power_w") is not None and math.isfinite(float(p1["power_w"])))
            else None
        )
        is_sim = bool(getattr(self.battery.capabilities, "is_simulated", False))
        batt_ac_w: float = float(tel.ac_power_w) if tel is not None else 0.0
        home_net_load_w: float | None = None
        simulated_grid_w: float | None = None
        if grid_w is not None:
            if is_sim:
                # Real P1 does not physically include the virtual battery, so house load is grid_w (+ pv_w)
                raw_home = (grid_w + pv_w) if pv_w is not None else max(0.0, grid_w)
                home_net_load_w = round(raw_home, 1)
                simulated_grid_w = round(grid_w + batt_ac_w, 1)
            elif pv_w is not None:
                home_net_load_w = round(grid_w + pv_w - batt_ac_w, 1)
            else:
                home_net_load_w = round(max(0.0, grid_w - batt_ac_w), 1)

        pv_charge_w = self._compute_pv_charge_w(
            batt_ac_w=batt_ac_w,
            grid_w=grid_w,
            pv_w=pv_w,
            is_sim=is_sim,
        )
        pv_charging = pv_charge_w > 25.0

        pv_summary = await asyncio.to_thread(self._pv_summary_dict, now_utc=now_utc, now_mono=now_mono)

        return {
            "timestamp_utc": now_utc.isoformat(),
            "timezone": self.settings.location.timezone,
            "dry_run": self.settings.modbus.dry_run,
            "webhook_secret_configured": bool(self.settings.api.webhook_secret),
            "active_mode": self.active_mode.value,
            "block_pv_charge": bool(
                self.override is None
                and self.latest_plan is not None
                and self.latest_plan.current_slot is not None
                and self.latest_plan.current_slot.block_pv_charge
            ),
            "pv_charging": pv_charging,
            "pv_charge_w": pv_charge_w,
            "marginal_energy_value_eur_kwh": (
                self.latest_plan.marginal_energy_value_eur_kwh
                if self.latest_plan is not None
                else None
            ),
            "curtail_pv_recommended": self._curtail_pv_recommended(
                grid_w=grid_w,
                is_sim=is_sim,
                batt_ac_w=batt_ac_w,
                soc_pct=tel.soc_filtered_pct if tel is not None else None,
            ),
            "ev_charging": self.ev_charging,
            "ev_power_w": self.ev_power_w,
            "home_state": self.home_state,
            "home_state_until_utc": (
                self.home_state_until_utc.isoformat() if self.home_state_until_utc else None
            ),
            "override_active": active_ov is not None,
            "override": (
                {
                    "mode": active_ov.mode.value,
                    "until_utc": active_ov.until_utc.isoformat(),
                }
                if active_ov
                else None
            ),
            "circuit_breaker_open": self.battery.drift_circuit_open,
            "alarms": self.alarms_dict(),
            "p1": p1,
            "simulated_grid_w": simulated_grid_w,
            "latest_pv_w": pv_w,
            "pv": pv_summary,
            "home_net_load_w": home_net_load_w,
            "home_load_includes_pv": pv_w is not None,
            "battery": self._battery_status_dict(now_utc=now_utc),
        }

    def status_dict(self) -> dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        cal = self.storage.load_calibration(self.settings.calibration)
        days_since_bal = self._days_since_balance(cal.last_full_balance_at)
        active_ov = self._active_override(now_utc)
        cal_cfg = self.settings.calibration
        calibrated_blocks = sorted(self.storage.load_calibrated_block_names())
        local_today = now_utc.astimezone(self.tz).date()
        day_start_local = datetime(local_today.year, local_today.month, local_today.day, 0, 0, tzinfo=self.tz)
        day_end_local = day_start_local + timedelta(days=1)
        today_rows = self.storage.get_telemetry_range(
            day_start_local.astimezone(timezone.utc),
            day_end_local.astimezone(timezone.utc),
        )
        today_summary = self._today_summary_dict(today_rows)
        return {
            "dry_run": self.settings.modbus.dry_run,
            "webhook_secret_configured": bool(self.settings.api.webhook_secret),
            "active_mode": self.active_mode.value,
            "block_pv_charge": bool(
                self.override is None
                and self.latest_plan is not None
                and self.latest_plan.current_slot is not None
                and self.latest_plan.current_slot.block_pv_charge
            ),
            "ev_charging": self.ev_charging,
            "ev_power_w": self.ev_power_w,
            "home_state": self.home_state,
            "home_state_until_utc": (
                self.home_state_until_utc.isoformat() if self.home_state_until_utc else None
            ),
            "override_active": active_ov is not None,
            "override": (
                {
                    "mode": active_ov.mode.value,
                    "until_utc": active_ov.until_utc.isoformat(),
                }
                if active_ov
                else None
            ),
            "circuit_breaker_open": self.battery.drift_circuit_open,
            "days_since_balance": days_since_bal,
            "alarms": self.alarms_dict(),
            "battery": self._battery_status_dict(now_utc=now_utc),
            "p1": self.latest_p1,
            "pv": self._pv_summary_dict(now_utc=now_utc, cal=cal, today_rows=today_rows),
            "today": today_summary,
            "marginal_energy_value_eur_kwh": (
                self.latest_plan.marginal_energy_value_eur_kwh
                if self.latest_plan is not None
                else None
            ),
            "expected_solar_spill_today_kwh": (
                self.latest_plan.expected_solar_spill_today_kwh
                if self.latest_plan is not None
                else 0.0
            ),
            "curtail_pv_recommended": self._curtail_pv_recommended(
                grid_w=(
                    float(self.latest_p1["power_w"])
                    if (
                        isinstance(self.latest_p1, dict)
                        and self.latest_p1.get("power_w") is not None
                        and math.isfinite(float(self.latest_p1["power_w"]))
                    )
                    else None
                ),
                is_sim=bool(getattr(self.battery.capabilities, "is_simulated", False)),
                batt_ac_w=float(self.latest_telemetry.ac_power_w) if self.latest_telemetry is not None else 0.0,
                soc_pct=self.latest_telemetry.soc_filtered_pct if self.latest_telemetry is not None else None,
            ),
            "calibration": {
                "base_load_w": cal.base_load_w,
                "load_profile_w": cal.load_profile_w,
                "load_profile_coverable_w": cal.load_profile_coverable_w,
                "load_profile_quantiles": cal.load_profile_quantiles,
                "hourly_profile_active": bool(cal.load_profile_hourly_w),
                "away_base_load_w": cal.away_base_load_w,
                "block_defaults_w": {b.name: float(b.default_w) for b in cal_cfg.load_profile_blocks},
                "block_bounds_w": {b.name: [float(b.min_w), float(b.max_w)] for b in cal_cfg.load_profile_blocks},
                "block_hours": {b.name: [b.start_hour, b.end_hour] for b in cal_cfg.load_profile_blocks},
                "calibrated_blocks": calibrated_blocks,
                "accuracy": {
                    "last_24h": self._compute_load_accuracy(cal.load_profile_w, hours=24),
                    "last_7d": self._compute_load_accuracy(cal.load_profile_w, hours=168),
                },
                "pv_factor": cal.pv_factor,
                "pv_multiplane": cal.pv_multiplane,
                "measured_rte": cal.measured_rte,
                "measured_rte_pct": round(cal.measured_rte * 100.0, 1),
                "measured_usable_kwh": cal.measured_usable_kwh,
                "measured_standby_loss_w": cal.measured_standby_loss_w,
                "last_bms_drift_pct": cal.last_bms_drift_pct,
                "last_bms_drift_at": cal.last_bms_drift_at.isoformat() if cal.last_bms_drift_at else None,
                "last_full_balance_at": cal.last_full_balance_at.isoformat()
                if cal.last_full_balance_at
                else None,
                "days_since_balance": days_since_bal,
            },
            "modbus_health": self._build_modbus_health_dict(now_utc=now_utc),
            "savings_today_eur": today_summary["savings_eur"],
            "tomorrow_prices_available": self._tomorrow_available,
            "timezone": self.settings.location.timezone,
        }

    def _build_modbus_health_dict(self, *, now_utc: datetime) -> dict[str, Any]:
        """Build live + persisted Modbus write endurance (RAM vs. EEPROM vs. shadow) & error time-series."""
        local_day = self._harvest_operational_counters(now_utc)
        bucket = self._ensure_counter_bucket(local_day)

        # 1. Last 24h per 15-minute quarter (SQLite + live in-memory current quarter)
        q_rows = self.storage.get_recent_modbus_quarters(hours=24, now_utc=now_utc)
        by_slot: dict[str, dict[str, Any]] = {r["slot_start"]: dict(r) for r in q_rows}
        if self._accumulator is not None:
            cur_key = self._accumulator.slot_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cur = by_slot.get(
                cur_key,
                {
                    "slot_start": cur_key,
                    "writes": 0,
                    "eeprom_writes": 0,
                    "shadow_writes": 0,
                    "errors": 0,
                },
            )
            cur["writes"] = int(cur["writes"]) + int(self._accumulator.modbus_writes)
            cur["eeprom_writes"] = int(cur["eeprom_writes"]) + int(self._accumulator.modbus_eeprom_writes)
            cur["shadow_writes"] = int(cur["shadow_writes"]) + int(self._accumulator.modbus_shadow_writes)
            cur["errors"] = int(cur["errors"]) + int(self._accumulator.modbus_errors)
            by_slot[cur_key] = cur
        quarters_24h = [by_slot[k] for k in sorted(by_slot.keys())[-96:]]

        # 2. Last 14 days (SQLite daily_summary + live today)
        summaries = self.storage.get_recent_daily_summaries(days=14)
        by_day: dict[str, dict[str, Any]] = {
            s.day: {
                "day": s.day,
                "writes": int(s.modbus_writes),
                "eeprom_writes": int(s.modbus_eeprom_writes),
                "shadow_writes": int(s.modbus_shadow_writes),
                "errors": int(s.modbus_errors),
                "bms_glitches": int(s.bms_glitches),
                "uptime_pct": float(s.modbus_uptime_pct),
            }
            for s in summaries
        }
        by_day[local_day] = {
            "day": local_day,
            "writes": int(bucket["modbus_writes"]),
            "eeprom_writes": int(bucket["modbus_eeprom_writes"]),
            "shadow_writes": int(bucket["modbus_shadow_writes"]),
            "errors": int(bucket["modbus_errors"]),
            "bms_glitches": int(bucket["bms_glitches"]),
            "uptime_pct": float(self.battery.uptime_pct),
        }
        days_14d = [by_day[k] for k in sorted(by_day.keys())[-14:]]

        return {
            "today": {
                "writes": int(bucket["modbus_writes"]),
                "eeprom_writes": int(bucket["modbus_eeprom_writes"]),
                "ram_writes": int(bucket["modbus_ram_writes"]),
                "shadow_writes": int(bucket["modbus_shadow_writes"]),
                "errors": int(bucket["modbus_errors"]),
                "poll_errors": int(bucket["poll_errors"]),
                "write_errors": int(bucket["write_errors"]),
                "readback_errors": int(bucket["readback_errors"]),
                "drift_events": int(bucket["drift_events"]),
                "bms_glitches": int(bucket["bms_glitches"]),
                "uptime_pct": float(self.battery.uptime_pct),
                "circuit_breaker_open": bool(self.battery.drift_circuit_open),
                "ota_active": bool(getattr(self.battery, "ota_active", False)),
            },
            "quarters_24h": quarters_24h,
            "days_14d": days_14d,
        }

    def _restore_override_state_sync(self, *, now_utc: datetime | None = None) -> None:
        """Restore non-expired ManualOverride from SQLite across container restarts (VP-L1)."""
        raw = self.storage.get_state_text("override_json")
        if not raw:
            return
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        try:
            data = json.loads(raw)
            until = datetime.fromisoformat(str(data["until_utc"]).replace("Z", "+00:00")).astimezone(timezone.utc)
            if ts_now >= until:
                self.storage.set_state("override_json", value_text=None, now_utc=ts_now)
                return
            self.override = ManualOverride(
                mode=BatteryMode(str(data["mode"])),
                until_utc=until,
                charge_power_w=int(data["charge_power_w"]),
                discharge_power_w=int(data["discharge_power_w"]),
                target_soc_pct=int(data["target_soc_pct"]),
                forced=bool(data.get("forced", False)),
            )
            logger.info(
                "Restored active manual override from SQLite: %s until %s",
                self.override.mode.value,
                self.override.until_utc.isoformat(),
                extra={"event": "manual_override"},
            )
        except Exception as exc:
            logger.warning("Ignoring corrupt persisted override_json in SQLite: %s", exc)
            self.storage.set_state("override_json", value_text=None, now_utc=ts_now)

    def _compute_pv_charge_w(
        self,
        *,
        batt_ac_w: float,
        grid_w: float | None,
        pv_w: float | None,
        is_sim: bool,
    ) -> float:
        pv_charge_w = 0.0
        if batt_ac_w > 25.0:
            if self.active_mode == BatteryMode.CHARGE:
                # During Force Charge, only the portion not drawn from grid import comes from PV surplus
                if grid_w is not None:
                    eff_grid_w = (grid_w + batt_ac_w) if is_sim else grid_w
                    pv_charge_w = max(0.0, batt_ac_w - max(0.0, eff_grid_w))
                elif pv_w is not None:
                    pv_charge_w = min(batt_ac_w, max(0.0, pv_w))
                if pv_w is not None:
                    pv_charge_w = min(pv_charge_w, max(0.0, pv_w))
            else:
                # In DISCHARGE / HOLD / EV_PAUSE (Self-Consumption), charging is purely PV surplus
                pv_charge_w = min(batt_ac_w, max(0.0, pv_w)) if pv_w is not None else batt_ac_w
        return round(max(0.0, pv_charge_w), 1)

    def schedule_dict(self) -> dict[str, Any]:
        """Single-request payload for `/api/schedule` and the Homey `/schedule` dashboard widget."""
        cal = self.storage.load_calibration(self.settings.calibration)
        tel = self.latest_telemetry
        days_since_bal = self._days_since_balance(cal.last_full_balance_at)
        active_ov = self._active_override()
        is_sim = bool(getattr(self.battery.capabilities, "is_simulated", False))
        batt_ac_w = float(tel.ac_power_w) if tel is not None else 0.0
        grid_w = (
            float(self.latest_p1["power_w"])
            if (
                isinstance(self.latest_p1, dict)
                and self.latest_p1.get("power_w") is not None
                and math.isfinite(float(self.latest_p1["power_w"]))
            )
            else None
        )
        pv_w = self._fresh_pv_w(now_mono=time.monotonic())
        pv_charge_w = self._compute_pv_charge_w(
            batt_ac_w=batt_ac_w,
            grid_w=grid_w,
            pv_w=pv_w,
            is_sim=is_sim,
        )
        plan_dict = (
            self.latest_plan.to_dict()
            if self.latest_plan is not None
            else (self.storage.load_last_plan() or {"slots": []})
        )
        return {
            **plan_dict,
            "dry_run": self.settings.modbus.dry_run,
            "webhook_secret_configured": bool(self.settings.api.webhook_secret),
            "active_mode": self.active_mode.value,
            "block_pv_charge": bool(
                self.override is None
                and self.latest_plan is not None
                and self.latest_plan.current_slot is not None
                and self.latest_plan.current_slot.block_pv_charge
            ),
            "pv_charging": pv_charge_w > 25.0,
            "pv_charge_w": pv_charge_w,
            "curtail_pv_recommended": self._curtail_pv_recommended(
                grid_w=grid_w,
                is_sim=is_sim,
                batt_ac_w=batt_ac_w,
                soc_pct=tel.soc_filtered_pct if tel is not None else None,
            ),
            "timezone": self.settings.location.timezone,
            "ev_charging": self.ev_charging,
            "home_state": self.home_state,
            "home_state_until_utc": (
                self.home_state_until_utc.isoformat() if self.home_state_until_utc else None
            ),
            "override_active": active_ov is not None,
            "override": (
                {
                    "mode": active_ov.mode.value,
                    "until_utc": active_ov.until_utc.isoformat(),
                }
                if active_ov
                else None
            ),
            "circuit_breaker_open": self.battery.drift_circuit_open,
            "load_profile_w": cal.load_profile_w,
            "days_since_balance": days_since_bal,
            "battery": {
                "simulated": bool(getattr(self.battery.capabilities, "is_simulated", False)),
                "soc_pct": tel.soc_filtered_pct if tel else None,
                "ac_power_w": tel.ac_power_w if tel else None,
                "min_soc_pct": self.settings.battery.min_soc_pct,
                "max_soc_pct": self.settings.battery.max_soc_pct,
                "usable_capacity_kwh": self.settings.battery.usable_capacity_kwh,
                "max_charge_w": self.settings.battery.max_charge_w,
                "max_discharge_w": self.settings.battery.max_discharge_w,
                "charge_low_tier_w": self.settings.battery.charge_low_tier_w,
                "charge_high_tier_rte_penalty": self.settings.battery.charge_high_tier_rte_penalty,
                "discharge_low_tier_w": self.settings.battery.discharge_low_tier_w,
                "discharge_high_tier_rte_penalty": self.settings.battery.discharge_high_tier_rte_penalty,
            },
            "pv": self._pv_summary_dict(cal=cal),
            "calibration": {
                "base_load_w": cal.base_load_w,
                "away_base_load_w": cal.away_base_load_w,
                "load_profile_w": cal.load_profile_w,
                "load_profile_coverable_w": cal.load_profile_coverable_w,
                "load_profile_quantiles": cal.load_profile_quantiles,
                "hourly_profile_active": bool(cal.load_profile_hourly_w),
                "pv_factor": cal.pv_factor,
                "pv_multiplane": cal.pv_multiplane,
                "measured_rte_pct": round(cal.measured_rte * 100.0, 1),
                "measured_usable_kwh": cal.measured_usable_kwh,
                "measured_standby_loss_w": cal.measured_standby_loss_w,
                "last_bms_drift_pct": cal.last_bms_drift_pct,
            },
            "savings_today_eur": self.compute_today_savings(),
        }

    def health_check(
        self,
        *,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Real loop-liveness check (monotonic): uses `last_poll_attempt_at` (NOT Modbus success!)."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts_mono = now_mono if now_mono is not None else time.monotonic()
        dead_tasks = [t.get_name() for t in self._tasks if t.done()]
        tasks_ok = len(dead_tasks) == 0

        if now_utc is None and self._last_poll_attempt_mono is not None:
            poll_age_s: float | None = round(max(0.0, ts_mono - self._last_poll_attempt_mono), 1)
        else:
            ref_poll = self.last_poll_attempt_at or self.last_poll_at
            poll_age_s = round((ts_now - ref_poll).total_seconds(), 1) if ref_poll is not None else None

        ref_plan_mono = (
            self._last_plan_attempt_mono
            if self._last_plan_attempt_mono is not None
            else self._last_plan_at_mono
        )
        if now_utc is None and ref_plan_mono is not None:
            plan_age_s: float | None = round(max(0.0, ts_mono - ref_plan_mono), 1)
        else:
            ref_plan = self.last_plan_attempt_at or self.last_plan_at
            plan_age_s = round((ts_now - ref_plan).total_seconds(), 1) if ref_plan is not None else None

        if now_utc is None and self._started_mono is not None:
            in_grace = (ts_mono - self._started_mono) < 120.0
        else:
            in_grace = (
                self._started_at is not None
                and (ts_now - self._started_at).total_seconds() < 120.0
            )

        max_poll_age_s = max(120.0, 4.0 * float(self.settings.modbus.poll_interval_s))
        if self._started_at is not None or self._started_mono is not None or self._tasks:
            poll_ok = (poll_age_s is not None and 0.0 <= poll_age_s < max_poll_age_s) or in_grace
            plan_ok = (plan_age_s is not None and 0.0 <= plan_age_s < 1500.0) or in_grace
        else:
            # Lifecycle not started (e.g. unit tests with manage_lifecycle=False):
            # still fail if explicit stale timestamps were recorded.
            poll_ok = poll_age_s is None or (0.0 <= poll_age_s < max_poll_age_s)
            plan_ok = plan_age_s is None or (0.0 <= plan_age_s < 1500.0)

        healthy = tasks_ok and poll_ok and plan_ok
        return healthy, {
            "status": "ok" if healthy else "unhealthy",
            "dry_run": self.settings.modbus.dry_run,
            "active_mode": self.active_mode.value,
            "has_plan": self.latest_plan is not None,
            "has_telemetry": self.latest_telemetry is not None,
            "tasks_ok": tasks_ok,
            "dead_tasks": dead_tasks,
            "poll_age_s": poll_age_s,
            "last_poll_attempt_age_s": poll_age_s,
            "last_poll_success_utc": self.last_poll_success_at.isoformat() if self.last_poll_success_at else None,
            "plan_age_s": plan_age_s,
            "last_plan_attempt_age_s": plan_age_s,
            "last_plan_success_utc": self.last_plan_at.isoformat() if self.last_plan_at else None,
            "in_startup_grace": in_grace,
            "modbus_drift_circuit_open": self.battery.drift_circuit_open,
        }

    def check_watchdog_stall(self, *, now_mono: float | None = None) -> bool:
        """Evaluate loop liveness for the internal watchdog.

        Sends SIGTERM if loops remain stalled beyond `_watchdog_restart_after_s` (300s) so
        Docker `restart: unless-stopped` actually recovers a hung process (since Docker does NOT
        restart `unhealthy` containers on its own). Based strictly on `last_poll_attempt_at`
        (loop liveness), NOT Modbus connectivity, so a powered-off Marstek never causes crash-loops.
        """
        ts_mono = now_mono if now_mono is not None else time.monotonic()
        healthy, info = self.health_check(now_mono=ts_mono)
        if healthy or info["in_startup_grace"]:
            self._unhealthy_since_mono = None
            return False

        if self._unhealthy_since_mono is None:
            self._unhealthy_since_mono = ts_mono
            logger.warning("Internal watchdog detected stalled loop state: %s", info)
            return False

        stalled_s = ts_mono - self._unhealthy_since_mono
        if stalled_s + 1e-9 >= self._watchdog_restart_after_s:
            logger.critical(
                "Internal watchdog: VenusPilot remained unhealthy for %.0fs (>= %.0fs; %s); "
                "sending SIGTERM for clean Docker restart",
                stalled_s,
                self._watchdog_restart_after_s,
                info,
            )
            os.kill(os.getpid(), signal.SIGTERM)
            return True
        return False

    async def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
                except asyncio.TimeoutError:
                    self.check_watchdog_stall()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in _watchdog_loop: %s", exc)
                await asyncio.sleep(5.0)

    # ------------------------------------------------------------------
    # Background loops
    # ------------------------------------------------------------------
    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=float(self.settings.modbus.poll_interval_s),
                    )
                except asyncio.TimeoutError:
                    await self._safe_run("poll_once", self.poll_once)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in _poll_loop: %s", exc)
                await asyncio.sleep(5.0)

    async def _quarter_planner_loop(self) -> None:
        """Run planner cleanly at :00/:15/:30/:45 + 3s."""
        while not self._stop_event.is_set():
            try:
                now = datetime.now(timezone.utc)
                next_q = floor_quarter(now) + timedelta(minutes=15, seconds=3)
                wait_s = max(1.0, (next_q - now).total_seconds())
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    await self._safe_run("replan_and_apply", self.replan_and_apply)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in _quarter_planner_loop: %s", exc)
                await asyncio.sleep(5.0)

    async def _daily_maintenance_loop(self) -> None:
        """Run daily calibration+summary at 03:15 local and WAL-safe backup at 03:20 local."""
        while not self._stop_event.is_set():
            try:
                local_now = datetime.now(self.tz)
                today_key = local_now.strftime("%Y-%m-%d")

                cal_min_of_day = (
                    self.settings.storage.daily_maintenance_hour * 60
                    + self.settings.storage.daily_maintenance_minute
                )
                now_min_of_day = local_now.hour * 60 + local_now.minute
                past_cal = now_min_of_day >= cal_min_of_day
                if past_cal and self._last_calibration_day != today_key:
                    if await self._safe_run("daily_calibration", self.run_daily_calibration):
                        self._last_calibration_day = today_key
                        try:
                            await asyncio.to_thread(
                                self.storage.set_state, "last_calibration_day", value_text=today_key
                            )
                        except sqlite3.Error as exc:
                            logger.error("SQLite error saving last_calibration_day: %s", exc)

                past_backup = now_min_of_day >= min(23 * 60 + 59, cal_min_of_day + 5)
                if past_backup and self._last_backup_day != today_key:
                    if await self._safe_run(
                        "daily_backup",
                        lambda day=today_key: self.run_daily_backup(day_str=day),
                    ):
                        self._last_backup_day = today_key
                        try:
                            await asyncio.to_thread(
                                self.storage.set_state, "last_backup_day", value_text=today_key
                            )
                        except sqlite3.Error as exc:
                            logger.error("SQLite error saving last_backup_day: %s", exc)

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in _daily_maintenance_loop: %s", exc)
                await asyncio.sleep(5.0)
