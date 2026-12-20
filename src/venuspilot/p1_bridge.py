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
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import uvicorn
import websockets
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from venuspilot import __version__
from venuspilot.config import P1BridgeConfig, load_settings
from venuspilot.logging_utils import configure_logging
from venuspilot.models import P1Reading

logger = logging.getLogger("venuspilot.p1_bridge")

# OBIS patterns (DSMR 4.x / 5.x)
_RE_IMPORT_KW = re.compile(r"^1-0:1\.7\.0\(([0-9]+(?:\.[0-9]+)?)\*kW\)", re.MULTILINE)
_RE_EXPORT_KW = re.compile(r"^1-0:2\.7\.0\(([0-9]+(?:\.[0-9]+)?)\*kW\)", re.MULTILINE)
_RE_IMPORT_T1 = re.compile(r"^1-0:1\.8\.1\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_IMPORT_T2 = re.compile(r"^1-0:1\.8\.2\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_EXPORT_T1 = re.compile(r"^1-0:2\.8\.1\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_EXPORT_T2 = re.compile(r"^1-0:2\.8\.2\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)

_MAX_BUFFER_BYTES = 32_768
_WS_MAX_MESSAGE_BYTES = 65_536
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")


def _to_raw_bytes(telegram: bytes | bytearray | str) -> bytes:
    if isinstance(telegram, bytes):
        return telegram
    if isinstance(telegram, bytearray):
        return bytes(telegram)
    return telegram.encode("utf-8")


def has_non_ascii_bytes(payload: bytes | bytearray) -> bool:
    """Return True if any byte >= 0x80 is present (wire corruption in ASCII DSMR frame)."""
    return any(b >= 0x80 for b in payload)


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


def verify_dsmr_crc(
    telegram: bytes | bytearray | str,
    *,
    allow_empty_crc: bool = False,
) -> bool:
    """Verify strict ASCII integrity and CRC16 suffix (`!<4 hex>`) on raw DSMR bytes.

    Rejects any frame containing non-ASCII bytes (>= 0x80) BEFORE computing CRC16.
    Empty checksums (DSMR 2.2) are rejected by default unless `allow_empty_crc=True`.
    """
    raw = _to_raw_bytes(telegram)
    if has_non_ascii_bytes(raw):
        return False

    bang_idx = raw.rfind(b"!")
    if not raw.startswith(b"/") or bang_idx == -1:
        return False

    checksum_bytes = raw[bang_idx + 1 :].strip()
    if not checksum_bytes:
        return bool(allow_empty_crc)
    if len(checksum_bytes) != 4 or not all(b in _HEX_BYTES for b in checksum_bytes):
        return False

    expected = int(checksum_bytes.decode("ascii"), 16)
    actual = compute_dsmr_crc16(raw[: bang_idx + 1])
    return actual == expected


def parse_dsmr_telegram(
    telegram: bytes | bytearray | str,
    *,
    now: datetime | None = None,
    now_mono: float | None = None,
    validate_crc: bool = True,
    allow_empty_crc: bool = False,
    max_plausible_power_w: float = 30000.0,
) -> P1Reading | None:
    """Parse a single raw DSMR telegram into a net total-power P1Reading.

    Rejects non-ASCII corruption BEFORE CRC16, computes CRC16 on raw bytes, decodes strictly
    as ASCII only after validation, enforces OBIS `1-0:1.7.0 - 1-0:2.7.0`, and drops
    physically implausible spikes (`abs(power_w) > max_plausible_power_w`).
    """
    raw = _to_raw_bytes(telegram)
    if has_non_ascii_bytes(raw):
        logger.warning("Dropping DSMR telegram containing non-ASCII bytes (>= 0x80)")
        return None

    if validate_crc and not verify_dsmr_crc(raw, allow_empty_crc=allow_empty_crc):
        logger.warning("Dropping DSMR telegram with invalid CRC16")
        return None

    text = raw.decode("ascii")
    m_imp = _RE_IMPORT_KW.search(text)
    m_exp = _RE_EXPORT_KW.search(text)
    if m_imp is None or m_exp is None:
        logger.warning(
            "Dropping DSMR telegram missing required OBIS 1-0:1.7.0 or 1-0:2.7.0"
        )
        return None

    import_w = round(float(m_imp.group(1)) * 1000.0, 1)
    export_w = round(float(m_exp.group(1)) * 1000.0, 1)
    net_power_w = round(import_w - export_w, 1)

    if (
        abs(net_power_w) > max_plausible_power_w
        or import_w > max_plausible_power_w
        or export_w > max_plausible_power_w
    ):
        logger.warning(
            "Dropping implausible DSMR power spike (net=%.1f W, imp=%.1f W, exp=%.1f W > %.0f W limit)",
            net_power_w,
            import_w,
            export_w,
            max_plausible_power_w,
        )
        return None

    def _opt_float(pattern: re.Pattern[str]) -> float | None:
        match = pattern.search(text)
        return float(match.group(1)) if match else None

    ts = now or datetime.now(timezone.utc)
    # Record monotonic receipt time in live runtime (when `now` is not explicitly injected for wall-clock tests)
    rx_mono = now_mono if now_mono is not None else (None if now is not None else time.monotonic())
    return P1Reading(
        power_w=net_power_w,
        import_w=import_w,
        export_w=export_w,
        import_t1_kwh=_opt_float(_RE_IMPORT_T1),
        import_t2_kwh=_opt_float(_RE_IMPORT_T2),
        export_t1_kwh=_opt_float(_RE_EXPORT_T1),
        export_t2_kwh=_opt_float(_RE_EXPORT_T2),
        updated_at=ts,
        received_monotonic=rx_mono,
        stale=False,
        age_s=0.0,
    )


class DsmrStreamBuffer:
    """Reassembles raw DSMR telegrams as `bytes` from potentially fragmented WebSocket chunks."""

    def __init__(self) -> None:
        self._buf: bytearray = bytearray()

    def feed(self, chunk: bytes | bytearray | str) -> list[bytes]:
        if isinstance(chunk, (bytes, bytearray)):
            self._buf.extend(chunk)
        else:
            self._buf.extend(chunk.encode("utf-8"))

        telegrams: list[bytes] = []
        while True:
            start = self._buf.find(b"/")
            if start == -1:
                self._buf.clear()
                break
            if start > 0:
                del self._buf[:start]

            bang = self._buf.find(b"!", 1)
            if bang == -1:
                break

            # Wait until 4 hex checksum bytes (or newline for DSMR 2.2) arrive after `!`
            after_bang = self._buf[bang + 1 :]
            if len(after_bang) < 4 and b"\n" not in after_bang:
                break

            if len(after_bang) >= 4 and all(b in _HEX_BYTES for b in after_bang[:4]):
                end = bang + 5
            else:
                nl = after_bang.find(b"\n")
                # Never truncate corrupt non-hex checksum bytes off at `bang + 1`: pass them
                # through to `verify_dsmr_crc()` so CRC corruption is detected and counted.
                end = bang + 1 + nl if nl != -1 else bang + 5

            telegrams.append(bytes(self._buf[:end]))
            del self._buf[:end]

        # Hard memory cap AFTER extracting any complete valid telegrams:
        # keep only a bounded tail starting at a later `/` (index > 0), or drop completely
        # if `/` is at index 0 with > _MAX_BUFFER_BYTES of garbage and no `!` (prevents OOM!).
        if len(self._buf) > _MAX_BUFFER_BYTES:
            last_slash = self._buf.rfind(b"/")
            if last_slash > 0 and (len(self._buf) - last_slash) <= _MAX_BUFFER_BYTES:
                del self._buf[:last_slash]
            else:
                self._buf.clear()

        return telegrams


@dataclass
class BridgeState:
    """In-memory live telemetry and health counters for the P1 bridge."""

    stale_after_s: float = 15.0
    stale_http_mode: str = "503"
    max_plausible_power_w: float = 30000.0
    latest: P1Reading | None = None
    connected: bool = False
    telegrams_received: int = 0
    crc_errors: int = 0
    non_ascii_errors: int = 0
    implausible_power_errors: int = 0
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
                max_size=_WS_MAX_MESSAGE_BYTES,
            ) as ws:
                state.connected = True
                logger.info("Connected to Homey Energy Dongle WebSocket")

                while not stop_event.is_set():
                    try:
                        chunk = await asyncio.wait_for(ws.recv(), timeout=recv_timeout_s)
                    except asyncio.TimeoutError as exc:
                        raise ConnectionError(
                            f"No DSMR data received for {recv_timeout_s:.0f}s; reconnecting"
                        ) from exc

                    for raw_telegram in buffer.feed(chunk):
                        if has_non_ascii_bytes(raw_telegram):
                            state.non_ascii_errors += 1
                            logger.warning(
                                "Dropped DSMR frame with non-ASCII corruption (#%d)",
                                state.non_ascii_errors,
                            )
                            continue
                        if not verify_dsmr_crc(raw_telegram):
                            state.crc_errors += 1
                            logger.warning("CRC16 mismatch on DSMR telegram (#%d)", state.crc_errors)
                            continue
                        reading = parse_dsmr_telegram(
                            raw_telegram,
                            validate_crc=False,
                            max_plausible_power_w=state.max_plausible_power_w,
                        )
                        if reading is not None:
                            state.update(reading)
                            backoff_s = 1.0  # Healthy stream; reset backoff
                        else:
                            # Valid CRC + ASCII, so drop was either missing totals or implausible spike
                            text_chk = raw_telegram.decode("ascii")
                            if _RE_IMPORT_KW.search(text_chk) and _RE_EXPORT_KW.search(text_chk):
                                state.implausible_power_errors += 1
        except asyncio.CancelledError:
            state.connected = False
            raise
        except (ConnectionError, OSError, websockets.exceptions.WebSocketException) as exc:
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
        except Exception as exc:
            state.connected = False
            state.reconnects += 1
            state.last_error = str(exc)
            logger.exception(
                "Unexpected error in Dongle WebSocket loop (%s); retrying in %.1fs (attempt #%d)",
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

    app = FastAPI(
        title="VenusPilot P1-Bridge",
        version=__version__,
        description=(
            "Standalone DSMR WebSocket-to-HTTP bridge for AstraMeter and VenusPilot. "
            "Computes net grid power from total OBIS registers (`1-0:1.7.0 - 1-0:2.7.0`) "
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
            # Default fail-safe: return 503 when stale so AstraMeter stops using frozen data
            return JSONResponse(status_code=503, content=snap)
        return JSONResponse(status_code=200, content=snap)

    @app.get(
        "/health",
        summary="P1-Bridge WebSocket reader health check",
        description="Returns HTTP `200` while the WebSocket consumer task is alive and `503` if it exited.",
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
    except Exception:
        logger.exception("Fatal unhandled error in P1-Bridge service")
        raise


if __name__ == "__main__":
    run()
