"""Base Protocols for electricity price providers and tariff models."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

import httpx

from venuspilot.core.models import PriceSlot


@runtime_checkable
class TariffModel(Protocol):
    """Translates wholesale spot prices (EUR/kWh) into retail import and export prices."""

    def buy_price(self, spot_eur_kwh: float) -> float: ...

    def sell_price(
        self,
        spot_eur_kwh: float,
        *,
        slot_start_utc: datetime | None = None,
        latitude: float = 52.10,
        longitude: float = 5.10,
    ) -> float: ...


@runtime_checkable
class PriceProvider(Protocol):
    """Fetches 15-minute electricity prices in UTC."""

    async def fetch_prices(
        self,
        *,
        now_utc: datetime | None = None,
        include_past_today: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[PriceSlot], bool]:
        """Return `(slots, tomorrow_available)`.

        - All timestamps must be timezone-aware UTC aligned to 15-minute boundaries.
        - All prices must be finite floats (`math.isfinite`).
        - Export prices must NOT be clamped to 0 (negative export prices must remain negative).
        """
        ...
