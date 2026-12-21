"""Base Protocol for solar PV irradiance/power forecast providers."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

import httpx

from venuspilot.core.models import PvForecastSlot


@runtime_checkable
class SolarProvider(Protocol):
    """Fetches 15-minute raw PV generation forecasts in UTC."""

    async def fetch_forecast(
        self,
        *,
        forecast_days: int = 3,
        client: httpx.AsyncClient | None = None,
    ) -> dict[datetime, PvForecastSlot]:
        """Return `{quarter_start_utc: PvForecastSlot(start_utc, raw_w)}`.

        - Timestamps must be UTC quarter-start aligned (matching `PriceSlot.start_utc`).
        - `raw_w` must be finite and `>= 0.0` (before `pv_factor` scaling).
        """
        ...
