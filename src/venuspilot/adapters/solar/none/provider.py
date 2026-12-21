"""Null solar provider for households without PV panels (zero external API calls)."""

from __future__ import annotations

from datetime import datetime

import httpx

from venuspilot.adapters.registry import register_solar
from venuspilot.core.config import Settings
from venuspilot.core.models import PvForecastSlot


class NullSolarProvider:
    """Returns an empty solar forecast without making any network requests."""

    async def fetch_forecast(
        self,
        *,
        forecast_days: int = 3,  # noqa: ARG002
        client: httpx.AsyncClient | None = None,  # noqa: ARG002
    ) -> dict[datetime, PvForecastSlot]:
        return {}


@register_solar(
    "none",
    description="No solar PV panels — skips weather API requests completely",
    tier="core",
)
def _build_null_solar(settings: Settings) -> NullSolarProvider:  # noqa: ARG001
    return NullSolarProvider()
