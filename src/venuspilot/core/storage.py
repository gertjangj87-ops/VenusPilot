"""Module 3a: SQLite WAL-mode persistence with 4 bounded tables."""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from venuspilot.core.config import CalibrationConfig
from venuspilot.core.logging_utils import (
    EVENT_LOG_MAX_ROWS,
    EVENT_LOG_RETENTION_DAYS,
    RING_BUFFER_MAXLEN,
)
from venuspilot.core.models import CalibrationSnapshot, DailySummary, PriceSlot, PvForecastSlot

logger = logging.getLogger("venuspilot.storage")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS telemetry_15m (
    slot_start        TEXT PRIMARY KEY,
    grid_avg_w        REAL,
    pv_actual_w       REAL,
    pv_forecast_raw_w REAL,
    batt_ac_avg_w     REAL,
    soc_start_pct     REAL,
    soc_end_pct       REAL,
    chg_kwh_counter   REAL,
    dis_kwh_counter   REAL,
    ev_charging       INTEGER NOT NULL DEFAULT 0,
    price_buy_eur     REAL,
    price_sell_eur    REAL,
    planned_mode      TEXT,
    actual_mode       TEXT,
    reason            TEXT,
    planned_charge_w       INTEGER,
    planned_discharge_w    INTEGER,
    planned_target_soc_pct REAL,
    home_state             TEXT NOT NULL DEFAULT 'home',
    pv_forecast_da_w       REAL,
    dni_w_m2               REAL,
    dhi_w_m2               REAL,
    modbus_writes          INTEGER NOT NULL DEFAULT 0,
    modbus_eeprom_writes   INTEGER NOT NULL DEFAULT 0,
    modbus_shadow_writes   INTEGER NOT NULL DEFAULT 0,
    modbus_errors          INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS calibration_state (
    key        TEXT PRIMARY KEY,
    value_num  REAL,
    value_text TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_summary (
    day               TEXT PRIMARY KEY,
    base_load_w       REAL,
    pv_factor         REAL,
    measured_rte      REAL,
    charged_kwh       REAL,
    discharged_kwh    REAL,
    savings_eur       REAL,
    pv_pred_kwh       REAL,
    pv_actual_kwh     REAL,
    pv_error_kwh      REAL,
    mode_switches     INTEGER,
    modbus_uptime_pct REAL,
    balanced_full     INTEGER NOT NULL DEFAULT 0,
    modbus_writes     INTEGER NOT NULL DEFAULT 0,
    modbus_eeprom_writes INTEGER NOT NULL DEFAULT 0,
    modbus_shadow_writes INTEGER NOT NULL DEFAULT 0,
    modbus_errors     INTEGER NOT NULL DEFAULT 0,
    bms_glitches      INTEGER NOT NULL DEFAULT 0,
    p1_stale_seconds  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS event_log (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    first_seen_utc TEXT NOT NULL,
    last_seen_utc  TEXT NOT NULL,
    count          INTEGER NOT NULL DEFAULT 1,
    level          TEXT NOT NULL,
    component      TEXT NOT NULL,
    event          TEXT,
    message        TEXT NOT NULL,
    traceback      TEXT
);

CREATE INDEX IF NOT EXISTS idx_event_log_last_seen
    ON event_log (last_seen_utc DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_event_log_dedup
    ON event_log (component, level, last_seen_utc DESC);
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    text = val[:-1] + "+00:00" if val.endswith("Z") else val
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        logger.warning("Ignoring corrupt ISO-8601 timestamp in SQLite: %r", val)
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Storage:
    """Thin, thread-safe WAL-mode SQLite wrapper for VenusPilot's 4 tables."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(SCHEMA_SQL)
            self._migrate_daily_summary_columns()
            self._migrate_telemetry_columns()

    def _migrate_telemetry_columns(self) -> None:
        """Idempotently add planned power/target columns to existing `telemetry_15m` tables."""
        existing = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(telemetry_15m)").fetchall()
        }
        migrations = (
            ("planned_charge_w", "INTEGER"),
            ("planned_discharge_w", "INTEGER"),
            ("planned_target_soc_pct", "REAL"),
            ("home_state", "TEXT NOT NULL DEFAULT 'home'"),
            ("pv_forecast_da_w", "REAL"),
            ("dni_w_m2", "REAL"),
            ("dhi_w_m2", "REAL"),
            ("modbus_writes", "INTEGER NOT NULL DEFAULT 0"),
            ("modbus_eeprom_writes", "INTEGER NOT NULL DEFAULT 0"),
            ("modbus_shadow_writes", "INTEGER NOT NULL DEFAULT 0"),
            ("modbus_errors", "INTEGER NOT NULL DEFAULT 0"),
        )
        for col, col_type in migrations:
            if col not in existing:
                self._conn.execute(f"ALTER TABLE telemetry_15m ADD COLUMN {col} {col_type}")
                logger.info("Migrated telemetry_15m table: added column %s", col)

    def _migrate_daily_summary_columns(self) -> None:
        """Idempotently add new operational counter columns to existing `daily_summary` tables."""
        existing = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(daily_summary)").fetchall()
        }
        for col in (
            "modbus_writes",
            "modbus_eeprom_writes",
            "modbus_shadow_writes",
            "modbus_errors",
            "bms_glitches",
            "p1_stale_seconds",
        ):
            if col not in existing:
                self._conn.execute(
                    f"ALTER TABLE daily_summary ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"
                )
                logger.info("Migrated daily_summary table: added column %s", col)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._conn.close()

    # ------------------------------------------------------------------
    # Table 1: telemetry_15m
    # ------------------------------------------------------------------
    def upsert_telemetry_15m(
        self,
        slot_start: datetime,
        *,
        grid_avg_w: float | None = None,
        pv_actual_w: float | None = None,
        pv_forecast_raw_w: float | None = None,
        batt_ac_avg_w: float | None = None,
        soc_start_pct: float | None = None,
        soc_end_pct: float | None = None,
        chg_kwh_counter: float | None = None,
        dis_kwh_counter: float | None = None,
        ev_charging: bool | None = None,
        price_buy_eur: float | None = None,
        price_sell_eur: float | None = None,
        planned_mode: str | None = None,
        actual_mode: str | None = None,
        reason: str | None = None,
        planned_charge_w: int | None = None,
        planned_discharge_w: int | None = None,
        planned_target_soc_pct: float | None = None,
        home_state: str | None = None,
        pv_forecast_da_w: float | None = None,
        dni_w_m2: float | None = None,
        dhi_w_m2: float | None = None,
        modbus_writes: int | None = None,
        modbus_eeprom_writes: int | None = None,
        modbus_shadow_writes: int | None = None,
        modbus_errors: int | None = None,
    ) -> None:
        """Insert or merge a 15-minute live telemetry row (preserving non-null existing values when omitted).

        `pv_forecast_da_w` is strictly write-once (`COALESCE(existing, new)`) so the frozen
        day-ahead PV forecast is never overwritten by later intra-day weather updates.
        `modbus_*` counters are additive on conflict so partial/final flushes never overwrite prior deltas.
        """
        key = _iso(slot_start)
        ev_int = None if ev_charging is None else (1 if ev_charging else 0)
        norm_home_state = home_state if home_state in ("home", "away") else None
        mw_add = max(0, int(modbus_writes)) if modbus_writes is not None else 0
        me_add = max(0, int(modbus_eeprom_writes)) if modbus_eeprom_writes is not None else 0
        ms_add = max(0, int(modbus_shadow_writes)) if modbus_shadow_writes is not None else 0
        merr_add = max(0, int(modbus_errors)) if modbus_errors is not None else 0
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO telemetry_15m (
                    slot_start, grid_avg_w, pv_actual_w, pv_forecast_raw_w,
                    batt_ac_avg_w, soc_start_pct, soc_end_pct,
                    chg_kwh_counter, dis_kwh_counter, ev_charging,
                    price_buy_eur, price_sell_eur, planned_mode, actual_mode, reason,
                    planned_charge_w, planned_discharge_w, planned_target_soc_pct, home_state,
                    pv_forecast_da_w, dni_w_m2, dhi_w_m2,
                    modbus_writes, modbus_eeprom_writes, modbus_shadow_writes, modbus_errors
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 'home'), ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slot_start) DO UPDATE SET
                    grid_avg_w             = COALESCE(excluded.grid_avg_w, telemetry_15m.grid_avg_w),
                    pv_actual_w            = COALESCE(excluded.pv_actual_w, telemetry_15m.pv_actual_w),
                    pv_forecast_raw_w      = COALESCE(excluded.pv_forecast_raw_w, telemetry_15m.pv_forecast_raw_w),
                    batt_ac_avg_w          = COALESCE(excluded.batt_ac_avg_w, telemetry_15m.batt_ac_avg_w),
                    soc_start_pct          = COALESCE(telemetry_15m.soc_start_pct, excluded.soc_start_pct),
                    soc_end_pct            = COALESCE(excluded.soc_end_pct, telemetry_15m.soc_end_pct),
                    chg_kwh_counter        = COALESCE(excluded.chg_kwh_counter, telemetry_15m.chg_kwh_counter),
                    dis_kwh_counter        = COALESCE(excluded.dis_kwh_counter, telemetry_15m.dis_kwh_counter),
                    ev_charging            = CASE WHEN ? IS NULL THEN telemetry_15m.ev_charging ELSE MAX(telemetry_15m.ev_charging, ?) END,
                    price_buy_eur          = COALESCE(excluded.price_buy_eur, telemetry_15m.price_buy_eur),
                    price_sell_eur         = COALESCE(excluded.price_sell_eur, telemetry_15m.price_sell_eur),
                    planned_mode           = COALESCE(excluded.planned_mode, telemetry_15m.planned_mode),
                    actual_mode            = COALESCE(excluded.actual_mode, telemetry_15m.actual_mode),
                    reason                 = COALESCE(excluded.reason, telemetry_15m.reason),
                    planned_charge_w       = COALESCE(excluded.planned_charge_w, telemetry_15m.planned_charge_w),
                    planned_discharge_w    = COALESCE(excluded.planned_discharge_w, telemetry_15m.planned_discharge_w),
                    planned_target_soc_pct = COALESCE(excluded.planned_target_soc_pct, telemetry_15m.planned_target_soc_pct),
                    home_state             = CASE
                        WHEN ? IS NULL THEN telemetry_15m.home_state
                        WHEN telemetry_15m.home_state = 'away' OR ? = 'away' THEN 'away'
                        ELSE 'home'
                    END,
                    pv_forecast_da_w       = COALESCE(telemetry_15m.pv_forecast_da_w, excluded.pv_forecast_da_w),
                    dni_w_m2               = COALESCE(excluded.dni_w_m2, telemetry_15m.dni_w_m2),
                    dhi_w_m2               = COALESCE(excluded.dhi_w_m2, telemetry_15m.dhi_w_m2),
                    modbus_writes          = COALESCE(telemetry_15m.modbus_writes, 0) + excluded.modbus_writes,
                    modbus_eeprom_writes   = COALESCE(telemetry_15m.modbus_eeprom_writes, 0) + excluded.modbus_eeprom_writes,
                    modbus_shadow_writes   = COALESCE(telemetry_15m.modbus_shadow_writes, 0) + excluded.modbus_shadow_writes,
                    modbus_errors          = COALESCE(telemetry_15m.modbus_errors, 0) + excluded.modbus_errors
                """,
                (
                    key,
                    grid_avg_w,
                    pv_actual_w,
                    pv_forecast_raw_w,
                    batt_ac_avg_w,
                    soc_start_pct,
                    soc_end_pct,
                    chg_kwh_counter,
                    dis_kwh_counter,
                    ev_int,
                    price_buy_eur,
                    price_sell_eur,
                    planned_mode,
                    actual_mode,
                    reason,
                    planned_charge_w,
                    planned_discharge_w,
                    planned_target_soc_pct,
                    norm_home_state,
                    pv_forecast_da_w,
                    dni_w_m2,
                    dhi_w_m2,
                    mw_add,
                    me_add,
                    ms_add,
                    merr_add,
                    ev_int,
                    ev_int or 0,
                    norm_home_state,
                    norm_home_state,
                ),
            )

    def get_recent_modbus_quarters(
        self,
        hours: int = 24,
        *,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent 15m Modbus write/EEPROM/shadow/error rows in ascending chronological order."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cutoff = _iso(ts_now - timedelta(hours=max(1, int(hours))))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT slot_start, modbus_writes, modbus_eeprom_writes, modbus_shadow_writes, modbus_errors
                FROM telemetry_15m
                WHERE slot_start >= ?
                ORDER BY slot_start ASC
                """,
                (cutoff,),
            ).fetchall()
        return [
            {
                "slot_start": str(r["slot_start"]),
                "writes": int(r["modbus_writes"] or 0),
                "eeprom_writes": int(r["modbus_eeprom_writes"] or 0),
                "shadow_writes": int(r["modbus_shadow_writes"] or 0),
                "errors": int(r["modbus_errors"] or 0),
            }
            for r in rows
        ]

    def freeze_day_ahead_pv_forecast(
        self,
        pv_forecast: dict[datetime, PvForecastSlot],
        *,
        start_utc: datetime,
        end_utc: datetime,
    ) -> int:
        """Write-once freeze of day-ahead `pv_forecast_da_w` (and initial `dni`/`dhi`) for upcoming slots."""
        params = [
            (_iso(dt), round(float(slot.raw_w), 1), slot.dni_w_m2, slot.dhi_w_m2)
            for dt, slot in sorted(pv_forecast.items())
            if start_utc <= dt < end_utc and math.isfinite(slot.raw_w) and slot.raw_w >= 0.0
        ]
        if not params:
            return 0
        with self._lock, self._conn:
            cur = self._conn.executemany(
                """
                INSERT INTO telemetry_15m (slot_start, pv_forecast_da_w, dni_w_m2, dhi_w_m2)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(slot_start) DO UPDATE SET
                    pv_forecast_da_w = COALESCE(telemetry_15m.pv_forecast_da_w, excluded.pv_forecast_da_w),
                    dni_w_m2         = COALESCE(telemetry_15m.dni_w_m2, excluded.dni_w_m2),
                    dhi_w_m2         = COALESCE(telemetry_15m.dhi_w_m2, excluded.dhi_w_m2)
                """,
                params,
            )
            return max(cur.rowcount, 0)

    def backfill_insights_grid(self, rows: list[tuple[datetime, float]]) -> int:
        """Backfill historical Homey grid power without ever overwriting existing live 15m data.

        1. `INSERT OR IGNORE` creates missing historical rows.
        2. Targeted `UPDATE ... WHERE grid_avg_w IS NULL` fills grid power on rows that
           only have forecast/price columns so far.
        """
        if not rows:
            return 0
        params = [(_iso(ts), val) for ts, val in rows]
        with self._lock, self._conn:
            cur1 = self._conn.executemany(
                "INSERT OR IGNORE INTO telemetry_15m (slot_start, grid_avg_w) VALUES (?, ?)",
                params,
            )
            cur2 = self._conn.executemany(
                "UPDATE telemetry_15m SET grid_avg_w = ? WHERE slot_start = ? AND grid_avg_w IS NULL",
                [(val, key) for key, val in params],
            )
            return max(cur1.rowcount, 0) + max(cur2.rowcount, 0)

    def backfill_pv_15m(self, rows: list[tuple[datetime, float]]) -> int:
        """Backfill 15-minute PV power without ever overwriting existing live 15m data.

        Filters out non-finite or negative values, then:
        1. `INSERT OR IGNORE` creates missing historical rows.
        2. Targeted `UPDATE ... WHERE pv_actual_w IS NULL` fills PV only on rows
           that did not yet have live-polled PV data.
        """
        if not rows:
            return 0
        params = [
            (_iso(ts), float(val))
            for ts, val in rows
            if isinstance(val, (int, float)) and math.isfinite(float(val)) and float(val) >= 0.0
        ]
        if not params:
            return 0
        with self._lock, self._conn:
            cur1 = self._conn.executemany(
                "INSERT OR IGNORE INTO telemetry_15m (slot_start, pv_actual_w) VALUES (?, ?)",
                params,
            )
            cur2 = self._conn.executemany(
                "UPDATE telemetry_15m SET pv_actual_w = ? WHERE slot_start = ? AND pv_actual_w IS NULL",
                [(val, key) for key, val in params],
            )
            return max(cur1.rowcount, 0) + max(cur2.rowcount, 0)

    def has_any_modbus_telemetry(self) -> bool:
        """Return True once at least one telemetry row contains live Modbus battery power."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM telemetry_15m WHERE batt_ac_avg_w IS NOT NULL LIMIT 1"
            ).fetchone()
            return row is not None

    def get_telemetry_range(self, start_utc: datetime, end_utc: datetime) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM telemetry_15m
                WHERE slot_start >= ? AND slot_start < ?
                ORDER BY slot_start ASC
                """,
                (_iso(start_utc), _iso(end_utc)),
            ).fetchall()
            return [dict(r) for r in rows]

    def prune_old_telemetry(self, retention_days: int, *, now_utc: datetime | None = None) -> int:
        cutoff = (now_utc or datetime.now(timezone.utc)) - timedelta(days=retention_days)
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM telemetry_15m WHERE slot_start < ?",
                (_iso(cutoff),),
            )
            return cur.rowcount

    # ------------------------------------------------------------------
    # Table 2: calibration_state
    # ------------------------------------------------------------------
    def set_state(
        self,
        key: str,
        *,
        value_num: float | None = None,
        value_text: str | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        ts = _iso(now_utc or datetime.now(timezone.utc))
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO calibration_state (key, value_num, value_text, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_num  = excluded.value_num,
                    value_text = excluded.value_text,
                    updated_at = excluded.updated_at
                """,
                (key, value_num, value_text, ts),
            )

    def set_states_atomic(
        self,
        items: list[tuple[str, float | None, str | None]],
        *,
        now_utc: datetime | None = None,
    ) -> None:
        """Persist multiple `calibration_state` rows in a single atomic SQLite transaction."""
        if not items:
            return
        ts = _iso(now_utc or datetime.now(timezone.utc))
        params = [(key, val_num, val_text, ts) for key, val_num, val_text in items]
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO calibration_state (key, value_num, value_text, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_num  = excluded.value_num,
                    value_text = excluded.value_text,
                    updated_at = excluded.updated_at
                """,
                params,
            )

    def wal_checkpoint_truncate(self) -> tuple[int, int, int]:
        """Run `PRAGMA wal_checkpoint(TRUNCATE)` to bound WAL file size during 24/7 operation."""
        with self._lock:
            row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
            if row is None:
                return (0, 0, 0)
            return (int(row[0]), int(row[1]), int(row[2]))

    def get_state_row(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT key, value_num, value_text, updated_at FROM calibration_state WHERE key = ?",
                (key,),
            ).fetchone()
            return dict(row) if row else None

    def get_state_num(self, key: str, default: float) -> float:
        row = self.get_state_row(key)
        if row is None or row["value_num"] is None:
            return default
        return float(row["value_num"])

    def get_state_text(self, key: str, default: str | None = None) -> str | None:
        row = self.get_state_row(key)
        if row is None or row["value_text"] is None:
            return default
        return str(row["value_text"])

    def save_load_profile(
        self,
        profile: dict[str, float],
        *,
        quantiles: dict[str, dict[str, float]] | None = None,
        calibrated_blocks: list[str] | None = None,
        base_load_w: float | None = None,
        coverable_profile: dict[str, float] | None = None,
        hourly_profile: dict[str, list[float]] | None = None,
        hourly_coverable_profile: dict[str, list[float]] | None = None,
        away_base_load_w: float | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        items: list[tuple[str, float | None, str | None]] = [
            ("load_profile_w", None, json.dumps(profile)),
        ]
        if quantiles is not None:
            items.append(("load_profile_quantiles", None, json.dumps(quantiles)))
        if calibrated_blocks is not None:
            items.append(("load_profile_calibrated_blocks", None, json.dumps(sorted(set(calibrated_blocks)))))
        if base_load_w is not None:
            items.append(("base_load_w", float(base_load_w), None))
        if coverable_profile is not None:
            items.append(("load_profile_coverable_w", None, json.dumps(coverable_profile)))
        if hourly_profile is not None:
            items.append(("load_profile_hourly_w", None, json.dumps(hourly_profile)))
        if hourly_coverable_profile is not None:
            items.append(("load_profile_hourly_coverable_w", None, json.dumps(hourly_coverable_profile)))
        if away_base_load_w is not None:
            items.append(("away_base_load_w", float(away_base_load_w), None))
        self.set_states_atomic(items, now_utc=now_utc)

    def load_calibrated_block_names(self) -> set[str]:
        raw = self.get_state_text("load_profile_calibrated_blocks")
        if not raw:
            return set()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return {str(x) for x in parsed}
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Corrupt load_profile_calibrated_blocks JSON in calibration_state: %s", exc)
        return set()

    def load_load_profile(self, cfg: CalibrationConfig) -> dict[str, float]:
        """Load persisted 5-block load profile JSON, clamped to current config `[min_w, max_w]`."""
        profile = cfg.default_load_profile()
        raw = self.get_state_text("load_profile_w")
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    for blk in cfg.load_profile_blocks:
                        if blk.name in parsed and parsed[blk.name] is not None:
                            val = float(parsed[blk.name])
                            if math.isfinite(val):
                                profile[blk.name] = round(max(blk.min_w, min(blk.max_w, val)), 1)
            except (json.JSONDecodeError, TypeError, ValueError):
                logger.warning("Corrupt load_profile_w JSON in calibration_state; using defaults")
        return profile

    def load_load_profile_quantiles(
        self,
        cfg: CalibrationConfig,
        fallback_profile: dict[str, float],
    ) -> dict[str, dict[str, float]]:
        """Load persisted P25/P50/P75 load profile quantiles per block, clamped and monotonic."""
        result: dict[str, dict[str, float]] = {
            blk.name: {
                "p25": round(float(fallback_profile.get(blk.name, blk.default_w)), 1),
                "p50": round(float(fallback_profile.get(blk.name, blk.default_w)), 1),
                "p75": round(float(fallback_profile.get(blk.name, blk.default_w)), 1),
            }
            for blk in cfg.load_profile_blocks
        }
        raw = self.get_state_text("load_profile_quantiles")
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    for blk in cfg.load_profile_blocks:
                        entry = parsed.get(blk.name)
                        if not isinstance(entry, dict):
                            continue
                        p25_r = entry.get("p25")
                        p50_r = entry.get("p50")
                        p75_r = entry.get("p75")
                        if p25_r is None or p50_r is None or p75_r is None:
                            continue
                        vals = [float(p25_r), float(p50_r), float(p75_r)]
                        if all(math.isfinite(v) for v in vals):
                            clamped = sorted(max(blk.min_w, min(blk.max_w, v)) for v in vals)
                            result[blk.name] = {
                                "p25": round(clamped[0], 1),
                                "p50": round(clamped[1], 1),
                                "p75": round(clamped[2], 1),
                            }
            except (json.JSONDecodeError, TypeError, ValueError):
                logger.warning("Corrupt load_profile_quantiles JSON in calibration_state; using fallback")
        return result

    def load_pv_multiplane_state(self) -> dict[str, Any] | None:
        raw = self.get_state_text("pv_multiplane_state_json")
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def save_pv_multiplane_state(
        self,
        state: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> None:
        self.set_state("pv_multiplane_state_json", value_text=json.dumps(state), now_utc=now_utc)

    def _load_optional_float_dict(self, key: str) -> dict[str, float] | None:
        raw = self.get_state_text(key)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                return None
            out: dict[str, float] = {}
            for k, v in parsed.items():
                if v is not None:
                    fv = float(v)
                    if math.isfinite(fv) and fv >= 0.0:
                        out[str(k)] = round(fv, 1)
            return out or None
        except (json.JSONDecodeError, TypeError, ValueError):
            return None

    def _load_optional_hourly_dict(self, key: str) -> dict[str, list[float]] | None:
        raw = self.get_state_text(key)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                return None
            out: dict[str, list[float]] = {}
            for k, arr in parsed.items():
                if isinstance(arr, list) and len(arr) == 24:
                    vals = [float(x) for x in arr]
                    if all(math.isfinite(v) and v >= 0.0 for v in vals):
                        out[str(k)] = [round(v, 1) for v in vals]
            return out or None
        except (json.JSONDecodeError, TypeError, ValueError):
            return None

    def _load_optional_num(self, key: str) -> float | None:
        row = self.get_state_row(key)
        if row is None or row["value_num"] is None:
            return None
        v = float(row["value_num"])
        return v if math.isfinite(v) else None

    def load_calibration(self, cfg: CalibrationConfig) -> CalibrationSnapshot:
        profile = self.load_load_profile(cfg)
        quantiles = self.load_load_profile_quantiles(cfg, profile)
        night_blk = cfg.night_block
        night_name = night_blk.name
        has_profile_json = self.get_state_row("load_profile_w") is not None
        legacy_base_row = self.get_state_row("base_load_w")

        if has_profile_json:
            # Always keep `base_load_w` synchronized with the configured night/first block
            # (prevents desync when user renames `night` -> `sleep` or tightens min_w/max_w)
            base_load_w = profile[night_name]
        elif legacy_base_row is not None and legacy_base_row["value_num"] is not None:
            # Backwards compatibility if only legacy `base_load_w` was seeded
            raw_legacy = float(legacy_base_row["value_num"])
            if math.isfinite(raw_legacy):
                base_load_w = round(max(night_blk.min_w, min(night_blk.max_w, raw_legacy)), 1)
                profile[night_name] = base_load_w
            else:
                logger.warning("Ignoring non-finite legacy base_load_w=%r in SQLite; using default", raw_legacy)
                base_load_w = profile[night_name]
        else:
            base_load_w = profile[night_name]

        raw_pv_factor = self.get_state_num("pv_factor", cfg.pv_factor_default)
        if math.isfinite(raw_pv_factor):
            pv_factor = max(cfg.pv_factor_min, min(cfg.pv_factor_max, raw_pv_factor))
        else:
            logger.warning(
                "Ignoring non-finite pv_factor=%r in SQLite; using default %.2f",
                raw_pv_factor,
                cfg.pv_factor_default,
            )
            pv_factor = cfg.pv_factor_default

        raw_rte = self.get_state_num("measured_rte", cfg.rte_default)
        if math.isfinite(raw_rte):
            measured_rte = max(cfg.rte_min, min(cfg.rte_max, raw_rte))
        else:
            logger.warning(
                "Ignoring non-finite measured_rte=%r in SQLite; using default %.2f",
                raw_rte,
                cfg.rte_default,
            )
            measured_rte = cfg.rte_default

        anchor_soc_row = self.get_state_row("rte_anchor_soc")
        anchor_chg_row = self.get_state_row("rte_anchor_chg_kwh")
        anchor_dis_row = self.get_state_row("rte_anchor_dis_kwh")
        return CalibrationSnapshot(
            base_load_w=base_load_w,
            pv_factor=pv_factor,
            measured_rte=measured_rte,
            load_profile_w=profile,
            load_profile_quantiles=quantiles,
            load_profile_coverable_w=self._load_optional_float_dict("load_profile_coverable_w"),
            load_profile_hourly_w=self._load_optional_hourly_dict("load_profile_hourly_w"),
            load_profile_hourly_coverable_w=self._load_optional_hourly_dict("load_profile_hourly_coverable_w"),
            away_base_load_w=self._load_optional_num("away_base_load_w"),
            pv_multiplane=self.load_pv_multiplane_state(),
            measured_usable_kwh=self._load_optional_num("measured_usable_kwh"),
            measured_standby_loss_w=self._load_optional_num("measured_standby_loss_w"),
            last_bms_drift_pct=self._load_optional_num("last_bms_drift_pct"),
            last_bms_drift_at=_parse_iso(self.get_state_text("last_bms_drift_at")),
            last_full_balance_at=_parse_iso(self.get_state_text("last_full_balance_at")),
            rte_anchor_ts=_parse_iso(self.get_state_text("rte_anchor_ts")),
            rte_anchor_soc=float(anchor_soc_row["value_num"])
            if anchor_soc_row and anchor_soc_row["value_num"] is not None
            else None,
            rte_anchor_chg_kwh=float(anchor_chg_row["value_num"])
            if anchor_chg_row and anchor_chg_row["value_num"] is not None
            else None,
            rte_anchor_dis_kwh=float(anchor_dis_row["value_num"])
            if anchor_dis_row and anchor_dis_row["value_num"] is not None
            else None,
        )

    def save_last_full_day_prices(
        self,
        buy_prices: list[float],
        *,
        now_utc: datetime | None = None,
    ) -> None:
        """Persist the latest full calendar day's buy prices (>=92q) for drift-free `v_end` fallback."""
        clean = [round(float(p), 5) for p in buy_prices if math.isfinite(float(p))]
        if len(clean) >= 92:
            self.set_state("last_full_day_buy_prices", value_text=json.dumps(clean), now_utc=now_utc)

    def load_last_full_day_prices(self) -> list[float] | None:
        raw = self.get_state_text("last_full_day_buy_prices")
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                vals = [float(x) for x in parsed if math.isfinite(float(x))]
                if len(vals) >= 92:
                    return vals
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Corrupt last_full_day_buy_prices JSON in calibration_state: %s", exc)
        return None

    def save_last_plan(self, plan_dict: dict[str, Any], *, now_utc: datetime | None = None) -> None:
        self.set_state("last_plan_json", value_text=json.dumps(plan_dict), now_utc=now_utc)

    def load_last_plan(self) -> dict[str, Any] | None:
        raw = self.get_state_text("last_plan_json")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.warning("Corrupt last_plan_json in calibration_state: %s", exc)
            return None

    def save_cached_price_slots(
        self,
        slots: list[PriceSlot],
        *,
        now_utc: datetime | None = None,
    ) -> None:
        """Persist freshly fetched EPEX price slots as compact JSON (survives restarts during outages)."""
        payload = [
            [
                _iso(s.start_utc),
                round(float(s.spot_eur_kwh), 5),
                round(float(s.buy_eur_kwh), 5),
                round(float(s.sell_eur_kwh), 5),
                1 if s.is_predicted else 0,
            ]
            for s in slots
            if math.isfinite(s.spot_eur_kwh)
            and math.isfinite(s.buy_eur_kwh)
            and math.isfinite(s.sell_eur_kwh)
        ]
        if payload:
            self.set_state("cached_price_slots_json", value_text=json.dumps(payload), now_utc=now_utc)

    def load_cached_price_slots(self) -> list[PriceSlot]:
        """Load persisted EPEX price slots, validating finiteness and timestamps safely."""
        raw = self.get_state_text("cached_price_slots_json")
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Corrupt cached_price_slots_json in SQLite (%s); starting with empty cache", exc)
            return []
        if not isinstance(parsed, list):
            logger.warning("Unexpected cached_price_slots_json type; starting with empty cache")
            return []
        slots: list[PriceSlot] = []
        for item in parsed:
            if not isinstance(item, list) or len(item) not in (4, 5):
                continue
            try:
                start_dt = _parse_iso(str(item[0]))
                spot = float(item[1])
                buy = float(item[2])
                sell = float(item[3])
                is_pred = bool(item[4]) if len(item) == 5 else False
            except (TypeError, ValueError):
                continue
            if start_dt is None or not (math.isfinite(spot) and math.isfinite(buy) and math.isfinite(sell)):
                continue
            slots.append(
                PriceSlot(
                    start_utc=start_dt,
                    end_utc=start_dt + timedelta(minutes=15),
                    spot_eur_kwh=spot,
                    buy_eur_kwh=buy,
                    sell_eur_kwh=sell,
                    is_predicted=is_pred,
                )
            )
        return slots

    def save_cached_pv_forecast(
        self,
        pv_forecast: dict[datetime, PvForecastSlot],
        *,
        now_utc: datetime | None = None,
    ) -> None:
        """Persist freshly fetched Open-Meteo PV forecast (+ optional DNI/DHI) as compact JSON."""
        payload = [
            [_iso(dt), round(float(slot.raw_w), 1), slot.dni_w_m2, slot.dhi_w_m2]
            for dt, slot in sorted(pv_forecast.items())
            if math.isfinite(slot.raw_w) and slot.raw_w >= 0.0
        ]
        if payload:
            self.set_state("cached_pv_forecast_json", value_text=json.dumps(payload), now_utc=now_utc)

    def load_cached_pv_forecast(self) -> dict[datetime, PvForecastSlot]:
        """Load persisted Open-Meteo PV forecast, dropping non-finite/corrupt entries safely."""
        raw = self.get_state_text("cached_pv_forecast_json")
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Corrupt cached_pv_forecast_json in SQLite (%s); starting with empty cache", exc)
            return {}
        if not isinstance(parsed, list):
            logger.warning("Unexpected cached_pv_forecast_json type; starting with empty cache")
            return {}
        result: dict[datetime, PvForecastSlot] = {}
        for item in parsed:
            if not isinstance(item, list) or len(item) not in (2, 4):
                continue
            try:
                dt = _parse_iso(str(item[0]))
                raw_w = float(item[1])
                dni = float(item[2]) if (len(item) == 4 and item[2] is not None) else None
                dhi = float(item[3]) if (len(item) == 4 and item[3] is not None) else None
            except (TypeError, ValueError):
                continue
            if dt is None or not math.isfinite(raw_w) or raw_w < 0.0:
                continue
            if dni is not None and (not math.isfinite(dni) or dni < 0.0):
                dni = None
            if dhi is not None and (not math.isfinite(dhi) or dhi < 0.0):
                dhi = None
            result[dt] = PvForecastSlot(start_utc=dt, raw_w=raw_w, dni_w_m2=dni, dhi_w_m2=dhi)
        return result

    def save_daily_counters(
        self,
        counters_by_day: dict[str, dict[str, int]],
        *,
        max_days: int = 3,
        now_utc: datetime | None = None,
    ) -> None:
        """Persist per-local-day operational counters (keeps at most `max_days` recent dates)."""
        kept_days = sorted(counters_by_day.keys())[-max(1, max_days) :]
        trimmed = {
            day: {
                "modbus_writes": int(counters_by_day[day].get("modbus_writes", 0)),
                "bms_glitches": int(counters_by_day[day].get("bms_glitches", 0)),
                "p1_stale_seconds": int(counters_by_day[day].get("p1_stale_seconds", 0)),
            }
            for day in kept_days
        }
        self.set_state("daily_counters_json", value_text=json.dumps(trimmed), now_utc=now_utc)

    def load_daily_counters(self) -> dict[str, dict[str, int]]:
        """Load per-local-day operational counters safely (empty dict on missing/corrupt JSON)."""
        raw = self.get_state_text("daily_counters_json")
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.warning("Corrupt daily_counters_json in calibration_state; starting fresh")
            return {}
        if not isinstance(parsed, dict):
            return {}
        result: dict[str, dict[str, int]] = {}
        for day, bucket in parsed.items():
            if not isinstance(day, str) or not isinstance(bucket, dict):
                continue
            try:
                result[day] = {
                    "modbus_writes": max(0, int(bucket.get("modbus_writes", 0))),
                    "bms_glitches": max(0, int(bucket.get("bms_glitches", 0))),
                    "p1_stale_seconds": max(0, int(bucket.get("p1_stale_seconds", 0))),
                }
            except (TypeError, ValueError):
                continue
        return result

    def create_backup(
        self,
        *,
        backup_dir: str | Path | None = None,
        day_str: str | None = None,
        retention_days: int = 7,
    ) -> Path | None:
        """Create a clean, atomic SQLite backup using a separate query-only WAL-safe connection.

        Does NOT acquire `self._lock`, writes to `.tmp` first and atomically replaces the final
        file with `os.replace()`, and prunes backups older than the newest `retention_days`.
        """
        if str(self.db_path) == ":memory:":
            return None

        target_dir = Path(backup_dir) if backup_dir else (self.db_path.parent / "backups")
        target_dir.mkdir(parents=True, exist_ok=True)
        tag = day_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        final_path = target_dir / f"venuspilot-{tag}.db"
        tmp_path = target_dir / f"venuspilot-{tag}.db.tmp"

        src_conn: sqlite3.Connection | None = None
        dst_conn: sqlite3.Connection | None = None
        try:
            # Separate standard connection + PRAGMA query_only=ON (WAL-safe; never touches main RLock)
            src_conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            src_conn.execute("PRAGMA query_only = ON;")
            if tmp_path.exists():
                tmp_path.unlink()
            dst_conn = sqlite3.connect(str(tmp_path))
            src_conn.backup(dst_conn, pages=100, sleep=0.05)
        except Exception:
            if dst_conn is not None:
                dst_conn.close()
                dst_conn = None
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as cleanup_exc:
                    logger.debug("Could not remove temp backup %s: %s", tmp_path, cleanup_exc)
            raise
        finally:
            if dst_conn is not None:
                dst_conn.close()
            if src_conn is not None:
                src_conn.close()

        try:
            os.replace(tmp_path, final_path)
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as cleanup_exc:
                    logger.debug("Could not remove temp backup %s: %s", tmp_path, cleanup_exc)
            raise

        # Prune older backups, keeping the newest `retention_days`
        keep = max(1, int(retention_days))
        existing = sorted(target_dir.glob("venuspilot-*.db"))
        for old_file in existing[:-keep]:
            try:
                old_file.unlink()
            except OSError as exc:
                logger.warning("Could not remove old backup %s: %s", old_file, exc)

        logger.info(
            "SQLite backup created at %s (%d backup(s) retained)",
            final_path,
            min(len(existing), keep),
            extra={"event": "daily_backup"},
        )
        return final_path

    # ------------------------------------------------------------------
    # Table 3: daily_summary
    # ------------------------------------------------------------------
    def upsert_daily_summary(self, summary: DailySummary) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO daily_summary (
                    day, base_load_w, pv_factor, measured_rte,
                    charged_kwh, discharged_kwh, savings_eur,
                    pv_pred_kwh, pv_actual_kwh, pv_error_kwh,
                    mode_switches, modbus_uptime_pct, balanced_full,
                    modbus_writes, modbus_eeprom_writes, modbus_shadow_writes, modbus_errors,
                    bms_glitches, p1_stale_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day) DO UPDATE SET
                    base_load_w          = excluded.base_load_w,
                    pv_factor            = excluded.pv_factor,
                    measured_rte         = excluded.measured_rte,
                    charged_kwh          = excluded.charged_kwh,
                    discharged_kwh       = excluded.discharged_kwh,
                    savings_eur          = excluded.savings_eur,
                    pv_pred_kwh          = excluded.pv_pred_kwh,
                    pv_actual_kwh        = excluded.pv_actual_kwh,
                    pv_error_kwh         = excluded.pv_error_kwh,
                    mode_switches        = excluded.mode_switches,
                    modbus_uptime_pct    = excluded.modbus_uptime_pct,
                    balanced_full        = excluded.balanced_full,
                    modbus_writes        = excluded.modbus_writes,
                    modbus_eeprom_writes = excluded.modbus_eeprom_writes,
                    modbus_shadow_writes = excluded.modbus_shadow_writes,
                    modbus_errors        = excluded.modbus_errors,
                    bms_glitches         = excluded.bms_glitches,
                    p1_stale_seconds     = excluded.p1_stale_seconds
                """,
                (
                    summary.day,
                    summary.base_load_w,
                    summary.pv_factor,
                    summary.measured_rte,
                    summary.charged_kwh,
                    summary.discharged_kwh,
                    summary.savings_eur,
                    summary.pv_pred_kwh,
                    summary.pv_actual_kwh,
                    summary.pv_error_kwh,
                    summary.mode_switches,
                    summary.modbus_uptime_pct,
                    1 if summary.balanced_full else 0,
                    int(summary.modbus_writes),
                    int(summary.modbus_eeprom_writes),
                    int(summary.modbus_shadow_writes),
                    int(summary.modbus_errors),
                    int(summary.bms_glitches),
                    int(summary.p1_stale_seconds),
                ),
            )

    @staticmethod
    def _row_to_daily_summary(row: sqlite3.Row) -> DailySummary:
        keys = set(row.keys())
        return DailySummary(
            day=row["day"],
            base_load_w=float(row["base_load_w"]),
            pv_factor=float(row["pv_factor"]),
            measured_rte=float(row["measured_rte"]),
            charged_kwh=float(row["charged_kwh"]),
            discharged_kwh=float(row["discharged_kwh"]),
            savings_eur=float(row["savings_eur"]),
            pv_pred_kwh=float(row["pv_pred_kwh"] or 0.0),
            pv_actual_kwh=float(row["pv_actual_kwh"] or 0.0),
            pv_error_kwh=float(row["pv_error_kwh"] or 0.0),
            mode_switches=int(row["mode_switches"] or 0),
            modbus_uptime_pct=float(row["modbus_uptime_pct"] or 0.0),
            balanced_full=bool(row["balanced_full"]),
            modbus_writes=int(row["modbus_writes"] or 0),
            modbus_eeprom_writes=int(row["modbus_eeprom_writes"] or 0) if "modbus_eeprom_writes" in keys else 0,
            modbus_shadow_writes=int(row["modbus_shadow_writes"] or 0) if "modbus_shadow_writes" in keys else 0,
            modbus_errors=int(row["modbus_errors"] or 0) if "modbus_errors" in keys else 0,
            bms_glitches=int(row["bms_glitches"] or 0),
            p1_stale_seconds=int(row["p1_stale_seconds"] or 0),
        )

    def get_daily_summary(self, day: str) -> DailySummary | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM daily_summary WHERE day = ?", (day,)).fetchone()
        if row is None:
            return None
        return self._row_to_daily_summary(row)

    def get_recent_daily_summaries(self, days: int = 7) -> list[DailySummary]:
        """Return up to the `days` most recent daily summary rows in chronological ascending order."""
        limit = max(1, int(days))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM daily_summary ORDER BY day DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_daily_summary(r) for r in reversed(rows)]

    # ------------------------------------------------------------------
    # Table 4: event_log (bounded persistent log: max 1,000 rows, max 30 days)
    # ------------------------------------------------------------------
    def _prune_event_log_locked(
        self,
        *,
        max_rows: int = EVENT_LOG_MAX_ROWS,
        retention_days: int = EVENT_LOG_RETENTION_DAYS,
        now_utc: datetime | None = None,
    ) -> int:
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cutoff = _iso(ts_now - timedelta(days=max(1, int(retention_days))))
        cur_age = self._conn.execute(
            "DELETE FROM event_log WHERE last_seen_utc < ?",
            (cutoff,),
        )
        deleted = max(cur_age.rowcount, 0)

        cap = max(1, int(max_rows))
        row_count = int(self._conn.execute("SELECT COUNT(*) FROM event_log").fetchone()[0])
        if row_count > cap:
            cur_cap = self._conn.execute(
                """
                DELETE FROM event_log
                WHERE id NOT IN (
                    SELECT id FROM event_log
                    ORDER BY last_seen_utc DESC, id DESC
                    LIMIT ?
                )
                """,
                (cap,),
            )
            deleted += max(cur_cap.rowcount, 0)
        return deleted

    def prune_event_log(
        self,
        *,
        max_rows: int = EVENT_LOG_MAX_ROWS,
        retention_days: int = EVENT_LOG_RETENTION_DAYS,
        now_utc: datetime | None = None,
    ) -> int:
        """Enforce hard retention caps on `event_log` (max 1,000 rows and max 30 days)."""
        with self._lock:
            if self._closed:
                return 0
            with self._conn:
                return self._prune_event_log_locked(
                    max_rows=max_rows,
                    retention_days=retention_days,
                    now_utc=now_utc,
                )

    def save_event_log(
        self,
        *,
        level: str,
        component: str,
        message: str,
        event: str | None = None,
        traceback_text: str | None = None,
        now_utc: datetime | None = None,
        dedup_window_s: float = 300.0,
        max_rows: int = EVENT_LOG_MAX_ROWS,
        retention_days: int = EVENT_LOG_RETENTION_DAYS,
    ) -> int:
        """Insert or deduplicate (within 5 min) an event_log entry and enforce hard table bounds."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts_iso = _iso(ts_now)
        dedup_cutoff = _iso(ts_now - timedelta(seconds=max(0.0, float(dedup_window_s))))
        raw_level = level.upper()
        norm_level = {"WARN": "WARNING", "FATAL": "CRITICAL"}.get(raw_level, raw_level)
        if norm_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            norm_level = "INFO"

        with self._lock:
            if self._closed:
                return 0
            with self._conn:
                existing = self._conn.execute(
                    """
                    SELECT id FROM event_log
                    WHERE component = ? AND level = ? AND message = ? AND last_seen_utc >= ?
                    ORDER BY last_seen_utc DESC, id DESC
                    LIMIT 1
                    """,
                    (component, norm_level, message, dedup_cutoff),
                ).fetchone()

                if existing is not None:
                    row_id = int(existing["id"])
                    self._conn.execute(
                        """
                        UPDATE event_log
                        SET count = count + 1,
                            last_seen_utc = ?,
                            event = COALESCE(?, event),
                            traceback = COALESCE(?, traceback)
                        WHERE id = ?
                        """,
                        (ts_iso, event, traceback_text, row_id),
                    )
                else:
                    cur = self._conn.execute(
                        """
                        INSERT INTO event_log (
                            first_seen_utc, last_seen_utc, count, level, component,
                            event, message, traceback
                        ) VALUES (?, ?, 1, ?, ?, ?, ?, ?)
                        """,
                        (ts_iso, ts_iso, norm_level, component, event, message, traceback_text),
                    )
                    row_id = int(cur.lastrowid or 0)
                    self._prune_event_log_locked(
                        max_rows=max_rows,
                        retention_days=retention_days,
                        now_utc=ts_now,
                    )
                return row_id

    def get_event_logs(
        self,
        *,
        min_level: str = "WARNING",
        component: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Query persisted `event_log` rows sorted newest first (`last_seen_utc DESC`)."""
        level_ranks = {
            "DEBUG": 10,
            "INFO": 20,
            "WARN": 30,
            "WARNING": 30,
            "ERROR": 40,
            "FATAL": 50,
            "CRITICAL": 50,
        }
        min_rank = level_ranks.get(min_level.upper(), 30)
        capped_limit = max(1, min(int(limit), RING_BUFFER_MAXLEN))
        comp_clean = component.strip().lower() if component and component.strip() else None

        with self._lock:
            if self._closed:
                return []
            if comp_clean is not None:
                short_comp = comp_clean.removeprefix("venuspilot.")
                rows = self._conn.execute(
                    """
                    SELECT first_seen_utc, last_seen_utc, count, level, component, event, message, traceback
                    FROM event_log
                    WHERE (
                        CASE UPPER(level)
                            WHEN 'DEBUG' THEN 10
                            WHEN 'INFO' THEN 20
                            WHEN 'WARN' THEN 30
                            WHEN 'WARNING' THEN 30
                            WHEN 'ERROR' THEN 40
                            WHEN 'FATAL' THEN 50
                            WHEN 'CRITICAL' THEN 50
                            ELSE 0
                        END
                    ) >= ?
                      AND (LOWER(component) = ? OR LOWER(component) = ?)
                    ORDER BY last_seen_utc DESC, id DESC
                    LIMIT ?
                    """,
                    (min_rank, comp_clean, short_comp, capped_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT first_seen_utc, last_seen_utc, count, level, component, event, message, traceback
                    FROM event_log
                    WHERE (
                        CASE UPPER(level)
                            WHEN 'DEBUG' THEN 10
                            WHEN 'INFO' THEN 20
                            WHEN 'WARN' THEN 30
                            WHEN 'WARNING' THEN 30
                            WHEN 'ERROR' THEN 40
                            WHEN 'FATAL' THEN 50
                            WHEN 'CRITICAL' THEN 50
                            ELSE 0
                        END
                    ) >= ?
                    ORDER BY last_seen_utc DESC, id DESC
                    LIMIT ?
                    """,
                    (min_rank, capped_limit),
                ).fetchall()

        return [
            {
                "source": "db",
                "first_seen_utc": str(r["first_seen_utc"]),
                "last_seen_utc": str(r["last_seen_utc"]),
                "count": int(r["count"]),
                "level": str(r["level"]),
                "component": str(r["component"]),
                "event": str(r["event"]) if r["event"] is not None else None,
                "message": str(r["message"]),
                "traceback": str(r["traceback"]) if r["traceback"] is not None else None,
            }
            for r in rows
        ]
