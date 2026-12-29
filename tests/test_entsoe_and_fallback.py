"""Tests for the official ENTSO-E (A44) price adapter, FallbackPriceProvider, and secret redaction."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from venuspilot.adapters.prices.entsoe.provider import (
    ENTSOE_API_URL,
    fetch_entsoe_prices,
    parse_entsoe_day_ahead_xml,
    resolve_bidding_zone_eic,
)
from venuspilot.adapters.prices.epex_predictor.provider import ForecastTailPriceProvider
from venuspilot.adapters.prices.fallback import FallbackPriceProvider
from venuspilot.adapters.registry import create_price_provider
from venuspilot.core.config import Settings, TariffConfig
from venuspilot.core.logging_utils import sanitize_secrets
from venuspilot.core.models import PriceSlot


_SAMPLE_ENTSOE_15M_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Publication_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3">
  <TimeSeries>
    <price_Measure_Unit.name>MWH</price_Measure_Unit.name>
    <Period>
      <timeInterval>
        <start>2027-01-15T00:00Z</start>
        <end>2027-01-15T01:00Z</end>
      </timeInterval>
      <resolution>PT15M</resolution>
      <Point><position>1</position><price.amount>80.00</price.amount></Point>
      <!-- position 2 omitted (ENTSO-E A03 variable-sized block -> forward-fills 80.00) -->
      <Point><position>3</position><price.amount>-25.00</price.amount></Point>
      <Point><position>4</position><price.amount>110.50</price.amount></Point>
    </Period>
  </TimeSeries>
</Publication_MarketDocument>
"""

_SAMPLE_ENTSOE_60M_AND_15M_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Publication_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3">
  <TimeSeries>
    <price_Measure_Unit.name>MWH</price_Measure_Unit.name>
    <Period>
      <timeInterval>
        <start>2027-01-15T00:00Z</start>
        <end>2027-01-15T02:00Z</end>
      </timeInterval>
      <resolution>PT60M</resolution>
      <Point><position>1</position><price.amount>50.00</price.amount></Point>
      <Point><position>2</position><price.amount>90.00</price.amount></Point>
    </Period>
  </TimeSeries>
  <TimeSeries>
    <price_Measure_Unit.name>MWH</price_Measure_Unit.name>
    <Period>
      <timeInterval>
        <start>2027-01-15T00:00Z</start>
        <end>2027-01-15T01:00Z</end>
      </timeInterval>
      <resolution>PT15M</resolution>
      <Point><position>1</position><price.amount>60.00</price.amount></Point>
      <Point><position>2</position><price.amount>62.00</price.amount></Point>
      <Point><position>3</position><price.amount>64.00</price.amount></Point>
      <Point><position>4</position><price.amount>66.00</price.amount></Point>
    </Period>
  </TimeSeries>
</Publication_MarketDocument>
"""

_SAMPLE_ENTSOE_ACK_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Acknowledgement_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-1:acknowledgementdocument:7:0">
  <Reason>
    <code>999</code>
    <text>No matching data found for Data item Day-ahead Prices</text>
  </Reason>
</Acknowledgement_MarketDocument>
"""


def test_resolve_bidding_zone_eic() -> None:
    assert resolve_bidding_zone_eic("NL") == "10YNL----------L"
    assert resolve_bidding_zone_eic("de-lu") == "10Y1001A1001A82H"
    assert resolve_bidding_zone_eic("10YNL----------L") == "10YNL----------L"
    with pytest.raises(ValueError):
        resolve_bidding_zone_eic("MARS")


def test_parse_entsoe_15m_a03_forward_fill_and_negative_prices() -> None:
    tariff = TariffConfig()
    slots = parse_entsoe_day_ahead_xml(_SAMPLE_ENTSOE_15M_XML, tariff)
    assert len(slots) == 4
    assert [s.spot_eur_kwh for s in slots] == pytest.approx([0.08, 0.08, -0.025, 0.1105])
    assert all(not s.is_predicted for s in slots)
    assert slots[2].sell_eur_kwh < 0.0  # negative export preserved


def test_parse_entsoe_prefers_15m_over_60m_and_expands_60m() -> None:
    tariff = TariffConfig()
    slots = parse_entsoe_day_ahead_xml(_SAMPLE_ENTSOE_60M_AND_15M_XML, tariff)
    assert len(slots) == 8
    # First hour uses PT15M (60, 62, 64, 66 EUR/MWh)
    assert [s.spot_eur_kwh for s in slots[:4]] == pytest.approx([0.060, 0.062, 0.064, 0.066])
    # Second hour falls back to PT60M expanded to 4 quarters (90 EUR/MWh)
    assert [s.spot_eur_kwh for s in slots[4:]] == pytest.approx([0.090, 0.090, 0.090, 0.090])


def test_parse_entsoe_acknowledgement_raises() -> None:
    with pytest.raises(ValueError, match="Acknowledgement 999"):
        parse_entsoe_day_ahead_xml(_SAMPLE_ENTSOE_ACK_XML, TariffConfig())


@pytest.mark.asyncio
async def test_fetch_entsoe_prices_http_error_never_leaks_token() -> None:
    secret_token = "super-secret-entsoe-uuid-1234"
    with respx.mock:
        respx.get(ENTSOE_API_URL).mock(return_value=httpx.Response(599, text="Service unavailable"))
        with pytest.raises(RuntimeError) as exc_info:
            await fetch_entsoe_prices(secret_token, TariffConfig(), bidding_zone="NL")
    assert secret_token not in str(exc_info.value)
    assert "HTTP 599" in str(exc_info.value)

    # Also verify log sanitizer redacts securityToken=...
    redacted = sanitize_secrets(f"GET {ENTSOE_API_URL}?securityToken={secret_token}&documentType=A44")
    assert secret_token not in redacted
    assert "securityToken=***" in redacted


class _StubProvider:
    def __init__(self, slots: list[PriceSlot] | None = None, tmrw: bool = False, fail: bool = False) -> None:
        self._slots = slots or []
        self._tmrw = tmrw
        self._fail = fail
        self.calls = 0

    async def fetch_prices(self, **kwargs):
        self.calls += 1
        if self._fail:
            raise RuntimeError("upstream 599")
        return list(self._slots), self._tmrw


def _slot(ts: datetime, spot: float) -> PriceSlot:
    t = TariffConfig()
    return PriceSlot(
        start_utc=ts,
        end_utc=ts + timedelta(minutes=15),
        spot_eur_kwh=spot,
        buy_eur_kwh=t.buy_price(spot),
        sell_eur_kwh=t.sell_price(spot, slot_start_utc=ts),
    )


@pytest.mark.asyncio
async def test_fallback_price_provider_on_error_and_after_1305_missing_tomorrow() -> None:
    ts_morning = datetime(2027, 1, 15, 9, 0, tzinfo=timezone.utc)  # 10:00 CET
    ts_afternoon = datetime(2027, 1, 15, 12, 30, tzinfo=timezone.utc)  # 13:30 CET

    s1 = [_slot(ts_morning, 0.10)]
    s2 = [_slot(ts_morning, 0.11)]

    # 1. Primary fails -> fallback used
    p_fail = _StubProvider(fail=True)
    fb_ok = _StubProvider(slots=s2, tmrw=False)
    chain = FallbackPriceProvider(p_fail, fb_ok, primary_name="entsoe", fallback_name="energyzero_nl")
    res, tmrw = await chain.fetch_prices(now_utc=ts_morning)
    assert res == s2
    assert p_fail.calls == 1 and fb_ok.calls == 1

    # 2. Primary succeeds before 13:05 -> fallback NOT even called
    p_ok = _StubProvider(slots=s1, tmrw=False)
    fb_unused = _StubProvider(slots=s2, tmrw=True)
    chain2 = FallbackPriceProvider(p_ok, fb_unused)
    res2, _ = await chain2.fetch_prices(now_utc=ts_morning)
    assert res2 == s1
    assert fb_unused.calls == 0

    # 3. Primary misses tomorrow after 13:05 while fallback HAS tomorrow -> fallback wins
    p_no_tmrw = _StubProvider(slots=s1, tmrw=False)
    fb_has_tmrw = _StubProvider(slots=s2, tmrw=True)
    chain3 = FallbackPriceProvider(p_no_tmrw, fb_has_tmrw)
    res3, tmrw3 = await chain3.fetch_prices(now_utc=ts_afternoon)
    assert res3 == s2
    assert tmrw3 is True


def test_registry_chains_entsoe_fallback_and_forecast_tail() -> None:
    s = Settings(
        prices={
            "type": "entsoe",
            "fallback_type": "energyzero_nl",
            "options": {"api_key": "dummy", "bidding_zone": "NL"},
            "forecast": {"enabled": True},
        }
    )
    provider = create_price_provider(s)
    assert isinstance(provider, ForecastTailPriceProvider)
    assert isinstance(provider.primary, FallbackPriceProvider)
