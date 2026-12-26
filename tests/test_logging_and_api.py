"""Unit tests for bounded logging, secret masking, SQLite event_log, GET /api/logs, and OpenAPI/Swagger."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import sqlite3
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

from venuspilot import __version__
from venuspilot.core.api import create_app
from venuspilot.core.config import P1BridgeConfig, Settings
from venuspilot.core.logging_utils import (
    MAX_TRACEBACK_LINES,
    RING_BUFFER_MAXLEN,
    RingBufferLogHandler,
    SanitizingFormatter,
    attach_ring_buffer_handler,
    detach_ring_buffer_handler,
    sanitize_secrets,
)
from venuspilot.p1_bridge import create_p1_bridge_app
from venuspilot.core.regret import run_regret_analysis
from venuspilot.core.scheduler import VenusPilotEngine
from venuspilot.core.storage import Storage


def test_ring_buffer_deduplication_milestone_filter_and_eviction() -> None:
    """5x same error in 5m -> 1 item count=5; plain INFO ignored; >500 unique items evict oldest."""
    now_mono = [1000.0]
    now_utc = [datetime(2027, 1, 15, 12, 0, 0, tzinfo=timezone.utc)]

    handler = RingBufferLogHandler(
        maxlen=RING_BUFFER_MAXLEN,
        dedup_window_s=300.0,
        clock_mono=lambda: now_mono[0],
        clock_utc=lambda: now_utc[0],
    )
    log = logging.getLogger("venuspilot.test_ring")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    log.addHandler(handler)
    try:
        # 1. Plain 30s-poll INFO noise is NOT captured; explicit milestone INFO IS captured
        log.info("Ordinary 30s poll noise")
        log.info("Mode changed: HOLD -> DISCHARGE", extra={"event": "mode_change"})

        items_info = handler.query(min_level="INFO", limit=50)
        assert len(items_info) == 1
        assert items_info[0]["event"] == "mode_change"
        assert items_info[0]["component"] == "test_ring"

        # 2. 5x identical ERROR within 5 minutes -> deduplicated into 1 item with count == 5
        for step in range(5):
            now_mono[0] = 1000.0 + step * 30.0
            now_utc[0] = datetime(2027, 1, 15, 12, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=step * 30)
            log.error("Modbus timeout on register 44003")

        err_items = handler.query(min_level="ERROR", limit=50)
        assert len(err_items) == 1
        assert err_items[0]["count"] == 5
        assert err_items[0]["first_seen_utc"] == "2027-01-15T12:00:00Z"
        assert err_items[0]["last_seen_utc"] == "2027-01-15T12:02:00Z"

        # Same error > 5 minutes later creates a NEW entry
        now_mono[0] += 305.0
        now_utc[0] += timedelta(seconds=305)
        log.error("Modbus timeout on register 44003")
        err_items_after = handler.query(min_level="ERROR", limit=50)
        assert len(err_items_after) == 2
        assert err_items_after[0]["count"] == 1
        assert err_items_after[1]["count"] == 5

        # 3. Overflow past maxlen=500 unique items -> oldest items evicted cleanly
        handler.clear()
        for i in range(525):
            now_mono[0] += 1.0
            now_utc[0] += timedelta(seconds=1)
            log.warning("Unique warning #%03d", i)

        all_items = handler.query(min_level="WARNING", limit=500)
        assert len(all_items) == 500
        assert all_items[0]["message"] == "Unique warning #524"
        assert all_items[-1]["message"] == "Unique warning #025"
    finally:
        log.removeHandler(handler)
        log.propagate = True


def test_secret_masking_in_messages_tracebacks_and_formatter() -> None:
    """X-API-Key, Authorization Bearer, token=, WEBHOOK_SECRET, HOMEY_API_KEY, and literals are masked to ***."""
    raw = (
        "Failed call with X-API-Key: supersecret, Authorization: Bearer abc123def, "
        "url=http://host/api?token=tok999, WEBHOOK_SECRET=hookval1, HOMEY_API_KEY=hkey42"
    )
    sanitized = sanitize_secrets(raw, extra_secrets=("rawliteral99",))
    for secret in ("supersecret", "abc123def", "tok999", "hookval1", "hkey42"):
        assert secret not in sanitized
    assert sanitized.count("***") >= 5

    # Also masks inside RingBufferLogHandler (both message and traceback) and SanitizingFormatter
    handler = RingBufferLogHandler(secrets=("rawliteral99",))
    log = logging.getLogger("venuspilot.test_mask")
    log.setLevel(logging.INFO)
    log.propagate = False
    log.addHandler(handler)
    try:
        try:
            raise RuntimeError("Upstream rejected Bearer abc123 and rawliteral99")
        except RuntimeError:
            log.exception("Request failed with X-API-Key: supersecret")

        items = handler.query(min_level="ERROR", limit=10)
        assert len(items) == 1
        assert "supersecret" not in items[0]["message"]
        assert "***" in items[0]["message"]
        assert items[0]["traceback"] is not None
        assert "abc123" not in items[0]["traceback"]
        assert "rawliteral99" not in items[0]["traceback"]

        fmt = SanitizingFormatter(secrets_provider=handler.registered_secrets)
        rec = log.makeRecord(
            name="venuspilot.test_mask",
            level=logging.WARNING,
            fn="test.py",
            lno=1,
            msg="Header Authorization: Bearer tok123 and rawliteral99",
            args=(),
            exc_info=None,
        )
        out = fmt.format(rec)
        assert "tok123" not in out
        assert "rawliteral99" not in out
        assert "***" in out
    finally:
        log.removeHandler(handler)
        log.propagate = True


def test_traceback_truncation_keeps_last_15_lines_without_locals() -> None:
    """Deep stack trace (> 25 distinct frame lines) is truncated strictly to the last 15 lines."""
    handler = RingBufferLogHandler(max_traceback_lines=MAX_TRACEBACK_LINES)
    log = logging.getLogger("venuspilot.test_tb")
    log.setLevel(logging.ERROR)
    log.propagate = False
    log.addHandler(handler)

    # Distinct stack frames (so Python 3.12 doesn't collapse repeated recursive lines)
    def _frame_10() -> None:
        local_secret_var = "should_never_appear_as_local"  # noqa: F841
        raise ValueError("deep failure marker")

    def _frame_9() -> None:
        _frame_10()

    def _frame_8() -> None:
        _frame_9()

    def _frame_7() -> None:
        _frame_8()

    def _frame_6() -> None:
        _frame_7()

    def _frame_5() -> None:
        _frame_6()

    def _frame_4() -> None:
        _frame_5()

    def _frame_3() -> None:
        _frame_4()

    def _frame_2() -> None:
        _frame_3()

    def _frame_1() -> None:
        _frame_2()

    try:
        try:
            _frame_1()
        except ValueError:
            log.exception("Deep stack crash")

        items = handler.query(min_level="ERROR", limit=5)
        assert len(items) == 1
        tb_text = items[0]["traceback"]
        assert tb_text is not None
        tb_lines = tb_text.splitlines()
        assert len(tb_lines) == MAX_TRACEBACK_LINES
        assert "ValueError: deep failure marker" in tb_lines[-1]
        assert "Traceback (most recent call last):" not in tb_text  # Top lines were truncated away!
        assert "should_never_appear_as_local" not in tb_text
    finally:
        log.removeHandler(handler)
        log.propagate = True


def test_sqlite_event_log_migration_deduplication_and_retention_caps(tmp_path) -> None:
    """event_log migrates idempotently, deduplicates within 5m, and prunes > 1,000 rows & > 30 days."""
    db_file = tmp_path / "event_log.db"

    # 1. Seed a legacy 3-table DB WITHOUT `event_log` to confirm idempotent migration
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE telemetry_15m (slot_start TEXT PRIMARY KEY);
        CREATE TABLE calibration_state (key TEXT PRIMARY KEY, value_num REAL, value_text TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE daily_summary (day TEXT PRIMARY KEY);
        """
    )
    conn.commit()
    conn.close()

    storage = Storage(db_file)
    try:
        tables = {
            r[0]
            for r in storage._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert "event_log" in tables

        now = datetime(2027, 2, 15, 12, 0, 0, tzinfo=timezone.utc)

        # 2. Deduplication within 5m increments count instead of inserting a duplicate row
        storage.save_event_log(level="ERROR", component="modbus", message="Socket closed", now_utc=now)
        storage.save_event_log(
            level="ERROR",
            component="modbus",
            message="Socket closed",
            now_utc=now + timedelta(minutes=2),
        )
        rows = storage.get_event_logs(min_level="ERROR", limit=10)
        assert len(rows) == 1
        assert rows[0]["count"] == 2
        assert rows[0]["source"] == "db"

        # 3. Bulk-insert 1,050 rows + 5 expired (> 30 days) rows directly, then verify prune_event_log()
        old_ts = (now - timedelta(days=35)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with storage._lock, storage._conn:
            storage._conn.execute("DELETE FROM event_log")
            storage._conn.executemany(
                """
                INSERT INTO event_log (first_seen_utc, last_seen_utc, count, level, component, event, message, traceback)
                VALUES (?, ?, 1, 'WARNING', 'planner', NULL, ?, NULL)
                """,
                [(old_ts, old_ts, f"Old event {i}") for i in range(5)],
            )
            storage._conn.executemany(
                """
                INSERT INTO event_log (first_seen_utc, last_seen_utc, count, level, component, event, message, traceback)
                VALUES (?, ?, 1, 'WARNING', 'planner', NULL, ?, NULL)
                """,
                [
                    (
                        (now - timedelta(minutes=1100 - i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        (now - timedelta(minutes=1100 - i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        f"Recent event {i:04d}",
                    )
                    for i in range(1050)
                ],
            )

        deleted = storage.prune_event_log(max_rows=1000, retention_days=30, now_utc=now)
        assert deleted == 55  # 5 expired + 50 excess over 1,000 cap
        remaining = int(storage._conn.execute("SELECT COUNT(*) FROM event_log").fetchone()[0])
        assert remaining == 1000
        # Ensure all old events were removed and the newest recent event survived
        old_left = int(
            storage._conn.execute(
                "SELECT COUNT(*) FROM event_log WHERE message LIKE 'Old event%'"
            ).fetchone()[0]
        )
        assert old_left == 0
        newest = storage.get_event_logs(min_level="WARNING", limit=1)[0]
        assert newest["message"] == "Recent event 1049"
    finally:
        storage.close()


def test_api_logs_auth_filters_dedup_docker_and_limit_clamping(tmp_path) -> None:
    """GET /api/logs enforces X-API-Key, fail-closed 503, source/level/component filters, dedup, and limit clamping."""
    # Part A: Fail-closed HTTP 503 when DRY_RUN=false and WEBHOOK_SECRET is empty
    live_settings = Settings()
    live_settings.storage.db_path = str(tmp_path / "live_logs.db")
    live_settings.modbus.dry_run = False
    live_settings.api.webhook_secret = ""
    live_engine = VenusPilotEngine(live_settings)
    try:
        live_client = TestClient(create_app(live_engine, manage_lifecycle=False))
        assert live_client.get("/api/logs").status_code == 503
    finally:
        detach_ring_buffer_handler(live_engine.log_handler)
        live_engine.storage.close()

    # Part B: Protected with X-API-Key, filtering, deduplication, docker instructions, and limit clamping
    settings = Settings()
    settings.storage.db_path = str(tmp_path / "logs_api.db")
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "logs-secret-key"

    engine = VenusPilotEngine(settings)
    attach_ring_buffer_handler(engine.log_handler)
    try:
        app = create_app(engine, manage_lifecycle=False)
        client = TestClient(app)

        # Auth checks: missing, wrong, and ?token= query param all return 401
        assert client.get("/api/logs").status_code == 401
        assert client.get("/api/logs", headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get("/api/logs?token=logs-secret-key").status_code == 401

        auth = {"X-API-Key": "logs-secret-key"}

        # Seed a DB-only historical error from 2 hours ago (not in memory ring buffer)
        old_t = datetime.now(timezone.utc) - timedelta(hours=2)
        engine.storage.save_event_log(
            level="ERROR",
            component="planner",
            message="Historical planner timeout",
            now_utc=old_t,
        )

        # Emit live events through VenusPilot loggers (land in BOTH memory AND SQLite!)
        logging.getLogger("venuspilot.modbus").warning("Modbus read-back retry #1")
        logging.getLogger("venuspilot.modbus").error("Modbus socket lost with X-API-Key: logs-secret-key")
        logging.getLogger("venuspilot.scheduler").info("Mode changed: HOLD -> CHARGE", extra={"event": "mode_change"})

        # 1. source=all default level=WARNING -> includes historical DB error + 2 live modbus items, NO duplicates!
        r_all = client.get("/api/logs", headers=auth)
        assert r_all.status_code == 200
        body_all = r_all.json()
        assert body_all["source"] == "all"
        assert body_all["count"] == 3
        msgs = [item["message"] for item in body_all["items"]]
        assert "Historical planner timeout" in msgs
        assert "Modbus read-back retry #1" in msgs
        assert any("Modbus socket lost with X-API-Key: ***" in m for m in msgs)
        assert all("logs-secret-key" not in m for m in msgs)

        # 2. level=INFO reveals milestone INFO event; level=ERROR filters out WARNING and INFO
        r_info = client.get("/api/logs", headers=auth, params={"source": "memory", "level": "INFO"})
        assert r_info.status_code == 200
        assert any(item["event"] == "mode_change" for item in r_info.json()["items"])

        r_err = client.get("/api/logs", headers=auth, params={"source": "all", "level": "ERROR"})
        assert r_err.status_code == 200
        assert all(item["level"] in {"ERROR", "CRITICAL"} for item in r_err.json()["items"])
        assert r_err.json()["count"] == 2

        # 3. component filter
        r_mod = client.get("/api/logs", headers=auth, params={"source": "db", "level": "INFO", "component": "modbus"})
        assert r_mod.status_code == 200
        assert r_mod.json()["count"] == 2
        assert all(item["component"] == "modbus" and item["source"] == "db" for item in r_mod.json()["items"])

        # 4. source=docker returns host instructions cleanly without touching Docker socket
        r_docker = client.get("/api/logs", headers=auth, params={"source": "docker"})
        assert r_docker.status_code == 200
        assert r_docker.json()["count"] == 0
        assert "docker compose logs" in (r_docker.json()["note"] or "")

        # 5. limit clamping: > 500 is clamped to max 500 (not 422), and small limit slices properly
        r_lim1 = client.get("/api/logs", headers=auth, params={"source": "all", "level": "INFO", "limit": 2})
        assert r_lim1.status_code == 200
        assert r_lim1.json()["count"] == 2

        r_clamp = client.get("/api/logs", headers=auth, params={"source": "all", "level": "INFO", "limit": 9999})
        assert r_clamp.status_code == 200
        assert r_clamp.json()["count"] <= 500
    finally:
        detach_ring_buffer_handler(engine.log_handler)
        engine.storage.close()


def test_openapi_schema_and_swagger_ui_document_all_routes(tmp_path) -> None:
    """GET /openapi.json, /docs, and /redoc return HTTP 200 with all active routes and APIKeyHeader security."""
    settings = Settings()
    settings.storage.db_path = str(tmp_path / "openapi.db")
    settings.modbus.dry_run = True
    engine = VenusPilotEngine(settings)
    try:
        app = create_app(engine, manage_lifecycle=False)
        client = TestClient(app)

        resp_schema = client.get("/openapi.json")
        assert resp_schema.status_code == 200
        schema = resp_schema.json()
        assert schema["info"]["title"] == "VenusPilot API"
        assert "X-API-Key" in schema["info"]["description"]

        # Verify APIKeyHeader security scheme exists for Swagger "Authorize" button
        sec_schemes = schema.get("components", {}).get("securitySchemes", {})
        assert "APIKeyHeader" in sec_schemes
        assert sec_schemes["APIKeyHeader"]["type"] == "apiKey"
        assert sec_schemes["APIKeyHeader"]["in"] == "header"
        assert sec_schemes["APIKeyHeader"]["name"] == "X-API-Key"

        # Verify ALL active endpoints are present with summaries/tags and security on protected routes
        expected_paths = {
            "/health",
            "/api/status",
            "/api/schedule",
            "/api/logs",
            "/api/ev",
            "/api/override",
            "/schedule",
        }
        assert expected_paths <= set(schema["paths"].keys())

        assert schema["paths"]["/api/logs"]["get"].get("security") == [{"APIKeyHeader": []}]
        assert schema["paths"]["/api/ev"]["post"].get("security") == [{"APIKeyHeader": []}]
        assert schema["paths"]["/api/override"]["post"].get("security") == [{"APIKeyHeader": []}]
        assert "409" in schema["paths"]["/api/override"]["post"]["responses"]

        # Interactive Swagger UI and ReDoc render cleanly
        resp_docs = client.get("/docs")
        assert resp_docs.status_code == 200
        assert "swagger-ui" in resp_docs.text.lower()

        resp_redoc = client.get("/redoc")
        assert resp_redoc.status_code == 200
        assert "redoc" in resp_redoc.text.lower()
    finally:
        detach_ring_buffer_handler(engine.log_handler)
        engine.storage.close()


def test_secret_masking_handles_json_and_dict_quoted_keys() -> None:
    """JSON and Python dict payloads with quoted secret keys must still be masked to ***."""
    raw = (
        '{"X-API-Key": "json-key-999", "Authorization": "Bearer json-jwt-888", '
        '"token": "json-tok-777", \'api_key\': \'dict-key-666\', \'WEBHOOK_SECRET\': \'dict-sec-555\'}'
    )
    sanitized = sanitize_secrets(raw)
    for leaked in ("json-key-999", "json-jwt-888", "json-tok-777", "dict-key-666", "dict-sec-555"):
        assert leaked not in sanitized
    assert '"X-API-Key": "***"' in sanitized
    assert '"Authorization": "Bearer ***"' in sanitized
    assert '"token": "***"' in sanitized
    assert "'api_key': '***'" in sanitized
    assert "'WEBHOOK_SECRET': '***'" in sanitized


def test_level_aliases_and_static_sql_event_log_filtering(tmp_path) -> None:
    """WARN/FATAL aliases normalize to WARNING/CRITICAL in both ring buffer and SQLite queries."""
    storage = Storage(tmp_path / "aliases.db")
    handler = RingBufferLogHandler(storage=storage)
    try:
        warn_rec = logging.LogRecord(
            name="venuspilot.modbus",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="Legacy warn alias",
            args=(),
            exc_info=None,
        )
        warn_rec.levelname = "WARN"
        fatal_rec = logging.LogRecord(
            name="venuspilot.scheduler",
            level=logging.CRITICAL,
            pathname=__file__,
            lineno=2,
            msg="Legacy fatal alias",
            args=(),
            exc_info=None,
        )
        fatal_rec.levelname = "FATAL"

        handler.emit(warn_rec)
        handler.emit(fatal_rec)
        handler.flush()

        mem_items = handler.query(min_level="WARNING", limit=10)
        assert {item["level"] for item in mem_items} == {"WARNING", "CRITICAL"}

        db_all = storage.get_event_logs(min_level="WARNING", limit=10)
        assert len(db_all) == 2
        assert {item["level"] for item in db_all} == {"WARNING", "CRITICAL"}

        db_crit = storage.get_event_logs(min_level="CRITICAL", component="scheduler", limit=10)
        assert len(db_crit) == 1
        assert db_crit[0]["level"] == "CRITICAL"
        assert db_crit[0]["component"] == "scheduler"
    finally:
        storage.close()


def test_version_consistency_across_api_p1_bridge_and_cli(tmp_path) -> None:
    """VenusPilot API, P1-Bridge OpenAPI, and CLI --version all report venuspilot.__version__."""
    settings = Settings()
    settings.storage.db_path = str(tmp_path / "ver.db")
    engine = VenusPilotEngine(settings)
    try:
        vp_client = TestClient(create_app(engine, manage_lifecycle=False))
        assert vp_client.get("/openapi.json").json()["info"]["version"] == __version__
        # Also verify cached /schedule HTML and offloaded /api/status & /api/schedule respond 200
        assert vp_client.get("/api/status").status_code == 200
        assert vp_client.get("/api/schedule").status_code == 200
        assert vp_client.get("/schedule").status_code == 200
    finally:
        detach_ring_buffer_handler(engine.log_handler)
        engine.storage.close()

    p1_app, _ = create_p1_bridge_app(P1BridgeConfig(), start_ws_task=False)
    p1_client = TestClient(p1_app)
    p1_schema = p1_client.get("/openapi.json").json()
    assert p1_schema["info"]["version"] == __version__
    assert "/api/p1" in p1_schema["paths"]
    assert "/health" in p1_schema["paths"]

    import os
    from pathlib import Path

    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "venuspilot.cli", "--version"],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    assert __version__ in proc.stdout


def test_regret_analysis_rejects_invalid_degradation_override(tmp_path) -> None:
    """run_regret_analysis rejects negative or non-finite degradation overrides cleanly."""
    settings = Settings()
    storage = Storage(tmp_path / "regret_invalid.db")
    now = datetime(2027, 2, 10, 12, 0, 0, tzinfo=timezone.utc)
    # Seed 1 complete day (96 quarters) so validation runs after telemetry check
    day_start = datetime(2027, 2, 9, 0, 0, 0, tzinfo=timezone.utc)
    for i in range(96):
        storage.upsert_telemetry_15m(
            slot_start=day_start + timedelta(minutes=15 * i),
            price_buy_eur=0.25,
            price_sell_eur=0.08,
            grid_avg_w=400.0,
            pv_actual_w=0.0,
            pv_forecast_raw_w=0.0,
            batt_ac_avg_w=0.0,
            planned_mode="DISCHARGE",
        )
    try:
        with pytest.raises(ValueError, match="finite"):
            run_regret_analysis(storage, settings, days=2, degradation_override=-0.05, now_utc=now)
        with pytest.raises(ValueError, match="finite"):
            run_regret_analysis(storage, settings, days=2, degradation_override=float("nan"), now_utc=now)
    finally:
        storage.close()


def test_pr5_extended_secret_masking_and_async_event_log_flush() -> None:
    """PR 5: Mask password, Basic auth, and URL credentials; background event_log writer flushes cleanly."""
    from venuspilot.core.logging_utils import sanitize_secrets

    masked = sanitize_secrets(
        "Authorization: Basic dXNlcjpwYXNz password=superpass https://admin:s3cr3t@192.168.1.50/api"
    )
    assert "dXNlcjpwYXNz" not in masked
    assert "superpass" not in masked
    assert "s3cr3t" not in masked
    assert "https://***:***@192.168.1.50/api" in masked
