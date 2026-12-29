"""Official ENTSO-E Transparency Platform (A44 Day-Ahead) price provider.

Fetches 15-minute (or 60-minute, expanded to 4 quarters) European Day-Ahead wholesale
electricity prices directly from `https://web-api.tp.entsoe.eu/api` using Python's
standard library `xml.etree.ElementTree` (zero extra dependencies).

Handles:
- Both `PT15M` and `PT60M` periods (preferring `PT15M` when both are published for a timestamp).
- ENTSO-E `A03` variable-sized block curveType (forward-filling omitted consecutive positions).
- `EUR/MWh` -> `EUR/kWh` conversion without clamping negative prices.
- Retail buy/export conversion via VenusPilot's configured `TariffConfig`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

from venuspilot.adapters.prices.energyzero_nl.provider import validate_daily_quarter_counts
from venuspilot.adapters.registry import register_price
from venuspilot.core.config import Settings, TariffConfig
from venuspilot.core.models import PriceSlot

logger = logging.getLogger("venuspilot.adapters.prices.entsoe")

ENTSOE_API_URL = "https://web-api.tp.entsoe.eu/api"

# Standard European bidding-zone EIC codes
BIDDING_ZONE_EIC: dict[str, str] = {
    "NL": "10YNL----------L",
    "DE_LU": "10Y1001A1001A82H",
    "DE": "10Y1001A1001A82H",
    "BE": "10YBE----------2",
    "FR": "10YFR-RTE------C",
    "AT": "10YAT-APG------L",
    "DK_1": "10YDK-1--------W",
    "DK_2": "10YDK-2--------M",
    "SE_1": "10Y1001A1001A44P",
    "SE_2": "10Y1001A1001A45N",
    "SE_3": "10Y1001A1001A46L",
    "SE_4": "10Y1001A1001A47J",
    "ES": "10YES-REE------0",
    "PT": "10YPT-REN------W",
    "NO_1": "10YNO-1--------2",
    "NO_2": "10YNO-2--------T",
    "NO_3": "10YNO-3--------J",
    "NO_4": "10YNO-4--------9",
    "NO_5": "10Y1001A1001A48H",
    "PL": "10YPL-AREA-----S",
    "CZ": "10YCZ-CEPS-----N",
}


def resolve_bidding_zone_eic(zone: str) -> str:
    """Resolve a human-readable bidding zone (`NL`, `DE_LU`, ...) or raw 16-char EIC code."""
    key = zone.strip().upper().replace("-", "_")
    if key in BIDDING_ZONE_EIC:
        return BIDDING_ZONE_EIC[key]
    raw = zone.strip()
    if len(raw) == 16 and raw.startswith("10Y"):
        return raw
    raise ValueError(
        f"Unknown ENTSO-E bidding zone {zone!r}. Use a known zone ({', '.join(sorted(BIDDING_ZONE_EIC))}) "
        "or a 16-character EIC code (e.g. '10YNL----------L')."
    )


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_child(elem: ET.Element, name: str) -> ET.Element | None:
    for child in elem:
        if _local_tag(child.tag) == name:
            return child
    return None


def _find_children(elem: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in elem if _local_tag(child.tag) == name]


def _parse_entsoe_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_entsoe_period(dt_utc: datetime) -> str:
    return dt_utc.astimezone(timezone.utc).strftime("%Y%m%d%H%M")


def parse_entsoe_day_ahead_xml(
    xml_text: str,
    tariff: TariffConfig,
    *,
    latitude: float = 52.10,
    longitude: float = 5.10,
) -> list[PriceSlot]:
    """Parse ENTSO-E A44 `Publication_MarketDocument` XML into 15-minute UTC `PriceSlot`s."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid ENTSO-E XML response: {exc}") from exc

    root_name = _local_tag(root.tag)
    if root_name == "Acknowledgement_MarketDocument":
        reason_el = _find_child(root, "Reason")
        code_el = _find_child(reason_el, "code") if reason_el is not None else None
        text_el = _find_child(reason_el, "text") if reason_el is not None else None
        code = (code_el.text or "").strip() if code_el is not None else "?"
        msg = (text_el.text or "").strip() if text_el is not None else "No data"
        raise ValueError(f"ENTSO-E returned Acknowledgement {code}: {msg}")

    # Store `(resolution_minutes, spot_eur_kwh)` per quarter start so PT15M beats PT60M
    slots_by_ts: dict[datetime, tuple[int, float]] = {}
    skipped = 0

    for ts_elem in _find_children(root, "TimeSeries"):
        curr_el = _find_child(ts_elem, "currency_Unit.name")
        curr_name = (curr_el.text or "EUR").strip().upper() if curr_el is not None else "EUR"
        if curr_name != "EUR":
            logger.warning(
                "ENTSO-E TimeSeries currency is %r (expected 'EUR'); prices will be interpreted as EUR/kWh",
                curr_name,
            )
        unit_el = _find_child(ts_elem, "price_Measure_Unit.name")
        unit_name = (unit_el.text or "MWH").strip().upper() if unit_el is not None else "MWH"
        divisor = 1000.0 if unit_name == "MWH" else 1.0

        for period in _find_children(ts_elem, "Period"):
            ti = _find_child(period, "timeInterval")
            res_el = _find_child(period, "resolution")
            if ti is None or res_el is None or not res_el.text:
                continue
            res_str = res_el.text.strip().upper()
            if res_str == "PT15M":
                step_min = 15
            elif res_str == "PT60M":
                step_min = 60
            else:
                logger.debug("Skipping unsupported ENTSO-E resolution %r", res_str)
                continue

            start_el = _find_child(ti, "start")
            end_el = _find_child(ti, "end")
            if start_el is None or end_el is None or not start_el.text or not end_el.text:
                continue
            try:
                p_start = _parse_entsoe_iso_utc(start_el.text)
                p_end = _parse_entsoe_iso_utc(end_el.text)
            except ValueError:
                skipped += 1
                continue

            total_steps = int(round((p_end - p_start).total_seconds() / (step_min * 60.0)))
            if total_steps <= 0:
                continue

            raw_points: dict[int, float] = {}
            for pt in _find_children(period, "Point"):
                pos_el = _find_child(pt, "position")
                amt_el = _find_child(pt, "price.amount")
                if pos_el is None or amt_el is None or not pos_el.text or not amt_el.text:
                    skipped += 1
                    continue
                try:
                    pos = int(pos_el.text.strip())
                    price_val = float(amt_el.text.strip()) / divisor
                except ValueError:
                    skipped += 1
                    continue
                if pos < 1 or pos > total_steps or not math.isfinite(price_val):
                    skipped += 1
                    continue
                raw_points[pos] = price_val

            if not raw_points:
                continue

            # Forward-fill omitted positions (ENTSO-E A03 variable-sized blocks)
            last_val: float | None = None
            for pos in range(1, total_steps + 1):
                if pos in raw_points:
                    last_val = raw_points[pos]
                if last_val is None:
                    continue
                interval_start = p_start + timedelta(minutes=step_min * (pos - 1))
                sub_quarters = step_min // 15
                for q in range(sub_quarters):
                    q_start = interval_start + timedelta(minutes=15 * q)
                    existing = slots_by_ts.get(q_start)
                    # Prefer finer resolution (15m over 60m)
                    if existing is None or step_min <= existing[0]:
                        slots_by_ts[q_start] = (step_min, last_val)

    if skipped > 0:
        logger.warning("Skipped %d invalid/non-finite ENTSO-E XML points", skipped)
    if not slots_by_ts:
        raise ValueError("ENTSO-E XML payload contained zero valid finite price slots")

    result: list[PriceSlot] = []
    for q_start in sorted(slots_by_ts.keys()):
        _, spot = slots_by_ts[q_start]
        buy = tariff.buy_price(spot)
        sell = tariff.sell_price(
            spot,
            slot_start_utc=q_start,
            latitude=latitude,
            longitude=longitude,
        )
        if not (math.isfinite(buy) and math.isfinite(sell)):
            continue
        result.append(
            PriceSlot(
                start_utc=q_start,
                end_utc=q_start + timedelta(minutes=15),
                spot_eur_kwh=round(spot, 6),
                buy_eur_kwh=round(buy, 6),
                sell_eur_kwh=round(sell, 6),
                is_predicted=False,
            )
        )
    if not result:
        raise ValueError("ENTSO-E XML produced zero finite retail price slots")
    return result


async def fetch_entsoe_prices(
    api_key: str,
    tariff: TariffConfig,
    *,
    bidding_zone: str = "NL",
    now_utc: datetime | None = None,
    tz_name: str = "Europe/Amsterdam",
    latitude: float = 52.10,
    longitude: float = 5.10,
    include_past_today: bool = False,
    timeout_s: float = 45.0,
    api_url: str = ENTSOE_API_URL,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[PriceSlot], bool]:
    """Fetch official Day-Ahead prices for today + tomorrow from ENTSO-E Transparency Platform."""
    token = api_key.strip()
    if not token:
        raise ValueError(
            "ENTSO-E API key is missing; set ENTSOE_API_KEY in .env (or prices.options.api_key)"
        )
    eic = resolve_bidding_zone_eic(bidding_zone)
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tz = ZoneInfo(tz_name)
    local_today = ts_now.astimezone(tz).date()
    local_tomorrow = local_today + timedelta(days=1)

    period_start = datetime(
        local_today.year, local_today.month, local_today.day, 0, 0, tzinfo=tz
    ).astimezone(timezone.utc)
    period_end = (
        datetime(local_tomorrow.year, local_tomorrow.month, local_tomorrow.day, 0, 0, tzinfo=tz)
        + timedelta(days=1)
    ).astimezone(timezone.utc)

    params = {
        "securityToken": token,
        "documentType": "A44",
        "in_Domain": eic,
        "out_Domain": eic,
        "periodStart": _format_entsoe_period(period_start),
        "periodEnd": _format_entsoe_period(period_end),
    }

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_s)
    try:
        resp = await http.get(api_url, params=params, timeout=timeout_s)
        if resp.status_code != 200:
            # Never include `resp.request.url` (which contains securityToken) in error messages
            raise RuntimeError(f"ENTSO-E HTTP {resp.status_code} for zone {bidding_zone}")
        slots = parse_entsoe_day_ahead_xml(
            resp.text,
            tariff,
            latitude=latitude,
            longitude=longitude,
        )
    finally:
        if owns_client:
            await http.aclose()

    counts = validate_daily_quarter_counts(slots, tz_name=tz_name, log=logger)
    tomorrow_key = local_tomorrow.strftime("%Y-%m-%d")
    tomorrow_available = counts.get(tomorrow_key, 0) >= 92

    if not include_past_today:
        slots = [s for s in slots if s.end_utc > ts_now]

    return slots, tomorrow_available


class EntsoePriceProvider:
    """`PriceProvider` backed by the official ENTSO-E Transparency Platform (A44)."""

    def __init__(
        self,
        *,
        api_key: str,
        tariff: TariffConfig,
        bidding_zone: str = "NL",
        tz_name: str = "Europe/Amsterdam",
        latitude: float = 52.10,
        longitude: float = 5.10,
        timeout_s: float = 45.0,
        api_url: str = ENTSOE_API_URL,
    ) -> None:
        self.api_key = api_key
        self.tariff = tariff
        self.bidding_zone = bidding_zone
        self.tz_name = tz_name
        self.latitude = latitude
        self.longitude = longitude
        self.timeout_s = timeout_s
        self.api_url = api_url

    async def fetch_prices(
        self,
        *,
        now_utc: datetime | None = None,
        include_past_today: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[PriceSlot], bool]:
        return await fetch_entsoe_prices(
            self.api_key,
            self.tariff,
            bidding_zone=self.bidding_zone,
            now_utc=now_utc,
            tz_name=self.tz_name,
            latitude=self.latitude,
            longitude=self.longitude,
            include_past_today=include_past_today,
            timeout_s=self.timeout_s,
            api_url=self.api_url,
            client=client,
        )


@register_price(
    "entsoe",
    description="Official ENTSO-E Transparency Platform (A44 Day-Ahead, 15m/60m, pan-European)",
    tier="core",
)
def _build_entsoe_provider(settings: Settings) -> EntsoePriceProvider:
    opts = settings.prices.options or {}
    return EntsoePriceProvider(
        api_key=str(opts.get("api_key", "")),
        tariff=settings.tariff,
        bidding_zone=str(opts.get("bidding_zone", "NL")),
        tz_name=settings.location.timezone,
        latitude=settings.location.latitude,
        longitude=settings.location.longitude,
        timeout_s=float(opts.get("timeout_s", 45.0)),
        api_url=str(opts.get("url", ENTSOE_API_URL)),
    )
