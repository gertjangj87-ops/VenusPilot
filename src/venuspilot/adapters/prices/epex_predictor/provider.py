"""Optional EpexPredictor (`b3nn0/EpexPredictor`) forecast-tail price adapter.

Fetches multi-day 15-minute wholesale EPEX spot price predictions from a local
`b3nn0/EpexPredictor` FastAPI container (`GET /prices?region=NL&unit=EUR_PER_KWH`)
and appends them strictly *after* the last official Day-Ahead slot from the primary
`PriceProvider`. Official EPEX prices always win; if EpexPredictor is unreachable,
training, or returns invalid data, VenusPilot silently falls back to official slots only.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any

import httpx

from venuspilot.adapters.prices.base import PriceProvider
from venuspilot.adapters.registry import register_price
from venuspilot.core.config import PriceForecastConfig, Settings, TariffConfig
from venuspilot.core.models import PriceSlot

logger = logging.getLogger("venuspilot.adapters.prices.epex_predictor")


def _parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _snap_quarter_utc(dt_utc: datetime) -> datetime | None:
    """Snap timestamps within ±5 seconds of a 15-minute boundary; drop skewed entries."""
    epoch_s = dt_utc.timestamp()
    nearest_q = round(epoch_s / 900.0) * 900.0
    if abs(epoch_s - nearest_q) > 5.0:
        return None
    return datetime.fromtimestamp(nearest_q, tz=timezone.utc)


def parse_epex_predictor_response(
    payload: dict[str, Any],
    tariff: TariffConfig,
    *,
    latitude: float = 52.10,
    longitude: float = 5.10,
    unit: str = "EUR_PER_KWH",
) -> tuple[list[PriceSlot], datetime | None]:
    """Parse `b3nn0/EpexPredictor` `/prices` JSON payload into 15-minute `PriceSlot`s.

    Returns `(slots, known_until_utc)`. All parsed slots carry `is_predicted=True`
    for timestamps strictly after `known_until_utc` (or all slots if `knownUntil` is absent).
    """
    raw_prices = payload.get("prices")
    if not isinstance(raw_prices, list) or not raw_prices:
        raise ValueError("EpexPredictor payload contained no 'prices' entries")

    known_until_utc: datetime | None = None
    raw_known = payload.get("knownUntil")
    if isinstance(raw_known, str) and raw_known.strip():
        try:
            known_until_utc = _parse_iso_utc(raw_known)
        except ValueError:
            known_until_utc = None

    divisor = 100.0 if unit.upper() == "CT_PER_KWH" else 1.0
    dedup: dict[datetime, PriceSlot] = {}
    skipped = 0

    for entry in raw_prices:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        raw_start = entry.get("startsAt")
        raw_total = entry.get("total")
        if raw_start is None or raw_total is None:
            skipped += 1
            continue
        try:
            parsed_start = _parse_iso_utc(str(raw_start))
            spot = float(raw_total) / divisor
        except (TypeError, ValueError):
            skipped += 1
            continue
        if not math.isfinite(spot):
            skipped += 1
            continue
        snapped = _snap_quarter_utc(parsed_start)
        if snapped is None:
            skipped += 1
            continue
        buy = tariff.buy_price(spot)
        sell = tariff.sell_price(
            spot,
            slot_start_utc=snapped,
            latitude=latitude,
            longitude=longitude,
        )
        if not (math.isfinite(buy) and math.isfinite(sell)):
            skipped += 1
            continue
        is_pred = True if known_until_utc is None else (snapped > known_until_utc)
        dedup[snapped] = PriceSlot(
            start_utc=snapped,
            end_utc=snapped + timedelta(minutes=15),
            spot_eur_kwh=round(spot, 6),
            buy_eur_kwh=round(buy, 6),
            sell_eur_kwh=round(sell, 6),
            is_predicted=is_pred,
        )

    if skipped > 0:
        logger.warning("Skipped %d corrupt/skewed EpexPredictor entries", skipped)
    if not dedup:
        raise ValueError("EpexPredictor payload contained zero valid finite price entries")

    return [dedup[k] for k in sorted(dedup.keys())], known_until_utc


async def fetch_epex_predictor_prices(
    base_url: str,
    tariff: TariffConfig,
    *,
    region: str = "NL",
    hours: int = 168,
    latitude: float = 52.10,
    longitude: float = 5.10,
    timeout_s: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[PriceSlot], datetime | None]:
    """Fetch 15-minute spot price predictions from a local `b3nn0/EpexPredictor` instance."""
    url = base_url.rstrip("/") + "/prices"
    params = {
        "region": region.strip().upper(),
        "unit": "EUR_PER_KWH",
        "hours": int(hours),
    }
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_s)
    try:
        resp = await http.get(url, params=params, timeout=timeout_s)
        resp.raise_for_status()
        return parse_epex_predictor_response(
            resp.json(),
            tariff,
            latitude=latitude,
            longitude=longitude,
            unit="EUR_PER_KWH",
        )
    finally:
        if owns_client:
            await http.aclose()


class EpexPredictorPriceProvider:
    """Standalone `PriceProvider` backed directly by `b3nn0/EpexPredictor`."""

    def __init__(
        self,
        *,
        base_url: str,
        tariff: TariffConfig,
        region: str = "NL",
        hours: int = 168,
        latitude: float = 52.10,
        longitude: float = 5.10,
        timeout_s: float = 10.0,
    ) -> None:
        self.base_url = base_url
        self.tariff = tariff
        self.region = region
        self.hours = hours
        self.latitude = latitude
        self.longitude = longitude
        self.timeout_s = timeout_s

    async def fetch_prices(
        self,
        *,
        now_utc: datetime | None = None,
        include_past_today: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[PriceSlot], bool]:
        slots, known_until = await fetch_epex_predictor_prices(
            self.base_url,
            self.tariff,
            region=self.region,
            hours=self.hours,
            latitude=self.latitude,
            longitude=self.longitude,
            timeout_s=self.timeout_s,
            client=client,
        )
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if not include_past_today:
            slots = [s for s in slots if s.end_utc > ts_now]
        tomorrow_ok = known_until is not None and known_until > (ts_now + timedelta(hours=12))
        return slots, tomorrow_ok


class ForecastTailPriceProvider:
    """Composite `PriceProvider`: official primary prices first, ML forecast tail appended after.

    - Official slots from `primary` ALWAYS win (never overwritten by predictions).
    - `tomorrow_available` strictly reflects the primary provider's official Day-Ahead status
      so the scheduler keeps polling EnergyZero after 13:05 CET to replace predicted slots.
    - Any error/timeout from EpexPredictor is caught and logged; official slots are returned intact.
    """

    def __init__(
        self,
        primary: PriceProvider,
        forecast_cfg: PriceForecastConfig,
        tariff: TariffConfig,
        *,
        latitude: float = 52.10,
        longitude: float = 5.10,
    ) -> None:
        self.primary = primary
        self.forecast_cfg = forecast_cfg
        self.tariff = tariff
        self.latitude = latitude
        self.longitude = longitude

    async def fetch_prices(
        self,
        *,
        now_utc: datetime | None = None,
        include_past_today: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[PriceSlot], bool]:
        official_slots, tomorrow_ok = await self.primary.fetch_prices(
            now_utc=now_utc,
            include_past_today=include_past_today,
            client=client,
        )
        if not official_slots or not self.forecast_cfg.enabled:
            return official_slots, tomorrow_ok

        last_official_start = max(s.start_utc.astimezone(timezone.utc) for s in official_slots)
        try:
            pred_slots, _ = await fetch_epex_predictor_prices(
                self.forecast_cfg.url,
                self.tariff,
                region=self.forecast_cfg.region,
                hours=self.forecast_cfg.hours,
                latitude=self.latitude,
                longitude=self.longitude,
                timeout_s=self.forecast_cfg.timeout_s,
                client=client,
            )
        except Exception as exc:
            logger.warning(
                "EpexPredictor forecast tail unavailable (%s); continuing with %d official EPEX slots",
                exc,
                len(official_slots),
            )
            return official_slots, tomorrow_ok

        merged: dict[datetime, PriceSlot] = {
            s.start_utc.astimezone(timezone.utc): s for s in official_slots
        }
        added = 0
        for p in pred_slots:
            ts_utc = p.start_utc.astimezone(timezone.utc)
            if ts_utc <= last_official_start or ts_utc in merged:
                continue
            merged[ts_utc] = PriceSlot(
                start_utc=ts_utc,
                end_utc=ts_utc + timedelta(minutes=15),
                spot_eur_kwh=p.spot_eur_kwh,
                buy_eur_kwh=p.buy_eur_kwh,
                sell_eur_kwh=p.sell_eur_kwh,
                is_predicted=True,
            )
            added += 1

        if added > 0:
            logger.info(
                "Appended %d EpexPredictor (%s) forecast-tail slots after %s (total=%d)",
                added,
                self.forecast_cfg.region,
                last_official_start.isoformat(),
                len(merged),
            )
        return [merged[k] for k in sorted(merged.keys())], tomorrow_ok


@register_price(
    "epex_predictor",
    description="b3nn0/EpexPredictor multi-day ML EPEX spot forecast (EUR/kWh via local FastAPI sidecar)",
    tier="community",
)
def _build_epex_predictor_provider(settings: Settings) -> EpexPredictorPriceProvider:
    fc = settings.prices.forecast
    return EpexPredictorPriceProvider(
        base_url=fc.url,
        tariff=settings.tariff,
        region=fc.region,
        hours=fc.hours,
        latitude=settings.location.latitude,
        longitude=settings.location.longitude,
        timeout_s=fc.timeout_s,
    )
