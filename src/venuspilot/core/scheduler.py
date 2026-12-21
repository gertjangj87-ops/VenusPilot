"""Async runtime orchestrator for VenusPilot.

Coordinates:
- 30s Modbus TCP + P1-bridge + optional live PV polling & 15-min bucket aggregation
- :00/:15/:30/:45 + 3s strategic LP planning & Modbus mode switching
- Immediate EV_PAUSE on `charging: true`, debounced release (30-60s) on `charging: false`
- 03:10 local Homey 7d Insights sync -> 03:15 local calibration & daily mirror summary
- 60s (and immediate on mode-change) Homey AVD pushes
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import signal
import sqlite3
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
from venuspilot.adapters.registry import (
    create_battery_driver,
    create_meter_provider,
    create_price_provider,
    create_smarthome_adapter,
    create_solar_provider,
)
from venuspilot.adapters.smarthome.base import SmartHomeAdapter
from venuspilot.adapters.solar.base import SolarProvider
from venuspilot.core.calibration import (
    build_daily_summary,
    calibrate_load_profile_w,
    calibrate_measured_rte,
    calibrate_pv_factor_for_day,
    compute_savings_eur,
)
from venuspilot.core.config import Settings
from venuspilot.core.logging_utils import (
    EVENT_LOG_MAX_ROWS,
    EVENT_LOG_RETENTION_DAYS,
    RingBufferLogHandler,
    attach_ring_buffer_handler,
    detach_ring_buffer_handler,
)
from venuspilot.core.models import (
    BatteryMode,
    BatteryTelemetry,
    PlanResult,
    PriceSlot,
    PvForecastSlot,
    StatusSnapshot,
)
from venuspilot.core.planner import (
    _dedup_finite_reference_slots,
    _normalize_contiguous_slots,
    build_plan,
)
from venuspilot.core.safety import ModeCommand
from venuspilot.core.storage import Storage, _parse_iso

# Standard Force Mode stop value (0) for hardware auto-reset checks
FORCE_MODE_STOP = 0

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
) -> float | None:
    """Compute exact quarter-hour average grid power (W) from DSMR kWh counter delta.

    Uses `delta_kwh * 3_600_000 / elapsed_s` ONLY when counters span a valid quarter
    (`720 <= elapsed_s <= 960`) and `|delta_kwh| <= 10.0`; otherwise falls back cleanly to 30s samples.
    """
    if (
        start_net_kwh is not None
        and end_net_kwh is not None
        and 720.0 <= elapsed_s <= max_elapsed_s
    ):
        delta_kwh = end_net_kwh - start_net_kwh
        if abs(delta_kwh) <= 10.0:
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
    ) -> None:
        if (
            not self.grid_samples
            and not self.pv_samples
            and not self.batt_ac_samples
            and self.soc_end is None
            and self.start_net_meter_kwh is None
        ):
            return
        if final:
            expected_end = self.slot_start + timedelta(minutes=15)
            use_closing = closing_net_meter_kwh is not None
            if use_closing and closing_ts is not None:
                # Outage guard: closing meter reading MUST lie within ±90s of quarter boundary!
                if abs((closing_ts - expected_end).total_seconds()) > 90.0:
                    logger.warning(
                        "Discarding post-outage closing meter reading for %s (closing_ts=%s >90s from %s); "
                        "falling back to 30s samples",
                        self.slot_start.isoformat(),
                        closing_ts.isoformat(),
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
            grid_avg_w = compute_grid_avg_w_from_counters(
                self.start_net_meter_kwh,
                end_kwh,
                self.grid_samples,
                elapsed_s=elapsed_s,
            )
        else:
            grid_avg_w = self._avg(self.grid_samples)

        storage.upsert_telemetry_15m(
            self.slot_start,
            grid_avg_w=grid_avg_w,
            pv_actual_w=self._avg(self.pv_samples),
            batt_ac_avg_w=self._avg(self.batt_ac_samples),
            soc_start_pct=self.soc_start,
            soc_end_pct=self.soc_end,
            chg_kwh_counter=self.chg_kwh_counter,
            dis_kwh_counter=self.dis_kwh_counter,
            ev_charging=self.ev_seen,
        )


class OverrideConflictError(Exception):
    """Raised when a manual CHARGE override conflicts with active EV grid-charge protection."""


@dataclass
class ManualOverride:
    mode: BatteryMode
    until_utc: datetime
    charge_power_w: int = 0
    discharge_power_w: int = 0
    target_soc_pct: int = 100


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
        smarthome: SmartHomeAdapter | None = None,
        modbus: BatteryDriver | None = None,
        homey: SmartHomeAdapter | None = None,
        http_client: httpx.AsyncClient | None = None,
        log_handler: RingBufferLogHandler | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage or Storage(settings.storage.db_path)
        self.log_handler: RingBufferLogHandler = log_handler or RingBufferLogHandler()
        self.log_handler.register_secrets(settings.api.webhook_secret, settings.homey.api_key)
        self.log_handler.attach_storage(self.storage)
        attach_ring_buffer_handler(self.log_handler, logger_name="venuspilot")
        self._http = http_client or httpx.AsyncClient(timeout=15.0)
        self._owns_http = http_client is None
        self.battery: BatteryDriver = battery or modbus or create_battery_driver(settings)
        self.modbus = self.battery  # Backwards-compatible alias
        self.prices: PriceProvider = prices or create_price_provider(settings)
        self.solar: SolarProvider = solar or create_solar_provider(settings)
        self.meter: MeterProvider = meter or create_meter_provider(settings)
        self.smarthome: SmartHomeAdapter = (
            smarthome or homey or create_smarthome_adapter(settings, client=http_client)
        )
        self.homey = self.smarthome  # Backwards-compatible alias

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
        self._last_ev_fallback_poll_mono: float | None = None
        self._last_ev_idle_poll_mono: float | None = None
        self.override: ManualOverride | None = None

        # Restore persisted 100%-balance timeout progress across restarts
        persisted_bal_s = self.storage.get_state_num("balance_high_soc_elapsed_s", 0.0)
        if persisted_bal_s > 0.0:
            self.modbus.balance_monitor.restore_high_soc_elapsed_s(persisted_bal_s)
        self._persisted_balance_elapsed_s: float = persisted_bal_s
        self._persisted_active_mode_label: str | None = self.storage.get_state_text("active_mode")
        self._last_actual_mode_quarter: datetime | None = None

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
        self._watchdog_restart_after_s: float = 300.0
        self._fetch_lock = asyncio.Lock()
        self._plan_lock = asyncio.Lock()
        self._ev_release_task: asyncio.Task[None] | None = None
        self._accumulator = QuarterAccumulator(slot_start=floor_quarter(datetime.now(timezone.utc)))
        self._p1_stale_since_mono: float | None = None
        self._last_p1_stale_tick_mono: float | None = None
        self._p1_stale_alerted: bool = False
        self._daily_counters: dict[str, dict[str, int]] = self.storage.load_daily_counters()
        self._balanced_today: bool = False
        self._last_insights_day: str | None = self.storage.get_state_text("last_insights_day")
        self._last_calibration_day: str | None = self.storage.get_state_text("last_calibration_day")
        self._last_backup_day: str | None = self.storage.get_state_text("last_backup_day")
        self._stop_event = asyncio.Event()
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
            active_clean, _ = _normalize_contiguous_slots(active_raw, max_quarters=200)
            combined = past_clean + active_clean
            if combined:
                self._price_slots = combined
                self._tomorrow_available = any(
                    s.start_utc.astimezone(self.tz).date() > local_today for s in active_clean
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
            bucket = {"modbus_writes": 0, "bms_glitches": 0, "p1_stale_seconds": 0}
            self._daily_counters[local_day] = bucket
        return bucket

    def _harvest_operational_counters(self, now_utc: datetime) -> str:
        """Fold live Modbus write & BMS glitch deltas into today's local-day counter bucket."""
        local_day = now_utc.astimezone(self.tz).strftime("%Y-%m-%d")
        bucket = self._ensure_counter_bucket(local_day)
        bucket["modbus_writes"] += self.modbus.consume_write_register_calls()
        bucket["bms_glitches"] += self.modbus.soc_filter.consume_glitches_suppressed()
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
            "Starting VenusPilot engine (dry_run=%s, marstek=%s:%d)",
            self.settings.modbus.dry_run,
            self.settings.modbus.host,
            self.settings.modbus.port,
            extra={"event": "engine_start"},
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
        await self._safe_run("startup_insights", self.sync_homey_insights)
        await self._safe_run("startup_poll", self.poll_once)
        await self._safe_run("startup_plan", lambda: self.replan_and_apply(force_fetch=True))
        await self._safe_run("startup_homey_push", self.push_homey_state)

        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="vp-poll-loop"),
            asyncio.create_task(self._quarter_planner_loop(), name="vp-planner-loop"),
            asyncio.create_task(self._homey_push_loop(), name="vp-homey-loop"),
            asyncio.create_task(self._daily_maintenance_loop(), name="vp-daily-loop"),
            asyncio.create_task(self._watchdog_loop(), name="vp-watchdog-loop"),
        ]
        for task in self._tasks:
            task.add_done_callback(self._on_background_task_done)

    async def stop(self) -> None:
        self._stop_event.set()
        to_cancel = list(self._tasks)
        if self._ev_release_task and not self._ev_release_task.done():
            to_cancel.append(self._ev_release_task)
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
        self._ev_release_task = None
        self._tasks.clear()
        try:
            self._persist_balance_progress_if_changed(force=True)
            self._flush_daily_counters_sync()
            self._accumulator.flush(self.storage, final=False)
        except sqlite3.Error as exc:
            logger.error("SQLite error during clean shutdown flush: %s", exc)
        logger.info("Stopping VenusPilot engine", extra={"event": "engine_stop"})
        await self.modbus.close()
        if self._owns_http:
            await self._http.aclose()
        detach_ring_buffer_handler(self.log_handler, logger_name="venuspilot")
        self.log_handler.attach_storage(None)
        self.storage.close()

    def _persist_balance_progress_if_changed(
        self,
        *,
        force: bool = False,
        now_utc: datetime | None = None,
    ) -> None:
        cur_s = round(self.modbus.balance_monitor.high_soc_elapsed_s, 1)
        changed = (
            (force and cur_s != self._persisted_balance_elapsed_s)
            or abs(cur_s - self._persisted_balance_elapsed_s) >= 60.0
            or (cur_s == 0.0 and self._persisted_balance_elapsed_s > 0.0)
        )
        if not changed:
            return
        self.storage.set_state("balance_high_soc_elapsed_s", value_num=cur_s, now_utc=now_utc)
        self._persisted_balance_elapsed_s = cur_s

    async def _safe_run(self, label: str, coro_factory: Any) -> bool:
        try:
            await coro_factory()
            return True
        except Exception as exc:
            logger.exception("Error in %s: %s", label, exc)
            return False

    async def _dispatch_post_lock(
        self,
        *,
        should_push: bool = False,
        pending_alerts: list[tuple[str, str, dict[str, Any]]] | None = None,
    ) -> None:
        """Dispatch Homey pushes and alerts strictly AFTER releasing `_plan_lock`."""
        if should_push:
            try:
                await self.push_homey_state()
            except Exception as exc:
                logger.warning("Post-lock Homey state push failed: %s", exc)
        if pending_alerts:
            for event, msg, kwargs in pending_alerts:
                try:
                    await self.homey.send_alert(event, msg, **kwargs)
                except Exception as exc:
                    logger.warning("Post-lock Homey alert %r failed: %s", event, exc)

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
        """Handle incoming `POST /api/ev` from Homey Flow (serialized under `_plan_lock`).

        - `charging=True`: cancels any pending release debounce and immediately
          triggers replan + mode switch (<1s).
        - `charging=False`: persists `ev_release_at_utc` in SQLite and schedules release
          after `ev_release_debounce_s` (default 45s) so brief charger pauses do not cause
          mode flapping and restarts during debounce still release cleanly.
        """
        should_push = False
        pending_alerts: list[tuple[str, str, dict[str, Any]]] = []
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
                    logger.info(
                        "EV charging started (%.0f W) -> immediate replan",
                        self.ev_power_w,
                        extra={"event": "ev_pause"},
                    )
                    _, _ = await self._replan_and_apply_locked(pending_alerts=pending_alerts)
                    should_push = True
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
                    _, _ = await self._replan_and_apply_locked(pending_alerts=pending_alerts)
                    should_push = True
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

        await self._dispatch_post_lock(should_push=should_push, pending_alerts=pending_alerts)
        return result

    async def _debounced_ev_release(self, delay_s: float) -> None:
        try:
            await asyncio.sleep(max(0.0, delay_s))
            released = False
            pending_alerts: list[tuple[str, str, dict[str, Any]]] = []
            async with self._plan_lock:
                if self.ev_charging and self.ev_release_at_utc is not None:
                    await self._clear_ev_state_async(datetime.now(timezone.utc))
                    logger.info(
                        "EV_PAUSE released after %.0fs debounce -> replanning",
                        delay_s,
                        extra={"event": "ev_resume"},
                    )
                    _, _ = await self._replan_and_apply_locked(pending_alerts=pending_alerts)
                    released = True
            await self._dispatch_post_lock(should_push=released, pending_alerts=pending_alerts)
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
        """Prevent stuck EV_PAUSE AND catch missed EV-start webhooks via optional Homey polling.

        Returns `True` if EV state changed or a release debounce was newly scheduled.
        """
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts_mono = now_mono if now_mono is not None else time.monotonic()

        # Idle EV-start polling fallback: catches missed `charging: true` webhooks (e.g. during Homey reboot)
        if not self.ev_charging:
            if self.settings.homey.ev_device_id:
                should_idle_poll = (
                    self._last_ev_idle_poll_mono is None
                    or (ts_mono - self._last_ev_idle_poll_mono)
                    >= self.settings.homey.ev_idle_poll_interval_s
                )
                if should_idle_poll:
                    self._last_ev_idle_poll_mono = ts_mono
                    ev_active = await self.smarthome.poll_ev_charging(client=self._http)
                    if ev_active is True:
                        logger.warning(
                            "Homey EV idle poll detected active charging (missed start webhook!) -> engaging EV_PAUSE"
                        )
                        await self.handle_ev_event(charging=True)
                        return True
            return False

        # 0. Persisted debounce release deadline (survives container restarts during 45s debounce!)
        if self.ev_release_at_utc is not None and ts_now >= self.ev_release_at_utc:
            released = False
            pending_alerts: list[tuple[str, str, dict[str, Any]]] = []
            async with self._plan_lock:
                if self.ev_charging and self.ev_release_at_utc is not None and ts_now >= self.ev_release_at_utc:
                    if self._ev_release_task and not self._ev_release_task.done():
                        self._ev_release_task.cancel()
                        self._ev_release_task = None
                    logger.info("Persisted EV release deadline reached -> releasing EV_PAUSE and replanning")
                    await self._clear_ev_state_async(ts_now)
                    _, _ = await self._replan_and_apply_locked(pending_alerts=pending_alerts)
                    released = True
            if released:
                await self._dispatch_post_lock(should_push=True, pending_alerts=pending_alerts)
                return True

        # 1. Hard max pause timeout (persisted across container restarts via `ev_charging_since`)
        max_h = self.settings.planner.ev_max_pause_hours
        if self.ev_charging_since is not None:
            elapsed_h = (ts_now - self.ev_charging_since).total_seconds() / 3600.0
            if elapsed_h >= max_h:
                pending_alerts = []
                async with self._plan_lock:
                    if self._ev_release_task and not self._ev_release_task.done():
                        self._ev_release_task.cancel()
                        self._ev_release_task = None
                    await self._clear_ev_state_async(ts_now)
                    logger.warning(
                        "EV_PAUSE exceeded max timeout (%.1fh >= %.1fh); releasing and replanning",
                        elapsed_h,
                        max_h,
                    )
                    _, _ = await self._replan_and_apply_locked(pending_alerts=pending_alerts)
                pending_alerts.append(
                    (
                        "ev_pause_timeout",
                        f"VenusPilot: EV_PAUSE automatically released after {max_h:.0f}h safety timeout.",
                        {"now_utc": now_utc, "now_mono": now_mono},
                    )
                )
                await self._dispatch_post_lock(should_push=True, pending_alerts=pending_alerts)
                return True

        # 2. Optional Homey EV charger stop-polling fallback (skip if release debounce already pending -> no livelock!)
        if self.settings.homey.ev_device_id and self.ev_release_at_utc is None:
            should_poll = (
                self._last_ev_fallback_poll_mono is None
                or (ts_mono - self._last_ev_fallback_poll_mono)
                >= self.settings.homey.ev_poll_interval_s
            )
            if should_poll:
                self._last_ev_fallback_poll_mono = ts_mono
                ev_still_active = await self.smarthome.poll_ev_charging(client=self._http)
                if ev_still_active is False:
                    logger.info(
                        "Homey EV polling fallback detected charger stopped; releasing EV_PAUSE via debounce"
                    )
                    await self.handle_ev_event(charging=False)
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
        pending_alerts: list[tuple[str, str, dict[str, Any]]] = []
        result: dict[str, Any]
        async with self._plan_lock:
            self.modbus.reset_drift_circuit_breaker()
            upper_mode = mode.strip().upper()
            if upper_mode == "AUTO":
                self.override = None
                logger.info(
                    "Manual override cleared -> returning to AUTO",
                    extra={"event": "manual_override"},
                )
                _, _ = await self._replan_and_apply_locked(pending_alerts=pending_alerts)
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
                if (
                    parsed_mode == BatteryMode.CHARGE
                    and self.settings.planner.ev_block_grid_charging
                    and self.ev_charging
                ):
                    if not force:
                        raise OverrideConflictError(
                            "Cannot override to CHARGE while EV is charging and ev_block_grid_charging=true "
                            "(pass force=true to bypass fuse protection)"
                        )
                    logger.warning(
                        "FORCED manual override CHARGE accepted while EV is charging and ev_block_grid_charging=true!"
                    )

                until = datetime.now(timezone.utc) + timedelta(minutes=max(1, duration_minutes))
                eff_charge_w = (
                    self.settings.battery.max_charge_w
                    if charge_power_w is None
                    else int(charge_power_w)
                )
                eff_discharge_w = (
                    self.settings.battery.max_discharge_w
                    if discharge_power_w is None
                    else int(discharge_power_w)
                )
                eff_target_soc = (
                    int(self.settings.battery.max_soc_pct)
                    if target_soc_pct is None
                    else int(target_soc_pct)
                )
                self.override = ManualOverride(
                    mode=parsed_mode,
                    until_utc=until,
                    charge_power_w=eff_charge_w,
                    discharge_power_w=eff_discharge_w,
                    target_soc_pct=eff_target_soc,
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
                await self._apply_current_command(pending_alerts=pending_alerts)
                result = {
                    "override": {"mode": parsed_mode.value, "until_utc": until.isoformat()},
                    "active_mode": self.active_mode.value,
                    "ev_charging_active": self.ev_charging,
                }

        await self._dispatch_post_lock(should_push=True, pending_alerts=pending_alerts)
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
                        await self.smarthome.send_alert(
                            "p1_stale",
                            "VenusPilot: Smart-meter data restored.",
                            bypass_cooldown=True,
                        )
                else:
                    await self._track_p1_stale(now_mono, now_utc=now_utc)
            except Exception as exc:
                logger.debug("Meter poll error: %s", exc)
                await self._track_p1_stale(now_mono, now_utc=now_utc)

            if current_q != self._accumulator.slot_start:
                old_acc = self._accumulator
                counter_snapshot, counter_ts = self._snapshot_daily_counters(now_utc)
                try:
                    await asyncio.to_thread(
                        old_acc.flush,
                        self.storage,
                        final=True,
                        closing_net_meter_kwh=net_meter_kwh,
                        closing_ts=now_utc,
                        closing_mono=now_mono,
                    )
                    await asyncio.to_thread(
                        self.storage.save_daily_counters,
                        counter_snapshot,
                        max_days=3,
                        now_utc=counter_ts,
                    )
                except sqlite3.Error as exc:
                    logger.error("SQLite error flushing quarter %s: %s", old_acc.slot_start.isoformat(), exc)
                    await self.homey.send_alert(
                        "sqlite_error",
                        f"VenusPilot: SQLite write error at quarter rollover: {exc}",
                    )
                carry_kwh = (
                    net_meter_kwh
                    if net_meter_kwh is not None
                    else old_acc.end_net_meter_kwh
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
                if carry_kwh is not None and carry_ts is not None and 0.0 <= carry_age_s <= 120.0:
                    self._accumulator.start_net_meter_kwh = carry_kwh
                    self._accumulator.start_meter_ts = carry_ts
                    self._accumulator.start_meter_mono = carry_mono
                    self._accumulator.end_net_meter_kwh = carry_kwh
                    self._accumulator.end_meter_ts = carry_ts
                    self._accumulator.end_meter_mono = carry_mono

            # 2. Poll configured BatteryDriver
            telemetry: BatteryTelemetry | None = None
            try:
                telemetry = await self.modbus.poll(now_utc=now_utc, now_mono=now_mono)
                self.latest_telemetry = telemetry
                self.last_poll_success_at = now_utc
                if self.modbus.consume_drift():
                    drift_alerts: list[tuple[str, str, dict[str, Any]]] = []
                    async with self._plan_lock:
                        await self._apply_current_command(pending_alerts=drift_alerts)
                    await self._dispatch_post_lock(should_push=False, pending_alerts=drift_alerts)
            except Exception as exc:
                logger.warning("Modbus poll failed: %s", exc)

            # Clear expired manual overrides within 30s instead of waiting for next quarter replan
            if self.override is not None and now_utc >= self.override.until_utc:
                override_alerts: list[tuple[str, str, dict[str, Any]]] = []
                override_changed = False
                async with self._plan_lock:
                    if self.override is not None and now_utc >= self.override.until_utc:
                        override_changed = await self._apply_current_command(
                            pending_alerts=override_alerts
                        )
                await self._dispatch_post_lock(
                    should_push=override_changed,
                    pending_alerts=override_alerts,
                )

            alert_down, alert_up = self.modbus.check_outage(now_mono=now_mono)
            if alert_down:
                await self.homey.send_alert(
                    "modbus_outage",
                    f"VenusPilot: Marstek Modbus TCP ({self.settings.modbus.host}) unreachable (> {self.settings.modbus.outage_alert_after_s}s).",
                )
            elif alert_up:
                await self.homey.send_alert(
                    "modbus_outage",
                    "VenusPilot: Marstek Modbus TCP connection restored.",
                    bypass_cooldown=True,
                )

            # Observe 100% balancing completion (monotonic!) & fixed-anchor RTE
            if telemetry is not None:
                try:
                    cal = await asyncio.to_thread(self.storage.load_calibration, self.settings.calibration)
                    soft_bal, hard_bal = self.modbus.balance_monitor.status(
                        cal.last_full_balance_at, now_utc=now_utc
                    )
                    pv_surplus_w = max(0.0, -(grid_w or 0.0)) + max(0.0, float(telemetry.ac_power_w))
                    is_charging_ctx = self.active_mode == BatteryMode.CHARGE or (
                        self.active_mode in {BatteryMode.HOLD, BatteryMode.DISCHARGE}
                        and pv_surplus_w > 100.0
                    )
                    fw_reset_done = (
                        self.active_mode == BatteryMode.CHARGE
                        and telemetry.force_mode_reg == FORCE_MODE_STOP
                        and telemetry.soc_filtered_pct >= 98.0
                    )
                    just_balanced = False
                    if (soft_bal or hard_bal) and self.modbus.balance_monitor.observe(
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
                        self._balanced_today = True
                        just_balanced = True
                        logger.info(
                            "100%% LFP cell balance completed (SoC=%.1f%%, AC=%+d W)",
                            telemetry.soc_filtered_pct,
                            telemetry.ac_power_w,
                            extra={"event": "balance_complete"},
                        )

                    await asyncio.to_thread(self._persist_balance_progress_if_changed, now_utc=now_utc)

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
                            self.modbus.soc_filter.is_settled
                            and telemetry.soc_raw_pct == telemetry.soc_filtered_pct
                        ),
                        force_post_balance=just_balanced,
                        now_utc=now_utc,
                    )
                except (sqlite3.Error, ValueError) as exc:
                    logger.error("Balance/RTE update error: %s", exc)
                    if isinstance(exc, sqlite3.Error):
                        await self.homey.send_alert(
                            "sqlite_error",
                            f"VenusPilot: SQLite error during balance/RTE update: {exc}",
                        )

            # 3. Check EV_PAUSE persisted release / timeout / optional Homey EV start+stop polling
            try:
                await self.check_ev_pause_safety(now_utc=now_utc, now_mono=now_mono)
            except Exception as exc:
                logger.warning("EV pause safety check failed: %s", exc)

            # 4. Optionally poll live PV power from smart-home adapter
            pv_live_w: float | None = None
            try:
                pv_live_w = await self.smarthome.poll_live_pv_w(client=self._http)
            except Exception as exc:
                logger.warning("Smart-home live PV poll failed: %s", exc)

            # 5. Accumulate in memory (flushed on quarter rollover & clean shutdown to minimize flash writes)
            self._accumulator.add(
                grid_w=grid_w,
                pv_w=pv_live_w,
                batt_ac_w=float(telemetry.ac_power_w) if telemetry else None,
                soc_pct=telemetry.soc_filtered_pct if telemetry else None,
                chg_kwh=telemetry.total_charge_kwh if telemetry else None,
                dis_kwh=telemetry.total_discharge_kwh if telemetry else None,
                ev_charging=self.ev_charging,
                net_meter_kwh=net_meter_kwh,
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
            dt_s = max(0.0, min(120.0, now_mono - self._last_p1_stale_tick_mono))
            self._last_p1_stale_tick_mono = now_mono
            ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
            local_day = ts_now.astimezone(self.tz).strftime("%Y-%m-%d")
            bucket = self._ensure_counter_bucket(local_day)
            bucket["p1_stale_seconds"] += int(round(dt_s))
        down_s = max(0.0, now_mono - self._p1_stale_since_mono)
        if down_s >= self.settings.p1_bridge.p1_stale_alert_after_s and not self._p1_stale_alerted:
            self._p1_stale_alerted = True
            await self.homey.send_alert(
                "p1_stale",
                f"VenusPilot: No fresh P1 data received from p1-bridge (> {int(down_s)}s).",
            )

    # ------------------------------------------------------------------
    # Planning & execution
    # ------------------------------------------------------------------
    async def _refresh_external_forecasts(self, *, force: bool = False) -> None:
        async with self._fetch_lock:
            now_utc = datetime.now(timezone.utc)
            local_now = now_utc.astimezone(self.tz)

            # Refresh EPEX if forced, empty, >60m old, or after 13:05 CET when tomorrow is still missing
            after_epex_pub = local_now.hour > 13 or (local_now.hour == 13 and local_now.minute >= 5)
            need_epex = (
                force
                or not self._price_slots
                or self._prices_fetched_at is None
                or (now_utc - self._prices_fetched_at) >= timedelta(minutes=60)
                or (not self._tomorrow_available and after_epex_pub)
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
                        # Cache latest full local calendar day (>=92q) in SQLite for incomplete-day v_end fallback
                        by_day: dict[str, list[float]] = {}
                        for s in slots:
                            d_key = s.start_utc.astimezone(self.tz).strftime("%Y-%m-%d")
                            by_day.setdefault(d_key, []).append(s.buy_eur_kwh)
                        full_days = [d for d in sorted(by_day.keys()) if len(by_day[d]) >= 92]
                        if full_days:
                            try:
                                await asyncio.to_thread(
                                    self.storage.save_last_full_day_prices,
                                    by_day[full_days[-1]],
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

            # Refresh Open-Meteo PV forecast every 60 minutes
            need_pv = (
                force
                or not self._pv_forecast
                or self._pv_fetched_at is None
                or (now_utc - self._pv_fetched_at) >= timedelta(minutes=60)
            )
            if need_pv:
                try:
                    fresh_pv = await self.solar.fetch_forecast(client=self._http)
                    if fresh_pv:
                        self._pv_forecast = fresh_pv
                        self._pv_fetched_at = now_utc
                        try:
                            await asyncio.to_thread(
                                self.storage.save_cached_pv_forecast, fresh_pv, now_utc=now_utc
                            )
                        except sqlite3.Error as db_exc:
                            logger.error("SQLite error caching PV forecast: %s", db_exc)
                        logger.info("Fetched %d Open-Meteo 15m GTI slots", len(self._pv_forecast))
                except Exception as exc:
                    logger.error("Failed to fetch Open-Meteo PV forecast: %s", exc)

    async def replan_and_apply(self, *, force_fetch: bool = False) -> PlanResult | None:
        # Run external HTTP fetches BEFORE acquiring `_plan_lock` so slow APIs never stall `POST /api/ev`
        await self._refresh_external_forecasts(force=force_fetch)
        pending_alerts: list[tuple[str, str, dict[str, Any]]] = []
        async with self._plan_lock:
            plan, should_push = await self._replan_and_apply_locked(pending_alerts=pending_alerts)
        await self._dispatch_post_lock(should_push=should_push, pending_alerts=pending_alerts)
        return plan

    async def _replan_and_apply_locked(
        self,
        *,
        pending_alerts: list[tuple[str, str, dict[str, Any]]] | None = None,
    ) -> tuple[PlanResult | None, bool]:
        now_utc = datetime.now(timezone.utc)
        alerts_target = pending_alerts if pending_alerts is not None else []
        try:
            current_q = floor_quarter(now_utc)
            active_prices = [s for s in self._price_slots if s.start_utc >= current_q]
            if not active_prices:
                logger.warning(
                    "No active EPEX price slots available (cache exhausted); "
                    "falling back to safe DISCHARGE (self-consumption)"
                )
                await self._apply_command(
                    ModeCommand(
                        mode=BatteryMode.DISCHARGE,
                        reason="Fallback — no current EPEX prices available",
                    ),
                    pending_alerts=alerts_target,
                )
                self.last_plan_at = now_utc
                self._last_plan_at_mono = time.monotonic()
                alerts_target.append(
                    (
                        "epex_cache_empty",
                        "VenusPilot: EPEX price cache exhausted (>36h without prices); safely fell back to DISCHARGE.",
                        {"now_utc": now_utc, "now_mono": time.monotonic()},
                    )
                )
                return None, True

            cal = await asyncio.to_thread(self.storage.load_calibration, self.settings.calibration)
            current_soc = (
                self.latest_telemetry.soc_filtered_pct
                if self.latest_telemetry is not None
                else 50.0
            )
            soft_bal, hard_bal = self.modbus.balance_monitor.status(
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
                    balancing_soft=soft_bal,
                    balancing_hard=hard_bal,
                    tomorrow_available=self._tomorrow_available,
                    tz_name=self.settings.location.timezone,
                    now_utc=now_utc,
                )
            except (RuntimeError, ValueError) as exc:
                logger.error(
                    "LP planner failed (%s); falling back safely to DISCHARGE (self-consumption)",
                    exc,
                )
                await self._apply_command(
                    ModeCommand(
                        mode=BatteryMode.DISCHARGE,
                        reason="Fallback — LP planner error",
                    ),
                    pending_alerts=alerts_target,
                )
                self.last_plan_at = now_utc
                self._last_plan_at_mono = time.monotonic()
                alerts_target.append(
                    (
                        "planner_error",
                        f"VenusPilot: LP planner error ({exc}); safely fell back to DISCHARGE.",
                        {},
                    )
                )
                return None, True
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
                raw_pv: float | None = (
                    self._pv_forecast[cur.start_utc].raw_w
                    if cur.start_utc in self._pv_forecast
                    else None
                )
                try:
                    await asyncio.to_thread(
                        self.storage.upsert_telemetry_15m,
                        cur.start_utc,
                        pv_forecast_raw_w=raw_pv,
                        price_buy_eur=cur.price_buy_eur,
                        price_sell_eur=cur.price_sell_eur,
                        planned_mode=cur.mode.value,
                        reason=cur.reason,
                    )
                except sqlite3.Error as exc:
                    logger.error("SQLite error persisting planned quarter: %s", exc)

            mode_changed = await self._apply_current_command(pending_alerts=alerts_target)
            return plan, mode_changed
        finally:
            # Always record planner loop liveness attempt (even on unexpected SQLite/LP errors)
            attempt_now = datetime.now(timezone.utc)
            self.last_plan_attempt_at = attempt_now
            self._last_plan_attempt_mono = time.monotonic()

    async def _apply_current_command(
        self,
        *,
        pending_alerts: list[tuple[str, str, dict[str, Any]]] | None = None,
    ) -> bool:
        """Apply either manual override or active plan slot to Marstek Modbus.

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
                reason=slot.reason,
            )
        else:
            return False

        return await self._apply_command(cmd, pending_alerts=pending_alerts)

    async def _apply_command(
        self,
        cmd: ModeCommand,
        *,
        pending_alerts: list[tuple[str, str, dict[str, Any]]] | None = None,
    ) -> bool:
        """Apply a concrete ModeCommand to Modbus and update state/telemetry."""
        now_utc = datetime.now(timezone.utc)
        prev_mode = self.active_mode

        async def _emit_alert(event: str, msg: str, **kwargs: Any) -> None:
            if pending_alerts is not None:
                pending_alerts.append((event, msg, kwargs))
            else:
                await self.homey.send_alert(event, msg, **kwargs)

        try:
            verified_ok, _ = await self.modbus.apply_mode(cmd)
        except Exception as exc:
            logger.error("Failed to apply Modbus mode %s: %s", cmd.mode.value, exc)
            await _emit_alert(
                "modbus_write_error",
                f"VenusPilot: Modbus write error for mode {cmd.mode.value}: {exc}",
            )
            return False

        if not verified_ok:
            if self.modbus.consume_drift_circuit_alert():
                await _emit_alert(
                    "modbus_drift_circuit_open",
                    f"CRITICAL VenusPilot: Modbus read-back failed 3x in a row for {cmd.mode.value}; "
                    "drift circuit breaker OPEN (60m pause to protect flash/EEPROM).",
                    bypass_cooldown=True,
                )
            else:
                await _emit_alert(
                    "modbus_verify_error",
                    f"VenusPilot: Modbus read-back verification failed for mode {cmd.mode.value}.",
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
    # Homey Insights sync (03:10) & Daily Calibration (03:15)
    # ------------------------------------------------------------------
    async def sync_homey_insights(self) -> None:
        grid_rows, pv_rows = await self.smarthome.fetch_history_7d(client=self._http)
        if grid_rows:
            inserted = await asyncio.to_thread(self.storage.backfill_insights_grid, grid_rows)
            logger.info("Smart-home 7d grid backfill: %d rows fetched, %d filled", len(grid_rows), inserted)
        if pv_rows:
            updated = await asyncio.to_thread(self.storage.backfill_insights_pv, pv_rows)
            logger.info("Smart-home 7d PV backfill: %d rows fetched, %d filled", len(pv_rows), updated)

    async def run_daily_calibration(self, *, target_day: str | None = None) -> None:
        now_utc = datetime.now(timezone.utc)
        local_yesterday = (now_utc.astimezone(self.tz).date() - timedelta(days=1)).strftime("%Y-%m-%d")
        day_str = target_day or local_yesterday
        uptime_pct = self.modbus.uptime_pct
        balanced_today = self._balanced_today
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
                tz_name=self.settings.location.timezone,
                now_utc=now_utc,
            )
            _, pv_pred, pv_actual, pv_error = calibrate_pv_factor_for_day(
                self.storage,
                self.settings.calibration,
                day_str,
                tz_name=self.settings.location.timezone,
                now_utc=now_utc,
            )
            cal_after = self.storage.load_calibration(self.settings.calibration)
            last_bal_local_day = (
                cal_after.last_full_balance_at.astimezone(self.tz).strftime("%Y-%m-%d")
                if cal_after.last_full_balance_at is not None
                else None
            )
            balanced_full = balanced_today or (last_bal_local_day == day_str)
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
                bms_glitches=day_counters.get("bms_glitches", 0),
                p1_stale_seconds=day_counters.get("p1_stale_seconds", 0),
                tz_name=self.settings.location.timezone,
            )
            self.storage.save_daily_counters(counter_snapshot, max_days=3, now_utc=counter_ts)
            pruned = self.storage.prune_old_telemetry(self.settings.storage.retention_days, now_utc=now_utc)
            self.storage.prune_event_log(
                max_rows=EVENT_LOG_MAX_ROWS,
                retention_days=EVENT_LOG_RETENTION_DAYS,
                now_utc=now_utc,
            )
            self.storage.wal_checkpoint_truncate()
            return summary, pruned

        summary, pruned = await asyncio.to_thread(_do_db_work)
        self.modbus.reset_daily_uptime()
        self._balanced_today = False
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
    # Homey AVD Push & Status Snapshot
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

    def _load_homey_push_snapshot(self) -> tuple[Any, float]:
        cal = self.storage.load_calibration(self.settings.calibration)
        savings = self.compute_today_savings()
        return cal, savings

    async def push_homey_state(self) -> None:
        tel = self.latest_telemetry
        if tel is None:
            logger.debug("Skipping Homey AVD push: no Modbus telemetry received yet")
            return
        cal, savings_today = await asyncio.to_thread(self._load_homey_push_snapshot)
        mode_label = (
            f"SHADOW: {self.active_mode.value}"
            if self.settings.modbus.dry_run
            else self.active_mode.value
        )
        await self.smarthome.push_status(
            StatusSnapshot(
                soc_pct=tel.soc_filtered_pct,
                power_w=tel.ac_power_w,
                mode_label=mode_label,
                base_load_w=cal.base_load_w,
                pv_factor=cal.pv_factor,
                rte_pct=cal.measured_rte * 100.0,
                savings_today_eur=savings_today,
            )
        )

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

    def status_dict(self) -> dict[str, Any]:
        cal = self.storage.load_calibration(self.settings.calibration)
        tel = self.latest_telemetry
        days_since_bal = self._days_since_balance(cal.last_full_balance_at)
        active_ov = self._active_override()
        return {
            "dry_run": self.settings.modbus.dry_run,
            "active_mode": self.active_mode.value,
            "ev_charging": self.ev_charging,
            "ev_power_w": self.ev_power_w,
            "override_active": active_ov is not None,
            "override": (
                {
                    "mode": active_ov.mode.value,
                    "until_utc": active_ov.until_utc.isoformat(),
                }
                if active_ov
                else None
            ),
            "circuit_breaker_open": self.modbus.drift_circuit_open,
            "days_since_balance": days_since_bal,
            "battery": {
                "soc_pct": tel.soc_filtered_pct if tel else None,
                "soc_raw_pct": tel.soc_raw_pct if tel else None,
                "ac_power_w": tel.ac_power_w if tel else None,
                "voltage_v": tel.battery_voltage_v if tel else None,
                "total_charge_kwh": tel.total_charge_kwh if tel else None,
                "total_discharge_kwh": tel.total_discharge_kwh if tel else None,
                "last_poll_utc": tel.timestamp.isoformat() if tel else None,
                "modbus_uptime_pct": self.modbus.uptime_pct,
                "circuit_breaker_open": self.modbus.drift_circuit_open,
            },
            "p1": self.latest_p1,
            "calibration": {
                "base_load_w": cal.base_load_w,
                "load_profile_w": cal.load_profile_w,
                "load_profile_quantiles": cal.load_profile_quantiles,
                "pv_factor": cal.pv_factor,
                "measured_rte": cal.measured_rte,
                "measured_rte_pct": round(cal.measured_rte * 100.0, 1),
                "last_full_balance_at": cal.last_full_balance_at.isoformat()
                if cal.last_full_balance_at
                else None,
                "days_since_balance": days_since_bal,
            },
            "savings_today_eur": self.compute_today_savings(),
            "tomorrow_prices_available": self._tomorrow_available,
            "timezone": self.settings.location.timezone,
        }

    def schedule_dict(self) -> dict[str, Any]:
        """Single-request payload for `/api/schedule` and the Homey `/schedule` dashboard widget."""
        cal = self.storage.load_calibration(self.settings.calibration)
        tel = self.latest_telemetry
        days_since_bal = self._days_since_balance(cal.last_full_balance_at)
        active_ov = self._active_override()
        plan_dict = (
            self.latest_plan.to_dict()
            if self.latest_plan is not None
            else (self.storage.load_last_plan() or {"slots": []})
        )
        return {
            **plan_dict,
            "dry_run": self.settings.modbus.dry_run,
            "active_mode": self.active_mode.value,
            "timezone": self.settings.location.timezone,
            "ev_charging": self.ev_charging,
            "override_active": active_ov is not None,
            "override": (
                {
                    "mode": active_ov.mode.value,
                    "until_utc": active_ov.until_utc.isoformat(),
                }
                if active_ov
                else None
            ),
            "circuit_breaker_open": self.modbus.drift_circuit_open,
            "load_profile_w": cal.load_profile_w,
            "days_since_balance": days_since_bal,
            "battery": {
                "soc_pct": tel.soc_filtered_pct if tel else None,
                "ac_power_w": tel.ac_power_w if tel else None,
            },
            "calibration": {
                "base_load_w": cal.base_load_w,
                "load_profile_w": cal.load_profile_w,
                "load_profile_quantiles": cal.load_profile_quantiles,
                "pv_factor": cal.pv_factor,
                "measured_rte_pct": round(cal.measured_rte * 100.0, 1),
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

        if self._started_at is not None or self._started_mono is not None or self._tasks:
            poll_ok = (poll_age_s is not None and 0.0 <= poll_age_s < 120.0) or in_grace
            plan_ok = (plan_age_s is not None and 0.0 <= plan_age_s < 1500.0) or in_grace
        else:
            # Lifecycle not started (e.g. unit tests with manage_lifecycle=False):
            # still fail if explicit stale timestamps were recorded.
            poll_ok = poll_age_s is None or (0.0 <= poll_age_s < 120.0)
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
            "modbus_drift_circuit_open": self.modbus.drift_circuit_open,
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

    async def _homey_push_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=float(self.settings.homey.push_interval_s),
                    )
                except asyncio.TimeoutError:
                    await self._safe_run("push_homey_state", self.push_homey_state)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in _homey_push_loop: %s", exc)
                await asyncio.sleep(5.0)

    async def _daily_maintenance_loop(self) -> None:
        """Run Homey Insights sync at 03:10 local and calibration+summary at 03:15 local."""
        while not self._stop_event.is_set():
            try:
                local_now = datetime.now(self.tz)
                today_key = local_now.strftime("%Y-%m-%d")

                if (
                    local_now.hour == 3
                    and local_now.minute >= 10
                    and self._last_insights_day != today_key
                ):
                    if await self._safe_run("daily_insights_sync", self.sync_homey_insights):
                        self._last_insights_day = today_key
                        try:
                            await asyncio.to_thread(
                                self.storage.set_state, "last_insights_day", value_text=today_key
                            )
                        except sqlite3.Error as exc:
                            logger.error("SQLite error saving last_insights_day: %s", exc)

                if (
                    local_now.hour == 3
                    and local_now.minute >= 15
                    and self._last_calibration_day != today_key
                ):
                    self._last_calibration_day = today_key
                    try:
                        await asyncio.to_thread(
                            self.storage.set_state, "last_calibration_day", value_text=today_key
                        )
                    except sqlite3.Error as exc:
                        logger.error("SQLite error saving last_calibration_day: %s", exc)
                    await self._safe_run("daily_calibration", self.run_daily_calibration)

                if (
                    local_now.hour == 3
                    and local_now.minute >= 20
                    and self._last_backup_day != today_key
                ):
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
