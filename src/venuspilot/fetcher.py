"""Backwards-compatible facade re-exporting price and solar fetch helpers."""

from __future__ import annotations

from venuspilot.adapters.prices.energyzero_nl.provider import (
    ENERGYZERO_LEGACY_URL,
    ENERGYZERO_PUBLIC_URL,
    fetch_epex_prices,
    parse_energyzero_legacy_response,
    parse_energyzero_public_response,
    validate_daily_quarter_counts,
)
from venuspilot.adapters.solar.open_meteo.provider import (
    OPEN_METEO_URL,
    _align_open_meteo_quarter_start,
    fetch_pv_forecast,
)

__all__ = [
    "ENERGYZERO_LEGACY_URL",
    "ENERGYZERO_PUBLIC_URL",
    "OPEN_METEO_URL",
    "_align_open_meteo_quarter_start",
    "fetch_epex_prices",
    "fetch_pv_forecast",
    "parse_energyzero_legacy_response",
    "parse_energyzero_public_response",
    "validate_daily_quarter_counts",
]
