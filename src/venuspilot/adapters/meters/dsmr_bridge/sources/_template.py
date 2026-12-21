"""Starter template for adding a 1-second DSMR input source to the standalone P1-Bridge."""

from __future__ import annotations

import asyncio
from typing import Any

from venuspilot.adapters.meters.dsmr_bridge.dsmr_parser import (
    DsmrStreamBuffer,
    has_non_ascii_bytes,
    parse_dsmr_telegram,
    verify_dsmr_crc,
)
from venuspilot.core.config import P1BridgeConfig


class TemplateP1Source:
    """Minimal skeleton conforming to the `P1Source` protocol."""

    def __init__(self, config: P1BridgeConfig) -> None:
        self.config = config

    async def run(self, state: Any, stop_event: asyncio.Event) -> None:
        """Stream raw DSMR chunks, verify ASCII + CRC16, and update `state`."""
        buffer = DsmrStreamBuffer()
        while not stop_event.is_set():
            # TODO: Read raw bytes from USB serial, raw TCP socket, or custom stream
            chunk = b""
            for raw_telegram in buffer.feed(chunk):
                if has_non_ascii_bytes(raw_telegram):
                    state.non_ascii_errors += 1
                    continue
                if not verify_dsmr_crc(raw_telegram):
                    state.crc_errors += 1
                    continue
                reading = parse_dsmr_telegram(
                    raw_telegram,
                    validate_crc=False,
                    max_plausible_power_w=state.max_plausible_power_w,
                )
                if reading is not None:
                    state.update(reading)
            await asyncio.sleep(1.0)


# Uncomment when adding a real source:
# @register_p1_source("my_p1_source", description="Custom DSMR P1 input", tier="community")
# def _build_my_p1_source(config: P1BridgeConfig) -> TemplateP1Source:
#     return TemplateP1Source(config)
