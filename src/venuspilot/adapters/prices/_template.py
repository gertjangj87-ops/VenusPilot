"""Starter template for adding a new electricity price provider to VenusPilot."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math

import httpx

from venuspilot.core.config import TariffConfig
from venuspilot.core.models import PriceSlot


class TemplatePriceProvider:
    """Minimal skeleton conforming to the `PriceProvider` protocol."""

    def __init__(self, tariff: TariffConfig, *, tz_name: str = "Europe/Amsterdam") -> None:
        self.tariff = tariff
        self.tz_name = tz_name

    async def fetch_prices(
        self,
        *,
        now_utc: datetime | None = None,
        include_past_today: bool = False,  # noqa: ARG002
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[PriceSlot], bool]:
        """Fetch 15-minute UTC prices and return `(slots, tomorrow_available)`."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        start = ts_now.replace(minute=(ts_now.minute // 15) * 15, second=0, microsecond=0)

        owns = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            # TODO: Query your upstream API using `http.get(...)`
            # Example stub returning 96 quarter slots for today:
            slots: list[PriceSlot] = []
            for q in range(96):
                slot_start = start + timedelta(minutes=15 * q)
                spot = 0.08
                if not math.isfinite(spot):
                    continue
                slots.append(
                    PriceSlot(
                        start_utc=slot_start,
                        end_utc=slot_start + timedelta(minutes=15),
                        spot_eur_kwh=spot,
                        buy_eur_kwh=self.tariff.buy_price(spot),
                        sell_eur_kwh=self.tariff.sell_price(spot),
                    )
                )
            tomorrow_available = False
            return slots, tomorrow_available
        finally:
            if owns:
                await http.aclose()


# Uncomment when moving into your own adapter package:
# @register_price("my_provider", description="My country/utility 15m prices", tier="community")
# def _build_my_provider(settings: Settings) -> TemplatePriceProvider:
#     return TemplatePriceProvider(settings.tariff, tz_name=settings.location.timezone)
