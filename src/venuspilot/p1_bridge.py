"""Standalone P1-Bridge service: Homey Energy Dongle (DSMR WebSocket) -> HTTP JSON.

Runs as its own lightweight container (`0.0.0.0:8081`) so restarts of VenusPilot
never interrupt AstraMeter's 1-second zero-on-the-meter loop.

Net grid power is strictly calculated from total OBIS registers:
    power_w = (1-0:1.7.0 - 1-0:2.7.0) * 1000
Individual phase registers are intentionally NOT summed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import uvicorn
import websockets
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from venuspilot.config import P1BridgeConfig, load_settings
from venuspilot.models import P1Reading

logger = logging.getLogger("venuspilot.p1_bridge")

# OBIS patterns (DSMR 4.x / 5.x)
_RE_IMPORT_KW = re.compile(r"^1-0:1\.7\.0\(([0-9]+(?:\.[0-9]+)?)\*kW\)", re.MULTILINE)
_RE_EXPORT_KW = re.compile(r"^1-0:2\.7\.0\(([0-9]+(?:\.[0-9]+)?)\*kW\)", re.MULTILINE)
_RE_IMPORT_T1 = re.compile(r"^1-0:1\.8\.1\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_IMPORT_T2 = re.compile(r"^1-0:1\.8\.2\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_EXPORT_T1 = re.compile(r"^1-0:2\.8\.1\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_EXPORT_T2 = re.compile(r"^1-0:2\.8\.2\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_FRAME = re.compile(r"(/[\s\S]*?!([0-9A-Fa-f]{4})?)")

_MAX_BUFFER_CHARS = 32_768


def compute_dsmr_crc16(payload: bytes) -> int:
    """Compute standard DSMR CRC16-IBM (poly 0xA001, init 0x0000)."""
    crc = 0x0000
    for byte in payload:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def verify_dsmr_crc(telegram: str) -> bool:
    """Verify CRC16 suffix (`!<4 hex>`) on a DSMR telegram.

    If a 4-hex-digit checksum is present after `!`, it MUST match the CRC16
    computed from `/` through `!` (inclusive). Telegrams without a checksum
    (legacy DSMR 2.2) are accepted only if they start with `/` and end with `!`.
    """
    bang_idx = telegram.rfind("!")
    if not telegram.startswith("/") or bang_idx == -1:
        return False

    checksum_str = telegram[bang_idx + 1 :].strip()
    if not checksum_str:
        return True
    if len(checksum_str) != 4:
        return False

    try:
        expected = int(checksum_str, 16)
    except ValueError:
        return False

    actual = compute_dsmr_crc16(telegram[: bang_idx + 1].encode("ascii", errors="ignore"))
    return actual == expected


def parse_dsmr_telegram(
    telegram: str,
    *,
    now: datetime | None = None,
    validate_crc: bool = True,
) -> P1Reading | None:
    """Parse a single DSMR telegram into a net total-power P1Reading.

    Strictly uses OBIS `1-0:1.7.0` minus `1-0:2.7.0`. Returns `None` if CRC
    validation fails or either total power register is missing.
    """
    if validate_crc and not verify_dsmr_crc(telegram):
        logger.warning("Dropping DSMR telegram with invalid CRC16")
        return None

    m_imp = _RE_IMPORT_KW.search(telegram)
    m_exp = _RE_EXPORT_KW.search(telegram)
    if m_imp is None or m_exp is None:
        logger.warning(
            "Dropping DSMR telegram missing required OBIS 1-0:1.7.0 or 1-0:2.7.0"
        )
        return None

    import_w = round(float(m_imp.group(1)) * 1000.0, 1)
    export_w = round(float(m_exp.group(1)) * 1000.0, 1)
    net_power_w = round(import_w - export_w, 1)

    def _opt_float(pattern: re.Pattern[str]) -> float | None:
        match = pattern.search(telegram)
        return float(match.group(1)) if match else None

    ts = now or datetime.now(timezone.utc)
    return P1Reading(
        power_w=net_power_w,
        import_w=import_w,
        export_w=export_w,
        import_t1_kwh=_opt_float(_RE_IMPORT_T1),
        import_t2_kwh=_opt_float(_RE_IMPORT_T2),
        export_t1_kwh=_opt_float(_RE_EXPORT_T1),
        export_t2_kwh=_opt_float(_RE_EXPORT_T2),
        updated_at=ts,
        stale=False,
        age_s=0.0,
    )


class DsmrStreamBuffer:
    """Reassembles raw DSMR telegrams from potentially fragmented WebSocket chunks."""

    def __init__(self) -> None:
        self._buf: str = ""

    def feed(self, chunk: str | bytes) -> list[str]:
        if isinstance(chunk, bytes):
            text = chunk.decode("ascii", errors="ignore")
        else:
            text = chunk

        self._buf += text

        telegrams: list[str] = []
        while True:
            start = self._buf.find("/")
            if start == -1:
                self._buf = ""
                break
            if start > 0:
                self._buf = self._buf[start:]

            bang = self._buf.find("!", 1)
            if bang == -1:
                break

            # Wait until 4 hex checksum chars (or newline for DSMR 2.2) arrive after `!`
            after_bang = self._buf[bang + 1 :]
            if len(after_bang) < 4 and "\n" not in after_bang:
                break

            if len(after_bang) >= 4 and all(c in "0123456789abcdefABCDEF" for c in after_bang[:4]):
                end = bang + 5
            else:
                nl = after_bang.find("\n")
                end = bang + 1 + (nl if nl != -1 else 0)

            telegrams.append(self._buf[:end])
            self._buf = self._buf[end:]

        # Hard memory cap AFTER extracting any complete valid telegrams:
        # keep only a bounded tail starting at a later `/` (index > 0), or drop completely
        # if `/` is at index 0 with > _MAX_BUFFER_CHARS of garbage and no `!` (prevents OOM!).
        if len(self._buf) > _MAX_BUFFER_CHARS:
            last_slash = self._buf.rfind("/")
            if last_slash > 0 and (len(self._buf) - last_slash) <= _MAX_BUFFER_CHARS:
                self._buf = self._buf[last_slash:]
            else:
                self._buf = ""

        return telegrams


@dataclass
class BridgeState:
    """In-memory live telemetry and health counters for the P1 bridge."""

    stale_after_s: float = 15.0
    stale_http_mode: str = "503"
    latest: P1Reading | None = None
    connected: bool = False
    telegrams_received: int = 0
    crc_errors: int = 0
    reconnects: int = 0
    last_error: str | None = None
    _was_stale: bool = False

    def update(self, reading: P1Reading) -> None:
        if self._was_stale:
            logger.info(
                "P1 data fresh again (power=%.1f W after stale period)",
                reading.power_w,
            )
            self._was_stale = False
        self.latest = reading
        self.telegrams_received += 1
        self.last_error = None

    def snapshot(self, now: datetime | None = None) -> dict[str, Any]:
        ts_now = now or datetime.now(timezone.utc)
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


async def consume_dongle_websocket(
    ws_url: str,
    state: BridgeState,
    stop_event: asyncio.Event,
) -> None:
    """Continuously read DSMR telegrams from Homey Energy Dongle with auto-reconnect."""
    backoff_s = 1.0
    recv_timeout_s = max(30.0, state.stale_after_s * 2.0)

    while not stop_event.is_set():
        buffer = DsmrStreamBuffer()
        try:
            logger.info("Connecting to Homey Energy Dongle WebSocket: %s", ws_url)
            async with websockets.connect(
                ws_url,
                ping_interval=20,
                ping_timeout=10,
                close_timeout=5,
            ) as ws:
                state.connected = True
                logger.info("Connected to Homey Energy Dongle WebSocket")

                while not stop_event.is_set():
                    try:
                        chunk = await asyncio.wait_for(ws.recv(), timeout=recv_timeout_s)
                    except asyncio.TimeoutError:
                        raise ConnectionError(
                            f"No DSMR data received for {recv_timeout_s:.0f}s; reconnecting"
                        )

                    for raw_telegram in buffer.feed(chunk):
                        if not verify_dsmr_crc(raw_telegram):
                            state.crc_errors += 1
                            logger.warning("CRC16 mismatch on DSMR telegram (#%d)", state.crc_errors)
                            continue
                        reading = parse_dsmr_telegram(raw_telegram, validate_crc=False)
                        if reading is not None:
                            state.update(reading)
                            backoff_s = 1.0  # Healthy stream; reset backoff
        except asyncio.CancelledError:
            state.connected = False
            raise
        except Exception as exc:
            state.connected = False
            state.reconnects += 1
            state.last_error = str(exc)
            logger.warning(
                "Dongle WebSocket disconnected (%s); retrying in %.1fs (attempt #%d)",
                exc,
                backoff_s,
                state.reconnects,
            )
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff_s)
            except asyncio.TimeoutError:
                pass
            backoff_s = min(30.0, backoff_s * 2.0)


def create_p1_bridge_app(
    config: P1BridgeConfig,
    *,
    start_ws_task: bool = True,
) -> tuple[FastAPI, BridgeState]:
    """Create FastAPI application for the standalone P1-Bridge service."""
    state = BridgeState(
        stale_after_s=config.stale_after_s,
        stale_http_mode=config.stale_http_mode,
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
        )
        os.kill(os.getpid(), signal.SIGTERM)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task: asyncio.Task[None] | None = None
        if start_ws_task:
            task = asyncio.create_task(
                consume_dongle_websocket(config.dongle_ws_url, state, stop_event),
                name="homey-dongle-ws",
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

    app = FastAPI(title="VenusPilot P1-Bridge", version="0.1.0", lifespan=lifespan)

    @app.get("/api/p1")
    async def get_p1(allow_stale: bool = Query(default=False)) -> JSONResponse:
        snap = state.snapshot()
        if snap["stale"] and not allow_stale:
            if config.stale_http_mode == "zero":
                return JSONResponse(
                    status_code=200,
                    content={**snap, "power_w": 0.0, "import_w": 0.0, "export_w": 0.0, "stale": True},
                )
            # Default fail-safe: return 503 when stale so AstraMeter stops using frozen data
            return JSONResponse(status_code=503, content=snap)
        return JSONResponse(status_code=200, content=snap)

    @app.get("/health")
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
            "reconnects": state.reconnects,
            "last_error": state.last_error,
        }
        return JSONResponse(status_code=200 if task_alive else 503, content=payload)

    return app, state


def run() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    app, _ = create_p1_bridge_app(settings.p1_bridge, start_ws_task=True)
    logger.info(
        "Starting P1-Bridge on %s:%d (dongle=%s)",
        settings.p1_bridge.listen_host,
        settings.p1_bridge.listen_port,
        settings.p1_bridge.dongle_ws_url,
    )
    uvicorn.run(
        app,
        host=settings.p1_bridge.listen_host,
        port=settings.p1_bridge.listen_port,
        log_level=settings.log_level.lower(),
        access_log=False,
    )


if __name__ == "__main__":
    run()
