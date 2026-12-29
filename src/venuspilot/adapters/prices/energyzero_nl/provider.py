"""EnergyZero NL 15-minute EPEX SPOT day-ahead price provider (with legacy hourly fallback)."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from venuspilot.adapters.registry import register_price
from venuspilot.core.config import Settings, TariffConfig
from venuspilot.core.models import PriceSlot

logger = logging.getLogger("venuspilot.adapters.prices.energyzero_nl")

ENERGYZERO_PUBLIC_URL = "https://public.api.energyzero.nl/public/v1/prices"
ENERGYZERO_LEGACY_URL = "https://api.energyzero.nl/v1/energyprices"


def _parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _floor_to_quarter(dt: datetime) -> datetime:
    utc = dt.astimezone(timezone.utc)
    minute = (utc.minute // 15) * 15
    return utc.replace(minute=minute, second=0, microsecond=0)


def _expand_to_quarters(
    raw_slots: list[tuple[datetime, datetime, float]],
    tariff: TariffConfig,
    *,
    latitude: float = 52.10,
    longitude: float = 5.10,
) -> list[PriceSlot]:
    """Normalize raw (start_utc, end_utc, spot_eur) entries into 15-min PriceSlots."""
    result: dict[datetime, PriceSlot] = {}
    expanded_hourly_count = 0

    for start_utc, end_utc, spot in raw_slots:
        duration_min = int(round((end_utc - start_utc).total_seconds() / 60.0))
        buy = tariff.buy_price(spot)

        if duration_min == 15:
            sell = tariff.sell_price(spot, slot_start_utc=start_utc, latitude=latitude, longitude=longitude)
            result[start_utc] = PriceSlot(
                start_utc=start_utc,
                end_utc=end_utc,
                spot_eur_kwh=spot,
                buy_eur_kwh=buy,
                sell_eur_kwh=sell,
            )
        elif duration_min == 60:
            expanded_hourly_count += 1
            for q in range(4):
                q_start = start_utc + timedelta(minutes=15 * q)
                q_end = q_start + timedelta(minutes=15)
                q_sell = tariff.sell_price(spot, slot_start_utc=q_start, latitude=latitude, longitude=longitude)
                result[q_start] = PriceSlot(
                    start_utc=q_start,
                    end_utc=q_end,
                    spot_eur_kwh=spot,
                    buy_eur_kwh=buy,
                    sell_eur_kwh=q_sell,
                )
        else:
            logger.warning(
                "Skipping unexpected EPEX slot duration (%d min) at %s",
                duration_min,
                start_utc.isoformat(),
            )

    if expanded_hourly_count > 0:
        logger.warning(
            "EPEX feed contained %d hourly slots; expanded into %d quarter-hourly slots",
            expanded_hourly_count,
            expanded_hourly_count * 4,
        )

    return [result[k] for k in sorted(result.keys())]


def parse_energyzero_public_response(
    payload: dict[str, Any],
    tariff: TariffConfig,
    *,
    latitude: float = 52.10,
    longitude: float = 5.10,
) -> list[PriceSlot]:
    """Parse EnergyZero public v1 (`INTERVAL_QUARTER`) payload into 15-min PriceSlots."""
    interval_label = payload.get("interval", "")
    base_entries = payload.get("base")
    if not isinstance(base_entries, list) or not base_entries:
        raise ValueError(f"EnergyZero public payload missing 'base' prices (interval={interval_label})")

    if interval_label and interval_label != "RESPONSE_INTERVAL_QUARTER":
        logger.warning(
            "EnergyZero public API returned interval=%s instead of RESPONSE_INTERVAL_QUARTER",
            interval_label,
        )

    raw_slots: list[tuple[datetime, datetime, float]] = []
    skipped = 0
    for item in base_entries:
        try:
            start_utc = _parse_iso_utc(item["start"])
            end_utc = _parse_iso_utc(item["end"])
            spot = float(item["price"]["value"])
        except (KeyError, TypeError, ValueError, AttributeError):
            skipped += 1
            continue
        if not math.isfinite(spot):
            skipped += 1
            continue
        raw_slots.append((start_utc, end_utc, spot))

    if skipped > 0:
        logger.warning("Skipped %d corrupt/non-finite EnergyZero public price entries", skipped)
    if not raw_slots:
        raise ValueError("EnergyZero public payload contained zero valid finite price entries")

    return _expand_to_quarters(raw_slots, tariff, latitude=latitude, longitude=longitude)


def parse_energyzero_legacy_response(
    payload: dict[str, Any],
    tariff: TariffConfig,
    *,
    latitude: float = 52.10,
    longitude: float = 5.10,
) -> list[PriceSlot]:
    """Fallback parser for legacy `api.energyzero.nl/v1/energyprices` (hourly)."""
    entries = payload.get("Prices")
    if not isinstance(entries, list) or not entries:
        raise ValueError("EnergyZero legacy payload missing 'Prices'")

    raw_slots: list[tuple[datetime, datetime, float]] = []
    skipped = 0
    for item in entries:
        try:
            start_utc = _parse_iso_utc(item["readingDate"])
            end_utc = start_utc + timedelta(hours=1)
            spot = float(item["price"])
        except (KeyError, TypeError, ValueError, AttributeError):
            skipped += 1
            continue
        if not math.isfinite(spot):
            skipped += 1
            continue
        raw_slots.append((start_utc, end_utc, spot))

    if skipped > 0:
        logger.warning("Skipped %d corrupt/non-finite EnergyZero legacy price entries", skipped)
    if not raw_slots:
        raise ValueError("EnergyZero legacy payload contained zero valid finite price entries")

    return _expand_to_quarters(raw_slots, tariff, latitude=latitude, longitude=longitude)


def validate_daily_quarter_counts(
    slots: list[PriceSlot],
    tz_name: str = "Europe/Amsterdam",
    *,
    log: logging.Logger | None = None,
) -> dict[str, int]:
    """Log received quarter-hourly slot counts per local day and warn if != 96 (excl. DST 92/100)."""
    active_log = log or logger
    tz = ZoneInfo(tz_name)
    counts: dict[str, int] = defaultdict(int)
    for slot in slots:
        local_day = slot.start_utc.astimezone(tz).strftime("%Y-%m-%d")
        counts[local_day] += 1

    if counts:
        summary = ", ".join(f"{day}={count}" for day, count in sorted(counts.items()))
        active_log.info("EPEX quarter-hour validation: %s", summary)

    for day, count in sorted(counts.items()):
        if count not in {92, 96, 100}:
            active_log.warning("EPEX slot count for %s is %d (expected 96; DST 92/100)", day, count)

    return dict(counts)


async def fetch_epex_prices(
    tariff: TariffConfig,
    *,
    now_utc: datetime | None = None,
    tz_name: str = "Europe/Amsterdam",
    latitude: float = 52.10,
    longitude: float = 5.10,
    include_past_today: bool = False,
    timeout_s: float = 15.0,
    public_url: str = ENERGYZERO_PUBLIC_URL,
    legacy_url: str = ENERGYZERO_LEGACY_URL,
    publish_hour: int = 13,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[PriceSlot], bool]:
    """Fetch 15-minute Dutch EPEX day-ahead prices from EnergyZero."""
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tz = ZoneInfo(tz_name)
    local_today = ts_now.astimezone(tz).date()
    local_tomorrow = local_today + timedelta(days=1)

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_s)
    try:
        slots: list[PriceSlot] | None = None
        try:
            params = {
                "energyType": "ENERGY_TYPE_ELECTRICITY",
                "date": local_today.strftime("%d-%m-%Y"),
                "interval": "INTERVAL_QUARTER",
            }
            resp = await http.get(public_url, params=params, timeout=timeout_s)
            resp.raise_for_status()
            slots = parse_energyzero_public_response(
                resp.json(), tariff, latitude=latitude, longitude=longitude
            )
            tomorrow_key = local_tomorrow.strftime("%Y-%m-%d")
            has_tomorrow = (
                sum(1 for s in slots if s.start_utc.astimezone(tz).strftime("%Y-%m-%d") == tomorrow_key) >= 92
            )
            if not has_tomorrow and ts_now.astimezone(tz).hour >= publish_hour:
                try:
                    tmrw_resp = await http.get(
                        public_url,
                        params={
                            "energyType": "ENERGY_TYPE_ELECTRICITY",
                            "date": local_tomorrow.strftime("%d-%m-%Y"),
                            "interval": "INTERVAL_QUARTER",
                        },
                        timeout=timeout_s,
                    )
                    tmrw_resp.raise_for_status()
                    tmrw_slots = parse_energyzero_public_response(
                        tmrw_resp.json(), tariff, latitude=latitude, longitude=longitude
                    )
                    merged = {s.start_utc.astimezone(timezone.utc): s for s in slots}
                    for s in tmrw_slots:
                        merged[s.start_utc.astimezone(timezone.utc)] = s
                    slots = [merged[k] for k in sorted(merged)]
                except Exception as tmrw_exc:
                    logger.info(
                        "EnergyZero tomorrow (%s) not available yet: %s",
                        local_tomorrow.isoformat(),
                        tmrw_exc,
                    )
        except Exception as primary_exc:
            logger.warning(
                "EnergyZero public 15m API failed (%s); falling back to legacy hourly endpoint",
                primary_exc,
            )
            from_dt = datetime(local_today.year, local_today.month, local_today.day, tzinfo=tz).astimezone(timezone.utc)
            till_dt = datetime(
                local_tomorrow.year, local_tomorrow.month, local_tomorrow.day, 23, 59, 59, tzinfo=tz
            ).astimezone(timezone.utc)
            resp = await http.get(
                legacy_url,
                params={
                    "fromDate": from_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "tillDate": till_dt.strftime("%Y-%m-%dT%H:%M:%S.999Z"),
                    "interval": 4,
                    "usageType": 1,
                    "inclBtw": "false",
                },
                timeout=timeout_s,
            )
            resp.raise_for_status()
            slots = parse_energyzero_legacy_response(
                resp.json(), tariff, latitude=latitude, longitude=longitude
            )

        counts = validate_daily_quarter_counts(slots, tz_name=tz_name)
        tomorrow_key = local_tomorrow.strftime("%Y-%m-%d")
        tomorrow_available = counts.get(tomorrow_key, 0) >= 92

        current_quarter = _floor_to_quarter(ts_now)
        today_key = local_today.strftime("%Y-%m-%d")
        allowed_days = {today_key, tomorrow_key} if tomorrow_available else {today_key}
        if include_past_today:
            filtered = [
                s for s in slots if s.start_utc.astimezone(tz).strftime("%Y-%m-%d") in allowed_days
            ]
        else:
            filtered = [
                s
                for s in slots
                if s.start_utc >= current_quarter
                and s.start_utc.astimezone(tz).strftime("%Y-%m-%d") in allowed_days
            ]

        return filtered, tomorrow_available
    finally:
        if owns_client:
            await http.aclose()


class EnergyZeroNlPriceProvider:
    """`PriceProvider` adapter for EnergyZero Netherlands 15-minute EPEX SPOT prices."""

    def __init__(
        self,
        tariff: TariffConfig,
        *,
        tz_name: str = "Europe/Amsterdam",
        latitude: float = 52.10,
        longitude: float = 5.10,
        timeout_s: float = 15.0,
        public_url: str = ENERGYZERO_PUBLIC_URL,
        legacy_url: str = ENERGYZERO_LEGACY_URL,
        publish_hour: int = 13,
    ) -> None:
        self.tariff = tariff
        self.tz_name = tz_name
        self.latitude = latitude
        self.longitude = longitude
        self.timeout_s = timeout_s
        self.public_url = public_url
        self.legacy_url = legacy_url
        self.publish_hour = publish_hour

    async def fetch_prices(
        self,
        *,
        now_utc: datetime | None = None,
        include_past_today: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[PriceSlot], bool]:
        return await fetch_epex_prices(
            self.tariff,
            now_utc=now_utc,
            tz_name=self.tz_name,
            latitude=self.latitude,
            longitude=self.longitude,
            include_past_today=include_past_today,
            timeout_s=self.timeout_s,
            public_url=self.public_url,
            legacy_url=self.legacy_url,
            publish_hour=self.publish_hour,
            client=client,
        )


@register_price(
    "energyzero_nl",
    description="EnergyZero Public v1 15-minute EPEX SPOT NL (with hourly legacy fallback)",
    tier="core",
)
def _build_energyzero_nl(settings: Settings) -> EnergyZeroNlPriceProvider:
    opts = settings.prices.options or {}
    return EnergyZeroNlPriceProvider(
        settings.prices.tariff,
        tz_name=settings.location.timezone,
        latitude=settings.location.latitude,
        longitude=settings.location.longitude,
        timeout_s=float(opts.get("timeout_s", settings.http_timeout_s)),
        public_url=str(opts.get("url", opts.get("public_url", ENERGYZERO_PUBLIC_URL))),
        legacy_url=str(opts.get("legacy_url", ENERGYZERO_LEGACY_URL)),
        publish_hour=settings.prices.day_ahead_publish_hour,
    )
