"""Composite `FallbackPriceProvider` for resilient primary + backup official price feeds."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from zoneinfo import ZoneInfo

import httpx

from venuspilot.adapters.prices.base import PriceProvider
from venuspilot.core.models import PriceSlot

logger = logging.getLogger("venuspilot.adapters.prices.fallback")


class FallbackPriceProvider:
    """Try `primary` official price provider first; fall back to `fallback` on failure or missing tomorrow.

    - If `primary` raises or returns empty slots, calls `fallback`.
    - If `primary` succeeds for today but does not yet have tomorrow after `13:05` local time,
      queries `fallback` and uses it if `fallback` already has tomorrow's official slots.
    """

    def __init__(
        self,
        primary: PriceProvider,
        fallback: PriceProvider,
        *,
        primary_name: str = "primary",
        fallback_name: str = "fallback",
        tz_name: str = "Europe/Amsterdam",
        publish_hour: int = 13,
        publish_minute: int = 5,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.primary_name = primary_name
        self.fallback_name = fallback_name
        self.tz = ZoneInfo(tz_name)
        self.publish_hour = int(publish_hour)
        self.publish_minute = int(publish_minute)

    async def fetch_prices(
        self,
        *,
        now_utc: datetime | None = None,
        include_past_today: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[PriceSlot], bool]:
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        local_now = ts_now.astimezone(self.tz)
        after_pub = local_now.hour > self.publish_hour or (
            local_now.hour == self.publish_hour and local_now.minute >= self.publish_minute
        )

        primary_slots: list[PriceSlot] = []
        primary_tmrw = False
        primary_err: Exception | None = None

        try:
            primary_slots, primary_tmrw = await self.primary.fetch_prices(
                now_utc=ts_now,
                include_past_today=include_past_today,
                client=client,
            )
        except Exception as exc:
            primary_err = exc
            err_desc = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            logger.warning(
                "Primary price provider %r failed (%s); trying fallback %r",
                self.primary_name,
                err_desc,
                self.fallback_name,
            )

        if primary_slots and (primary_tmrw or not after_pub):
            return primary_slots, primary_tmrw

        if primary_slots and after_pub and not primary_tmrw:
            logger.info(
                "Primary price provider %r has no tomorrow slots after 13:05; checking fallback %r",
                self.primary_name,
                self.fallback_name,
            )

        try:
            fb_slots, fb_tmrw = await self.fallback.fetch_prices(
                now_utc=ts_now,
                include_past_today=include_past_today,
                client=client,
            )
            if fb_slots and (not primary_slots or (fb_tmrw and not primary_tmrw)):
                logger.info(
                    "Using fallback price provider %r (%d slots, tomorrow_available=%s)",
                    self.fallback_name,
                    len(fb_slots),
                    fb_tmrw,
                )
                return fb_slots, fb_tmrw
        except Exception as fb_exc:
            fb_desc = f"{type(fb_exc).__name__}: {fb_exc}" if str(fb_exc) else type(fb_exc).__name__
            if primary_slots:
                logger.warning(
                    "Fallback price provider %r failed (%s); keeping %d slots from %r",
                    self.fallback_name,
                    fb_desc,
                    len(primary_slots),
                    self.primary_name,
                )
                return primary_slots, primary_tmrw
            p_desc = (
                f"{type(primary_err).__name__}: {primary_err}"
                if (primary_err is not None and str(primary_err))
                else (type(primary_err).__name__ if primary_err is not None else "empty")
            )
            raise RuntimeError(
                f"Both primary ({self.primary_name}: {p_desc}) and fallback ({self.fallback_name}: {fb_desc}) price providers failed"
            ) from fb_exc

        if primary_slots:
            return primary_slots, primary_tmrw
        raise RuntimeError(f"Primary ({self.primary_name}) and fallback ({self.fallback_name}) returned zero price slots")
