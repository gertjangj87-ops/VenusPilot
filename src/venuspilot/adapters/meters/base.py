"""Base Protocols for smart-meter readers and 1-second P1 bridge input sources."""

from __future__ import annotations

import asyncio
from typing import Any, Protocol, runtime_checkable

import httpx

from venuspilot.core.models import MeterReading


@runtime_checkable
class MeterProvider(Protocol):
    """Provides net grid power and optional cumulative energy counters to VenusPilot."""

    async def read(self, *, client: httpx.AsyncClient | None = None) -> MeterReading:
        """Read latest net grid power (`+` import / `-` export) and optional kWh counters."""
        ...


@runtime_checkable
class P1Source(Protocol):
    """Streaming input source feeding raw DSMR telegrams into the standalone P1-Bridge."""

    async def run(self, state: Any, stop_event: asyncio.Event) -> None: ...
