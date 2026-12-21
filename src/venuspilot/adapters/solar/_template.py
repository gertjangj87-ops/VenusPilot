"""Starter template for adding a new solar forecast provider to VenusPilot."""

from __future__ import annotations

from datetime import datetime

import httpx

from venuspilot.core.config import LocationConfig, PvPlaneConfig
from venuspilot.core.models import PvForecastSlot


class TemplateSolarProvider:
    """Minimal skeleton conforming to the `SolarProvider` protocol."""

    def __init__(self, location: LocationConfig, planes: list[PvPlaneConfig]) -> None:
        self.location = location
        self.planes = planes

    async def fetch_forecast(
        self,
        *,
        forecast_days: int = 3,  # noqa: ARG002
        client: httpx.AsyncClient | None = None,
    ) -> dict[datetime, PvForecastSlot]:
        """Return `{utc_quarter_start: PvForecastSlot(start_utc, raw_w)}`."""
        if not any(p.kwp > 0.0 for p in self.planes):
            return {}

        owns = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            # TODO: Query your weather/solar API using `http.get(...)`,
            # align timestamps to UTC quarter-start, coerce non-finite values to 0.0,
            # and return raw Watts (before `pv_factor`).
            return {}
        finally:
            if owns:
                await http.aclose()


# Uncomment when moving into your own adapter package:
# @register_solar("my_solar", description="Custom solar forecast provider", tier="community")
# def _build_my_solar(settings: Settings) -> TemplateSolarProvider:
#     return TemplateSolarProvider(settings.location, settings.pv_planes)
