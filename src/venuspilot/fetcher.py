"""Module 1: External data fetchers (15-min EPEX, Open-Meteo PV, Homey Insights)."""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from venuspilot.config import HomeyConfig, LocationConfig, PvPlaneConfig, TariffConfig
from venuspilot.models import PriceSlot, PvForecastSlot

logger = logging.getLogger("venuspilot.fetcher")

ENERGYZERO_PUBLIC_URL = "https://public.api.energyzero.nl/public/v1/prices"
ENERGYZERO_LEGACY_URL = "https://api.energyzero.nl/v1/energyprices"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


def _parse_iso_utc(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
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
) -> list[PriceSlot]:
    """Normalize raw (start_utc, end_utc, spot_eur) entries into 15-min PriceSlots.

    Validates slot duration. If an hourly slot (60 min) is encountered, expands it
    into 4 identical 15-minute slots and emits a warning.
    """
    result: dict[datetime, PriceSlot] = {}
    expanded_hourly_count = 0

    for start_utc, end_utc, spot in raw_slots:
        duration_min = int(round((end_utc - start_utc).total_seconds() / 60.0))
        buy = tariff.buy_price(spot)
        sell = tariff.sell_price(spot)

        if duration_min == 15:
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
                result[q_start] = PriceSlot(
                    start_utc=q_start,
                    end_utc=q_end,
                    spot_eur_kwh=spot,
                    buy_eur_kwh=buy,
                    sell_eur_kwh=sell,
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

    return _expand_to_quarters(raw_slots, tariff)


def parse_energyzero_legacy_response(
    payload: dict[str, Any],
    tariff: TariffConfig,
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

    return _expand_to_quarters(raw_slots, tariff)


def validate_daily_quarter_counts(slots: list[PriceSlot], tz_name: str = "Europe/Amsterdam") -> dict[str, int]:
    """Log received quarter-hourly slot counts per local day and warn if != 96 (excl. DST 92/100)."""
    tz = ZoneInfo(tz_name)
    counts: dict[str, int] = defaultdict(int)
    for slot in slots:
        local_day = slot.start_utc.astimezone(tz).strftime("%Y-%m-%d")
        counts[local_day] += 1

    if counts:
        summary = ", ".join(f"{day}={count}" for day, count in sorted(counts.items()))
        logger.info("EPEX quarter-hour validation: %s", summary)

    for day, count in sorted(counts.items()):
        # Standard day = 96; DST spring = 92; DST autumn = 100
        if count not in {92, 96, 100}:
            logger.warning("EPEX slot count for %s is %d (expected 96; DST 92/100)", day, count)

    return dict(counts)


async def fetch_epex_prices(
    tariff: TariffConfig,
    *,
    now_utc: datetime | None = None,
    tz_name: str = "Europe/Amsterdam",
    include_past_today: bool = False,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[PriceSlot], bool]:
    """Fetch 15-minute Dutch EPEX day-ahead prices from EnergyZero.

    Returns `(slots, tomorrow_available)`.
    When `include_past_today=False` (default), returns slots from current quarter onwards.
    When `include_past_today=True`, retains all 96 quarters of `local_today` (plus `local_tomorrow`
    when available) so the planner can compute full-day `v_end` and peak thresholds without drift.
    Primary source is EnergyZero Public v1 (`INTERVAL_QUARTER`, 96 slots/day).
    Falls back to legacy hourly endpoint (expanded to 4x15m) if primary fails.
    """
    ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tz = ZoneInfo(tz_name)
    local_today = ts_now.astimezone(tz).date()
    local_tomorrow = local_today + timedelta(days=1)

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=15.0)
    try:
        slots: list[PriceSlot] | None = None
        try:
            params = {
                "energyType": "ENERGY_TYPE_ELECTRICITY",
                "date": local_today.strftime("%d-%m-%Y"),
                "interval": "INTERVAL_QUARTER",
            }
            resp = await http.get(ENERGYZERO_PUBLIC_URL, params=params)
            resp.raise_for_status()
            slots = parse_energyzero_public_response(resp.json(), tariff)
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
                ENERGYZERO_LEGACY_URL,
                params={
                    "fromDate": from_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "tillDate": till_dt.strftime("%Y-%m-%dT%H:%M:%S.999Z"),
                    "interval": 4,
                    "usageType": 1,
                    "inclBtw": "false",
                },
            )
            resp.raise_for_status()
            slots = parse_energyzero_legacy_response(resp.json(), tariff)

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


def _align_open_meteo_quarter_start(ts_utc: datetime) -> datetime:
    """Align Open-Meteo `minutely_15` GTI timestamp to EPEX quarter-start convention.

    Open-Meteo `global_tilted_irradiance` represents the average over the PRECEDING
    15 minutes (e.g. `12:00Z` covers `11:45Z-12:00Z`), whereas EPEX slots are keyed
    by interval START (`11:45Z` covers `11:45Z-12:00Z`).
    """
    return ts_utc - timedelta(minutes=15)


async def fetch_pv_forecast(
    location: LocationConfig,
    pv_planes: list[PvPlaneConfig],
    *,
    forecast_days: int = 3,
    client: httpx.AsyncClient | None = None,
) -> dict[datetime, PvForecastSlot]:
    """Fetch 15-minute raw PV power forecast from Open-Meteo `global_tilted_irradiance`.

    Sums raw power `(GTI / 1000) * kWp * 1000 = GTI * kWp` across all configured roof planes
    and aligns timestamps by `-15 min` to match EPEX quarter-start keys.
    """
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
            data = (resp.json().get("minutely_15") or {})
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
                # GTI is W/m^2, STC is 1000 W/m^2 -> raw_w = (gti / 1000) * (kwp * 1000)
                totals[dt] += gti * plane.kwp

        return {
            ts: PvForecastSlot(start_utc=ts, raw_w=round(val, 1))
            for ts, val in sorted(totals.items())
        }
    finally:
        if owns_client:
            await http.aclose()


def _parse_insights_timestamp(t_raw: Any) -> datetime:
    """Parse Homey Insights timestamp (ISO-8601 string OR integer/float epoch ms or s)."""
    if isinstance(t_raw, (int, float)) and not isinstance(t_raw, bool):
        if not math.isfinite(float(t_raw)):
            raise ValueError(f"Non-finite epoch timestamp: {t_raw!r}")
        ts_val = float(t_raw)
        if ts_val > 1e11:  # Epoch milliseconds (e.g. 1700000000000)
            ts_val /= 1000.0
        return datetime.fromtimestamp(ts_val, tz=timezone.utc)
    text = str(t_raw).strip()
    if text.isdigit():
        ts_val = float(text)
        if ts_val > 1e11:
            ts_val /= 1000.0
        return datetime.fromtimestamp(ts_val, tz=timezone.utc)
    return _parse_iso_utc(text)


def _expand_insights_to_quarters(entries: list[dict[str, Any]]) -> list[tuple[datetime, float]]:
    """Convert Homey Insights `{t, v}` points into 15-min `(slot_start_utc, avg_w)` tuples.

    Supports both ISO-8601 strings and epoch-millisecond integers for `t`.
    If Homey returns 1-hour resolution (typical for `last7Days`), each hour point is
    expanded into its 4 constituent 15-minute slots. If sub-15-min points exist,
    they are averaged per 15-minute bucket.
    """
    parsed: list[tuple[datetime, float]] = []
    for item in entries:
        t_raw = item.get("t")
        v_raw = item.get("v")
        if t_raw is None or v_raw is None:
            continue
        try:
            dt = _parse_insights_timestamp(t_raw)
            val = float(v_raw)
            if not math.isfinite(val):
                continue
            parsed.append((dt, val))
        except (TypeError, ValueError, OSError, OverflowError):
            continue

    if not parsed:
        return []

    parsed.sort(key=lambda pair: pair[0])

    # Detect median step to determine whether entries are hourly
    step_s: float = 900.0
    if len(parsed) >= 2:
        deltas = sorted(
            (parsed[i + 1][0] - parsed[i][0]).total_seconds()
            for i in range(len(parsed) - 1)
            if (parsed[i + 1][0] - parsed[i][0]).total_seconds() > 0
        )
        if deltas:
            step_s = deltas[len(deltas) // 2]

    buckets: dict[datetime, list[float]] = defaultdict(list)
    if step_s >= 3000.0:
        # Hourly Insights points -> fan out across 4 quarters of that hour
        for ts, val in parsed:
            hour_start = ts.replace(minute=0, second=0, microsecond=0)
            for q in range(4):
                buckets[hour_start + timedelta(minutes=15 * q)].append(val)
    else:
        for ts, val in parsed:
            buckets[_floor_to_quarter(ts)].append(val)

    return [
        (slot_start, round(sum(vals) / len(vals), 1))
        for slot_start, vals in sorted(buckets.items())
    ]


async def fetch_homey_insights_7d(
    homey_cfg: HomeyConfig,
    uri: str,
    log_id: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> list[tuple[datetime, float]]:
    """Fetch last 7 days of a Homey Insights log via Homey Local API Key."""
    if not homey_cfg.api_key or not uri or not log_id:
        return []

    enc_uri = quote(uri, safe="")
    enc_log_id = quote(log_id, safe="")
    url = f"{homey_cfg.base_url.rstrip('/')}/api/manager/insights/log/{enc_uri}/{enc_log_id}/entry"
    headers = {"Authorization": f"Bearer {homey_cfg.api_key}"}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=15.0)
    try:
        resp = await http.get(url, headers=headers, params={"resolution": "last7Days"})
        resp.raise_for_status()
        body = resp.json()
        if isinstance(body, dict):
            unit = body.get("unit") if body.get("unit") is not None else body.get("units")
            if isinstance(unit, str) and unit.strip() and unit.strip().lower() not in {"w", "watt", "watts"}:
                logger.warning(
                    "Homey Insights log %s/%s reported unexpected unit=%r (expected 'W') — verify capability ID!",
                    uri,
                    log_id,
                    unit,
                )
            values = body.get("values", [])
        else:
            values = []
        return _expand_insights_to_quarters(values)
    finally:
        if owns_client:
            await http.aclose()


async def fetch_homey_live_pv_w(
    homey_cfg: HomeyConfig,
    *,
    client: httpx.AsyncClient | None = None,
) -> float | None:
    """Optionally poll live PV inverter power (W) from Homey Local API."""
    device_id = homey_cfg.insights.pv_live_device_id
    cap_id = homey_cfg.insights.pv_live_capability
    if not homey_cfg.api_key or not device_id or not cap_id:
        return None

    encoded_id = quote(device_id, safe="")
    url = f"{homey_cfg.base_url.rstrip('/')}/api/manager/devices/device/{encoded_id}"
    headers = {"Authorization": f"Bearer {homey_cfg.api_key}"}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=10.0)
    try:
        resp = await http.get(url, headers=headers)
        resp.raise_for_status()
        device = resp.json()
        cap_obj = (device.get("capabilitiesObj") or {}).get(cap_id)
        if isinstance(cap_obj, dict) and cap_obj.get("value") is not None:
            val = float(cap_obj["value"])
            if not math.isfinite(val):
                logger.warning("Ignoring non-finite live PV power value=%r from Homey", cap_obj["value"])
                return None
            return max(0.0, val)
        return None
    except Exception as exc:
        logger.warning("Failed to poll live PV power from Homey: %s", exc)
        return None
    finally:
        if owns_client:
            await http.aclose()


async def fetch_homey_ev_charging_state(
    homey_cfg: HomeyConfig,
    *,
    client: httpx.AsyncClient | None = None,
) -> bool | None:
    """Optional EV charger polling fallback via Homey Local API.

    Returns `True` if charger is actively charging, `False` if stopped, or `None`
    if unconfigured or unreachable.
    """
    device_id = homey_cfg.ev_device_id
    cap_id = homey_cfg.ev_power_capability
    if not homey_cfg.api_key or not device_id or not cap_id:
        return None

    encoded_id = quote(device_id, safe="")
    url = f"{homey_cfg.base_url.rstrip('/')}/api/manager/devices/device/{encoded_id}"
    headers = {"Authorization": f"Bearer {homey_cfg.api_key}"}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=10.0)
    try:
        resp = await http.get(url, headers=headers)
        resp.raise_for_status()
        device = resp.json()
        cap_obj = (device.get("capabilitiesObj") or {}).get(cap_id)
        if not isinstance(cap_obj, dict) or cap_obj.get("value") is None:
            return None
        val = cap_obj["value"]
        if isinstance(val, bool):
            return val
        num = float(val)
        if not math.isfinite(num):
            logger.warning("Ignoring non-finite EV power value=%r from Homey", val)
            return None
        return num >= homey_cfg.ev_active_threshold_w
    except Exception as exc:
        logger.warning("Failed to poll EV charger fallback from Homey: %s", exc)
        return None
    finally:
        if owns_client:
            await http.aclose()
