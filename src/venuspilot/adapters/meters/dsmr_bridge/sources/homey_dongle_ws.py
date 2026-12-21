"""Homey Energy Dongle WebSocket P1 input source for the standalone DSMR P1-Bridge."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import websockets

from venuspilot.adapters.meters.dsmr_bridge.dsmr_parser import (
    _RE_EXPORT_KW,
    _RE_IMPORT_KW,
    DsmrStreamBuffer,
    has_non_ascii_bytes,
    parse_dsmr_telegram,
    verify_dsmr_crc,
)
from venuspilot.adapters.registry import register_p1_source
from venuspilot.core.config import P1BridgeConfig

logger = logging.getLogger("venuspilot.p1_bridge")

_WS_MAX_MESSAGE_BYTES = 65_536


async def consume_dongle_websocket(
    ws_url: str,
    state: Any,
    stop_event: asyncio.Event,
) -> None:
    """Continuously read DSMR telegrams from a WebSocket P1 dongle with auto-reconnect."""
    backoff_s = 1.0
    recv_timeout_s = max(30.0, state.stale_after_s * 2.0)

    while not stop_event.is_set():
        buffer = DsmrStreamBuffer()
        try:
            logger.info("Connecting to P1 Dongle WebSocket: %s", ws_url)
            async with websockets.connect(
                ws_url,
                ping_interval=20,
                ping_timeout=10,
                close_timeout=5,
                max_size=_WS_MAX_MESSAGE_BYTES,
            ) as ws:
                state.connected = True
                logger.info("Connected to P1 Dongle WebSocket")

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
                            backoff_s = 1.0
                        else:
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


class HomeyDongleWsSource:
    """`P1Source` streaming raw DSMR telegrams from a Homey Energy Dongle WebSocket."""

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url

    async def run(self, state: Any, stop_event: asyncio.Event) -> None:
        await consume_dongle_websocket(self.ws_url, state, stop_event)


@register_p1_source(
    "homey_dongle_ws",
    description="Homey Energy Dongle Local API WebSocket DSMR stream",
    tier="core",
)
def _build_homey_dongle_ws(config: P1BridgeConfig) -> HomeyDongleWsSource:
    return HomeyDongleWsSource(ws_url=config.dongle_ws_url)
