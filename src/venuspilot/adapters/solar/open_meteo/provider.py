"""Open-Meteo 15-minute tilted solar irradiance (`global_tilted_irradiance`) forecast provider."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
import math

import httpx

from venuspilot.adapters.registry import register_solar
from venuspilot.core.config import LocationConfig, PvPlaneConfig, Settings
from venuspilot.core.models import PvForecastSlot

logger = logging.getLogger("venuspilot.adapters.solar.open_meteo")

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


def _parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _align_open_meteo_quarter_start(ts_utc: datetime) -> datetime:
    """Shift Open-Meteo interval-end timestamp by -15 min to match EPEX quarter-start keys."""
    return ts_utc - timedelta(minutes=15)


async def fetch_pv_forecast(
    location: LocationConfig,
    pv_planes: list[PvPlaneConfig],
    *,
    forecast_days: int = 3,
    client: httpx.AsyncClient | None = None,
) -> dict[datetime, PvForecastSlot]:
    """Fetch 15-minute raw PV power forecast from Open-Meteo `global_tilted_irradiance`."""
    active_planes = [p for p in pv_planes if p.kwp > 0.0]
    if not active_planes:
        return {}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=15.0)
    totals: dict[datetime, float] = defaultdict(float)

    try:
        for plane in active_planes:
            params = {
                "latitude": location.latitude,
                "longitude": location.longitude,
                "minutely_15": "global_tilted_irradiance",
                "tilt": plane.tilt,
                "azimuth": plane.azimuth,
                "timezone": "UTC",
                "forecast_days": forecast_days,
            }
            resp = await http.get(OPEN_METEO_URL, params=params)
            resp.raise_for_status()
            data = resp.json().get("minutely_15") or {}
            times = data.get("time") or []
            gti_vals = data.get("global_tilted_irradiance") or []
            for raw_t, raw_gti in zip(times, gti_vals, strict=False):
                try:
                    dt = _align_open_meteo_quarter_start(_parse_iso_utc(raw_t))
                except (TypeError, ValueError, AttributeError):
                    continue
                if raw_gti is None:
                    gti = 0.0
                else:
                    try:
                        parsed_gti = float(raw_gti)
                    except (TypeError, ValueError):
                        parsed_gti = 0.0
                    if not math.isfinite(parsed_gti):
                        logger.warning("Ignoring non-finite Open-Meteo GTI=%r at %s", raw_gti, raw_t)
                        gti = 0.0
                    else:
                        gti = max(0.0, parsed_gti)
                totals[dt] += gti * plane.kwp

        return {
            ts: PvForecastSlot(start_utc=ts, raw_w=round(val, 1))
            for ts, val in sorted(totals.items())
        }
    finally:
        if owns_client:
            await http.aclose()


class OpenMeteoSolarProvider:
    """`SolarProvider` adapter backed by Open-Meteo `minutely_15` tilted irradiance."""

    def __init__(self, location: LocationConfig, pv_planes: list[PvPlaneConfig]) -> None:
        self.location = location
        self.pv_planes = pv_planes

    async def fetch_forecast(
        self,
        *,
        forecast_days: int = 3,
        client: httpx.AsyncClient | None = None,
    ) -> dict[datetime, PvForecastSlot]:
        return await fetch_pv_forecast(
            self.location,
            self.pv_planes,
            forecast_days=forecast_days,
            client=client,
        )


@register_solar(
    "open_meteo",
    description="Open-Meteo 15-minute Global Tilted Irradiance (free, no API key)",
    tier="core",
)
def _build_open_meteo(settings: Settings) -> OpenMeteoSolarProvider:
    return OpenMeteoSolarProvider(settings.location, settings.pv_planes)
