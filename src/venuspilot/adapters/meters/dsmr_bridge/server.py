"""Standalone P1-Bridge FastAPI service serving `/api/p1` and `/health` from any `P1Source`."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
import signal
import time
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
import uvicorn

from venuspilot import __version__
from venuspilot.adapters.meters.dsmr_bridge.dsmr_parser import (
    DsmrStreamBuffer,
    compute_dsmr_crc16,
    has_non_ascii_bytes,
    parse_dsmr_telegram,
    verify_dsmr_crc,
)
from venuspilot.adapters.meters.dsmr_bridge.sources.homey_dongle_ws import (
    consume_dongle_websocket,
)
from venuspilot.adapters.registry import create_p1_source
from venuspilot.core.config import P1BridgeConfig, load_settings
from venuspilot.core.logging_utils import configure_logging
from venuspilot.core.models import MeterReading

logger = logging.getLogger("venuspilot.p1_bridge")

__all__ = [
    "BridgeState",
    "DsmrStreamBuffer",
    "compute_dsmr_crc16",
    "consume_dongle_websocket",
    "create_p1_bridge_app",
    "has_non_ascii_bytes",
    "parse_dsmr_telegram",
    "run",
    "verify_dsmr_crc",
]


@dataclass
class BridgeState:
    """In-memory live telemetry and health counters for the P1 bridge."""

    stale_after_s: float = 15.0
    stale_http_mode: str = "503"
    max_plausible_power_w: float = 30000.0
    latest: MeterReading | None = None
    connected: bool = False
    telegrams_received: int = 0
    crc_errors: int = 0
    non_ascii_errors: int = 0
    implausible_power_errors: int = 0
    reconnects: int = 0
    last_error: str | None = None
    _was_stale: bool = False

    def update(self, reading: MeterReading) -> None:
        if self._was_stale:
            logger.info(
                "P1 data fresh again (power=%.1f W after stale period)",
                reading.power_w,
            )
            self._was_stale = False
        self.latest = reading
        self.telegrams_received += 1
        self.last_error = None

    def snapshot(
        self,
        now: datetime | None = None,
        *,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        if self.latest is None or self.latest.updated_at is None:
            return {
                "power_w": None,
                "import_w": None,
                "export_w": None,
                "import_t1_kwh": None,
                "import_t2_kwh": None,
                "export_t1_kwh": None,
                "export_t2_kwh": None,
                "updated_at": None,
                "age_s": None,
                "stale": True,
            }

        if now is None and self.latest.received_monotonic is not None:
            cur_mono = now_mono if now_mono is not None else time.monotonic()
            age_s = max(0.0, cur_mono - self.latest.received_monotonic)
        else:
            ts_now = now or datetime.now(timezone.utc)
            age_s = max(0.0, (ts_now - self.latest.updated_at).total_seconds())

        stale = age_s > self.stale_after_s
        if stale and not self._was_stale:
            self._was_stale = True
            action = (
                "returning 0 W (stale_http_mode=zero)"
                if self.stale_http_mode == "zero"
                else "returning HTTP 503"
            )
            logger.warning(
                "P1 data became STALE (age=%.1fs > %.1fs threshold); %s",
                age_s,
                self.stale_after_s,
                action,
            )
        return {
            "power_w": self.latest.power_w,
            "import_w": self.latest.import_w,
            "export_w": self.latest.export_w,
            "import_t1_kwh": self.latest.import_t1_kwh,
            "import_t2_kwh": self.latest.import_t2_kwh,
            "export_t1_kwh": self.latest.export_t1_kwh,
            "export_t2_kwh": self.latest.export_t2_kwh,
            "updated_at": self.latest.updated_at.isoformat(),
            "age_s": round(age_s, 2),
            "stale": stale,
        }


def create_p1_bridge_app(
    config: P1BridgeConfig,
    *,
    start_ws_task: bool = True,
) -> tuple[FastAPI, BridgeState]:
    """Create FastAPI application for the standalone P1-Bridge service."""
    state = BridgeState(
        stale_after_s=config.stale_after_s,
        stale_http_mode=config.stale_http_mode,
        max_plausible_power_w=config.max_plausible_power_w,
    )
    stop_event = asyncio.Event()
    ws_task_holder: list[asyncio.Task[None]] = []

    def _on_ws_task_done(done_task: asyncio.Task[None]) -> None:
        if stop_event.is_set() or done_task.cancelled():
            return
        exc = done_task.exception()
        logger.critical(
            "Background task '%s' exited unexpectedly (exc=%r); sending SIGTERM for clean restart",
            done_task.get_name(),
            exc,
            exc_info=exc,
        )
        os.kill(os.getpid(), signal.SIGTERM)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task: asyncio.Task[None] | None = None
        if start_ws_task:
            source = create_p1_source(config.source_type, config)
            task = asyncio.create_task(
                source.run(state, stop_event),
                name=f"p1-source-{config.source_type}",
            )
            task.add_done_callback(_on_ws_task_done)
            ws_task_holder.append(task)
        try:
            yield
        finally:
            stop_event.set()
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(
        title="VenusPilot P1-Bridge",
        version=__version__,
        description=(
            "Standalone DSMR P1-to-HTTP bridge for virtual meters (AstraMeter / uni-meter) "
            "and VenusPilot. Computes net grid power from total OBIS registers (`1-0:1.7.0 - 1-0:2.7.0`) "
            "and fails closed with HTTP `503` when telemetry goes stale."
        ),
        docs_url="/docs",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    @app.get(
        "/api/p1",
        summary="Latest net P1 grid power and meter totals",
        description="Returns the newest CRC16-verified DSMR P1 reading, or HTTP `503` if stale (unless `allow_stale=true`).",
    )
    async def get_p1(allow_stale: bool = Query(default=False)) -> JSONResponse:
        snap = state.snapshot()
        if snap["stale"] and not allow_stale:
            if config.stale_http_mode == "zero":
                return JSONResponse(
                    status_code=200,
                    content={**snap, "power_w": 0.0, "import_w": 0.0, "export_w": 0.0, "stale": True},
                )
            return JSONResponse(status_code=503, content=snap)
        return JSONResponse(status_code=200, content=snap)

    @app.get(
        "/health",
        summary="P1-Bridge reader health check",
        description="Returns HTTP `200` while the P1 input source task is alive and `503` if it exited.",
    )
    async def get_health() -> JSONResponse:
        snap = state.snapshot()
        task_alive = not ws_task_holder or not ws_task_holder[0].done()
        payload = {
            "status": "ok" if (task_alive and state.connected and not snap["stale"]) else (
                "unhealthy" if not task_alive else "degraded"
            ),
            "task_alive": task_alive,
            "connected": state.connected,
            "stale": snap["stale"],
            "age_s": snap["age_s"],
            "power_w": snap["power_w"],
            "telegrams_received": state.telegrams_received,
            "crc_errors": state.crc_errors,
            "non_ascii_errors": state.non_ascii_errors,
            "implausible_power_errors": state.implausible_power_errors,
            "reconnects": state.reconnects,
            "last_error": state.last_error,
        }
        return JSONResponse(status_code=200 if task_alive else 503, content=payload)

    return app, state


def run() -> None:
    settings = load_settings()
    configure_logging(settings.log_level, attach_ring_buffer=False)
    try:
        app, _ = create_p1_bridge_app(settings.p1_bridge, start_ws_task=True)
        logger.info(
            "Starting P1-Bridge on %s:%d (source=%s)",
            settings.p1_bridge.listen_host,
            settings.p1_bridge.listen_port,
            settings.p1_bridge.source_type,
        )
        uvicorn.run(
            app,
            host=settings.p1_bridge.listen_host,
            port=settings.p1_bridge.listen_port,
            log_level=settings.log_level.lower(),
            access_log=False,
        )
    except Exception:
        logger.exception("Fatal unhandled error in P1-Bridge service")
        raise
