"""Open-Meteo 15-minute tilted solar irradiance (`global_tilted_irradiance`) forecast provider."""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any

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


def compute_virtual_plane_irradiances(
    ts_utc: datetime,
    dni_w_m2: float,
    dhi_w_m2: float,
    *,
    latitude: float = 52.10,
    longitude: float = 5.10,
) -> tuple[float, float, float, float]:
    """Compute plane-of-array irradiance (W/m²) on 4 canonical virtual planes from DNI + DHI.

    Returns `(G_east_35, G_south_35, G_west_35, G_flat_0)` evaluated at the 15-minute midpoint
    using NOAA solar position + isotropic sky transposition (albedo 0.2).
    """
    dni = max(0.0, float(dni_w_m2)) if math.isfinite(dni_w_m2) else 0.0
    dhi = max(0.0, float(dhi_w_m2)) if math.isfinite(dhi_w_m2) else 0.0
    if dni == 0.0 and dhi == 0.0:
        return (0.0, 0.0, 0.0, 0.0)

    mid = ts_utc.astimezone(timezone.utc) + timedelta(minutes=7, seconds=30)
    doy = mid.timetuple().tm_yday
    days_in_year = 366 if calendar.isleap(mid.year) else 365
    hour_utc = mid.hour + mid.minute / 60.0 + mid.second / 3600.0
    gamma = (2.0 * math.pi / days_in_year) * (doy - 1.0 + (hour_utc - 12.0) / 24.0)

    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2.0 * gamma)
        - 0.040849 * math.sin(2.0 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2.0 * gamma)
        + 0.000907 * math.sin(2.0 * gamma)
        - 0.002697 * math.cos(3.0 * gamma)
        + 0.001480 * math.sin(3.0 * gamma)
    )

    utc_minutes = mid.hour * 60.0 + mid.minute + mid.second / 60.0
    tst = (utc_minutes + eqtime + 4.0 * longitude) % 1440.0
    ha = math.radians(tst / 4.0 - 180.0)
    lat = math.radians(latitude)

    cos_z = max(-1.0, min(1.0, math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(ha)))
    zenith = math.acos(cos_z)
    sin_z = math.sin(zenith)
    if cos_z <= 0.0:
        # Sun below horizon: only diffuse component if any
        return (dhi * 0.9096, dhi * 0.9096, dhi * 0.9096, dhi)

    # Solar azimuth (0 = North, 90 = East, 180 = South, 270 = West)
    if sin_z > 1e-6:
        cos_az = max(-1.0, min(1.0, (math.sin(decl) - math.sin(lat) * cos_z) / (math.cos(lat) * sin_z)))
        az_rad = math.acos(cos_az)
        solar_az = az_rad if ha < 0.0 else (2.0 * math.pi - az_rad)
    else:
        solar_az = math.pi

    ghi = dni * cos_z + dhi

    def _poa(tilt_deg: float, az_deg: float) -> float:
        tilt = math.radians(tilt_deg)
        surf_az = math.radians(az_deg)
        cos_aoi = cos_z * math.cos(tilt) + sin_z * math.sin(tilt) * math.cos(solar_az - surf_az)
        beam = dni * max(0.0, cos_aoi)
        diffuse = dhi * 0.5 * (1.0 + math.cos(tilt))
        ground = ghi * 0.2 * 0.5 * (1.0 - math.cos(tilt))
        return round(max(0.0, beam + diffuse + ground), 2)

    return (
        _poa(35.0, 90.0),   # East 35°
        _poa(35.0, 180.0),  # South 35°
        _poa(35.0, 270.0),  # West 35°
        round(max(0.0, ghi), 2),  # Flat 0° (= GHI)
    )


async def fetch_pv_forecast(
    location: LocationConfig,
    pv_planes: list[PvPlaneConfig],
    *,
    forecast_days: int = 3,
    api_url: str = OPEN_METEO_URL,
    api_key: str | None = None,
    timeout_s: float = 15.0,
    client: httpx.AsyncClient | None = None,
) -> dict[datetime, PvForecastSlot]:
    """Fetch 15-minute raw PV power forecast from Open-Meteo `global_tilted_irradiance`."""
    active_planes = [p for p in pv_planes if p.kwp > 0.0]
    if not active_planes:
        return {}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_s)
    totals: dict[datetime, float] = defaultdict(float)
    dni_map: dict[datetime, float] = {}
    dhi_map: dict[datetime, float] = {}

    try:
        for idx_plane, plane in enumerate(active_planes):
            minutely_fields = (
                "global_tilted_irradiance,direct_normal_irradiance,diffuse_radiation"
                if idx_plane == 0
                else "global_tilted_irradiance"
            )
            params: dict[str, Any] = {
                "latitude": location.latitude,
                "longitude": location.longitude,
                "minutely_15": minutely_fields,
                "tilt": plane.tilt,
                "azimuth": plane.azimuth,
                "timezone": "UTC",
                "forecast_days": forecast_days,
            }
            if api_key:
                params["apikey"] = api_key
            resp = await http.get(api_url, params=params, timeout=timeout_s)
            resp.raise_for_status()
            data = resp.json().get("minutely_15") or {}
            times = data.get("time") or []
            gti_vals = data.get("global_tilted_irradiance") or []
            dni_vals = data.get("direct_normal_irradiance") or []
            dhi_vals = data.get("diffuse_radiation") or []
            for i, (raw_t, raw_gti) in enumerate(zip(times, gti_vals, strict=False)):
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
                if idx_plane == 0:
                    if i < len(dni_vals) and dni_vals[i] is not None:
                        try:
                            v_dni = float(dni_vals[i])
                            if math.isfinite(v_dni):
                                dni_map[dt] = round(max(0.0, v_dni), 1)
                        except (TypeError, ValueError):
                            pass
                    if i < len(dhi_vals) and dhi_vals[i] is not None:
                        try:
                            v_dhi = float(dhi_vals[i])
                            if math.isfinite(v_dhi):
                                dhi_map[dt] = round(max(0.0, v_dhi), 1)
                        except (TypeError, ValueError):
                            pass

        return {
            ts: PvForecastSlot(
                start_utc=ts,
                raw_w=round(val, 1),
                dni_w_m2=dni_map.get(ts),
                dhi_w_m2=dhi_map.get(ts),
            )
            for ts, val in sorted(totals.items())
        }
    finally:
        if owns_client:
            await http.aclose()


class OpenMeteoSolarProvider:
    """`SolarProvider` adapter backed by Open-Meteo `minutely_15` tilted irradiance."""

    def __init__(
        self,
        location: LocationConfig,
        pv_planes: list[PvPlaneConfig],
        *,
        api_url: str = OPEN_METEO_URL,
        api_key: str | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self.location = location
        self.pv_planes = pv_planes
        self.api_url = api_url
        self.api_key = api_key
        self.timeout_s = timeout_s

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
            api_url=self.api_url,
            api_key=self.api_key,
            timeout_s=self.timeout_s,
            client=client,
        )


@register_solar(
    "open_meteo",
    description="Open-Meteo 15-minute Global Tilted Irradiance (free, no API key)",
    tier="core",
)
def _build_open_meteo(settings: Settings) -> OpenMeteoSolarProvider:
    opts = settings.solar.options or {}
    raw_key = opts.get("api_key")
    api_key = str(raw_key).strip() if raw_key else None
    return OpenMeteoSolarProvider(
        settings.location,
        settings.pv_planes,
        api_url=str(opts.get("url", OPEN_METEO_URL)),
        api_key=api_key,
        timeout_s=float(opts.get("timeout_s", settings.http_timeout_s)),
    )
