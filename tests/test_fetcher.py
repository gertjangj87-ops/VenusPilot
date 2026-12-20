"""Tests for EPEX 15-min fetcher, 2027 Zonneplan tariff formula, Open-Meteo & Homey Insights."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from venuspilot.config import HomeyConfig, LocationConfig, PvPlaneConfig, TariffConfig
from venuspilot.fetcher import (
    ENERGYZERO_LEGACY_URL,
    ENERGYZERO_PUBLIC_URL,
    OPEN_METEO_URL,
    _expand_insights_to_quarters,
    fetch_epex_prices,
    fetch_homey_insights_7d,
    fetch_pv_forecast,
    parse_energyzero_public_response,
    validate_daily_quarter_counts,
)


def test_zonneplan_2027_tariff_exact_formula() -> None:
    tariff = TariffConfig()
    # Buy = 1.21 * epex_bare + 0.1265 (0.0200 + 0.1065 already incl. VAT)
    assert tariff.buy_price(0.10) == pytest.approx(0.2475, abs=1e-9)
    assert tariff.buy_price(0.00) == pytest.approx(0.1265, abs=1e-9)
    # Sell = epex_bare + 0.0200 (no VAT, no EB, NO max(0, ...) clamp!)
    assert tariff.sell_price(0.10) == pytest.approx(0.1200, abs=1e-9)
    assert tariff.sell_price(-0.15) == pytest.approx(-0.1300, abs=1e-9)
    assert tariff.buy_price(-0.15) == pytest.approx(1.21 * (-0.15) + 0.1265, abs=1e-9)


def _build_quarter_payload(start_utc: datetime, num_quarters: int) -> dict:
    entries = []
    for i in range(num_quarters):
        s = start_utc + timedelta(minutes=15 * i)
        e = s + timedelta(minutes=15)
        entries.append(
            {
                "start": s.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end": e.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "price": {"value": f"{0.10 + (i % 12) * 0.01:.5f}"},
            }
        )
    return {
        "interval": "RESPONSE_INTERVAL_QUARTER",
        "base": entries,
    }


def test_parse_energyzero_public_96_quarters_per_day() -> None:
    start = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)  # 2026-12-19 00:00 CET
    payload = _build_quarter_payload(start, 96)
    slots = parse_energyzero_public_response(payload, TariffConfig())
    assert len(slots) == 96
    assert (slots[1].start_utc - slots[0].start_utc) == timedelta(minutes=15)
    assert slots[0].buy_eur_kwh == pytest.approx(1.21 * 0.10 + 0.1265, abs=1e-9)
    assert slots[0].sell_eur_kwh == pytest.approx(0.12, abs=1e-9)


@pytest.mark.asyncio
async def test_fetch_epex_before_1305_does_not_fabricate_tomorrow() -> None:
    # Today = 2026-12-19 CET (starts 2026-12-18T23:00Z). Only today's 96 quarters exist.
    day_start = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)
    now_utc = datetime(2026, 12, 19, 10, 5, tzinfo=timezone.utc)  # 11:05 CET -> 52 quarters left today

    with respx.mock:
        respx.get(ENERGYZERO_PUBLIC_URL).mock(
            return_value=httpx.Response(200, json=_build_quarter_payload(day_start, 96))
        )
        slots, tomorrow_ok = await fetch_epex_prices(
            TariffConfig(), now_utc=now_utc, tz_name="Europe/Amsterdam"
        )

    assert tomorrow_ok is False
    # 11:00 CET .. 23:45 CET inclusive = 13 hours * 4 = 52 quarters
    assert len(slots) == 52
    assert slots[0].start_utc == datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_fetch_epex_falls_back_to_legacy_hourly_expansion() -> None:
    day_start = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)
    now_utc = datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc)  # 15:00 CET
    # 48 hourly entries (today + tomorrow)
    legacy = {
        "Prices": [
            {
                "readingDate": (day_start + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "price": 0.12,
            }
            for h in range(48)
        ]
    }

    with respx.mock:
        respx.get(ENERGYZERO_PUBLIC_URL).mock(return_value=httpx.Response(503))
        respx.get(ENERGYZERO_LEGACY_URL).mock(return_value=httpx.Response(200, json=legacy))
        slots, tomorrow_ok = await fetch_epex_prices(
            TariffConfig(), now_utc=now_utc, tz_name="Europe/Amsterdam"
        )

    assert tomorrow_ok is True
    # 9 hours left today (36) + 24 hours tomorrow (96) = 132 quarters
    assert len(slots) == 132


@pytest.mark.asyncio
async def test_fetch_pv_forecast_open_meteo_gti() -> None:
    """Item 13: Open-Meteo `12:00Z` (preceding 15m average) aligns to EPEX slot `11:45Z`."""
    payload = {
        "minutely_15": {
            "time": ["2026-12-19T11:45", "2026-12-19T12:00"],
            "global_tilted_irradiance": [250.0, 500.0],
        }
    }
    with respx.mock:
        respx.get(OPEN_METEO_URL).mock(return_value=httpx.Response(200, json=payload))
        forecast = await fetch_pv_forecast(
            LocationConfig(),
            [PvPlaneConfig(name="south", kwp=4.0, tilt=35.0, azimuth=0.0)],
        )

    # 11:45Z Open-Meteo -> 11:30Z EPEX slot; 12:00Z Open-Meteo -> 11:45Z EPEX slot!
    t_1130 = datetime(2026, 12, 19, 11, 30, tzinfo=timezone.utc)
    t_1145 = datetime(2026, 12, 19, 11, 45, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    assert forecast[t_1130].raw_w == 1000.0
    assert forecast[t_1145].raw_w == 2000.0
    assert t_1200 not in forecast


def test_expand_hourly_homey_insights_to_quarters() -> None:
    entries = [
        {"t": "2026-12-18T10:00:00.000Z", "v": 420.0},
        {"t": "2026-12-18T11:00:00.000Z", "v": 380.0},
    ]
    quarters = _expand_insights_to_quarters(entries)
    assert len(quarters) == 8
    assert quarters[0] == (datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc), 420.0)
    assert quarters[3] == (datetime(2026, 12, 18, 10, 45, tzinfo=timezone.utc), 420.0)
    assert quarters[4] == (datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc), 380.0)


@pytest.mark.asyncio
async def test_homey_insights_url_encodes_uri_and_log_id() -> None:
    """Audit 4.3: `homey:device:<uuid>` URI must be percent-encoded in the Insights request path."""
    cfg = HomeyConfig(base_url="http://192.168.1.10", api_key="secret-token")
    expected_url = (
        "http://192.168.1.10/api/manager/insights/log/"
        "homey%3Adevice%3Aabc-123/measure_power/entry"
    )
    with respx.mock:
        route = respx.get(expected_url).mock(
            return_value=httpx.Response(
                200,
                json={"values": [{"t": "2026-12-18T10:00:00.000Z", "v": 410.0}]},
            )
        )
        rows = await fetch_homey_insights_7d(cfg, "homey:device:abc-123", "measure_power")

    assert route.call_count == 1
    assert len(rows) == 1
    assert rows[0][1] == 410.0


@pytest.mark.asyncio
async def test_fetch_epex_include_past_today_and_dst_transitions(caplog) -> None:
    """Audit 2.1a/1.4: `include_past_today=True` keeps all 96 slots; DST 92/100 days emit no warning."""
    # Spring DST 2027-03-28 (CET -> CEST): 92 quarters starting 2027-03-27T23:00Z
    spring_start = datetime(2027, 3, 27, 23, 0, tzinfo=timezone.utc)
    spring_now = datetime(2027, 3, 28, 10, 5, tzinfo=timezone.utc)
    with respx.mock, caplog.at_level("WARNING", logger="venuspilot.fetcher"):
        respx.get(ENERGYZERO_PUBLIC_URL).mock(
            return_value=httpx.Response(200, json=_build_quarter_payload(spring_start, 92))
        )
        slots_spring, tom = await fetch_epex_prices(
            TariffConfig(), now_utc=spring_now, tz_name="Europe/Amsterdam", include_past_today=True
        )
    assert tom is False
    assert len(slots_spring) == 92
    assert not [r for r in caplog.records if "EPEX slot count" in r.message]

    # Autumn DST 2027-10-31 (CEST -> CET): 100 quarters starting 2027-10-30T22:00Z
    autumn_start = datetime(2027, 10, 30, 22, 0, tzinfo=timezone.utc)
    autumn_slots = parse_energyzero_public_response(_build_quarter_payload(autumn_start, 100), TariffConfig())
    caplog.clear()
    with caplog.at_level("WARNING", logger="venuspilot.fetcher"):
        counts = validate_daily_quarter_counts(autumn_slots, tz_name="Europe/Amsterdam")
    assert counts["2027-10-31"] == 100
    assert not [r for r in caplog.records if "EPEX slot count" in r.message]


@pytest.mark.asyncio
async def test_energyzero_skips_corrupt_nan_null_entries_and_open_meteo_ignores_inf() -> None:
    """SIL-4 #4: Individual null/''/NaN/Inf entries are skipped instead of crashing or dropping valid feed."""
    t0 = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    payload = {
        "interval": "RESPONSE_INTERVAL_QUARTER",
        "base": [
            {"start": "2027-01-10T12:00:00Z", "end": "2027-01-10T12:15:00Z", "price": {"value": "0.10"}},
            {"start": "2027-01-10T12:15:00Z", "end": "2027-01-10T12:30:00Z", "price": {"value": None}},
            {"start": "2027-01-10T12:30:00Z", "end": "2027-01-10T12:45:00Z", "price": {"value": ""}},
            {"start": "2027-01-10T12:45:00Z", "end": "2027-01-10T13:00:00Z", "price": {"value": "NaN"}},
            {"start": "2027-01-10T13:00:00Z", "end": "2027-01-10T13:15:00Z", "price": {"value": "Infinity"}},
            {"start": "2027-01-10T13:15:00Z", "end": "2027-01-10T13:30:00Z", "price": {"value": "0.15"}},
        ],
    }
    slots = parse_energyzero_public_response(payload, TariffConfig())
    assert len(slots) == 2
    assert slots[0].start_utc == t0
    assert slots[1].start_utc == t0 + timedelta(minutes=75)

    # Open-Meteo Inf/NaN/None GTI values safely coerced to 0.0 (never inf!)
    om_payload = {
        "minutely_15": {
            "time": ["2027-01-10T12:00", "2027-01-10T12:15", "2027-01-10T12:30"],
            "global_tilted_irradiance": [None, "NaN", "Infinity"],
        }
    }
    with respx.mock:
        respx.get(OPEN_METEO_URL).mock(return_value=httpx.Response(200, json=om_payload))
        fc = await fetch_pv_forecast(LocationConfig(), [PvPlaneConfig(kwp=4.0)])
    assert all(slot.raw_w == 0.0 for slot in fc.values())


@pytest.mark.asyncio
async def test_homey_insights_parses_epoch_ms_and_warns_on_unexpected_unit(caplog) -> None:
    """SIL-4 #21: Supports integer epoch-ms timestamps and warns if Homey Insights unit != 'W'."""
    t1_ms = int(datetime(2027, 1, 10, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
    t2_ms = int(datetime(2027, 1, 10, 11, 0, tzinfo=timezone.utc).timestamp() * 1000)
    quarters = _expand_insights_to_quarters([{"t": t1_ms, "v": 450.0}, {"t": t2_ms, "v": 520.0}])
    assert len(quarters) == 8
    assert quarters[0] == (datetime(2027, 1, 10, 10, 0, tzinfo=timezone.utc), 450.0)
    assert quarters[4] == (datetime(2027, 1, 10, 11, 0, tzinfo=timezone.utc), 520.0)

    cfg = HomeyConfig(base_url="http://192.168.1.10", api_key="tok")
    with respx.mock, caplog.at_level("WARNING", logger="venuspilot.fetcher"):
        respx.get(
            "http://192.168.1.10/api/manager/insights/log/homey%3Adevice%3A1/meter_power/entry"
        ).mock(
            return_value=httpx.Response(
                200,
                json={"unit": "kWh", "values": [{"t": t1_ms, "v": 1234.5}]},
            )
        )
        rows = await fetch_homey_insights_7d(cfg, "homey:device:1", "meter_power")
    assert len(rows) == 1
    assert any("unexpected unit='kWh'" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_commit2_homey_live_nan_and_url_encoding_plus_config_validation(tmp_path, monkeypatch) -> None:
    """Commit 2H/2I: Homey live PV/EV NaN guard & URL-encoding; round_power_w, FileNotFoundError, env revalidation."""
    from pydantic import ValidationError

    from venuspilot.config import (
        BatteryConfig,
        CalibrationConfig,
        HomeyConfig,
        HomeyInsightsConfig,
        load_settings,
    )
    from venuspilot.fetcher import fetch_homey_ev_charging_state, fetch_homey_live_pv_w

    # 1. Homey live PV & EV polling: URL-encodes device_id and rejects NaN/Inf cleanly
    cfg = HomeyConfig(
        base_url="http://homey.local",
        api_key="tok",
        ev_device_id="dev/with space",
        ev_power_capability="measure_power",
        insights=HomeyInsightsConfig(
            pv_live_device_id="pv/dev#1",
            pv_live_capability="measure_power",
        ),
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get("http://homey.local/api/manager/devices/device/pv%2Fdev%231").mock(
            return_value=httpx.Response(200, json={"capabilitiesObj": {"measure_power": {"value": "NaN"}}})
        )
        mock.get("http://homey.local/api/manager/devices/device/dev%2Fwith%20space").mock(
            return_value=httpx.Response(200, json={"capabilitiesObj": {"measure_power": {"value": "Infinity"}}})
        )
        assert await fetch_homey_live_pv_w(cfg) is None
        assert await fetch_homey_ev_charging_state(cfg) is None

    # 2. BatteryConfig.round_power_w NEVER exceeds limit_w after step rounding!
    batt = BatteryConfig(power_step_w=50)
    assert batt.round_power_w(830, 820) == 800
    assert batt.round_power_w(840, 840) == 800
    assert batt.round_power_w(800, 800) == 800

    # 3. CalibrationConfig bounds validation
    with pytest.raises(ValidationError, match="rte_min"):
        CalibrationConfig(rte_min=0.40)
    with pytest.raises(ValidationError, match="rte_default"):
        CalibrationConfig(rte_min=0.74, rte_default=0.90, rte_max=0.86)
    with pytest.raises(ValidationError, match="pv_factor_default"):
        CalibrationConfig(pv_factor_min=0.50, pv_factor_default=1.50, pv_factor_max=1.30)

    # 4. load_settings raises FileNotFoundError on explicit missing path or CONFIG_PATH
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "does_not_exist.yaml")
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "env_missing.yaml"))
    with pytest.raises(FileNotFoundError):
        load_settings()

    # 5. load_settings revalidates env overrides (MARSTEK_PORT=99999 MUST fail!)
    cfg_file = tmp_path / "ok.yaml"
    cfg_file.write_text("log_level: INFO\n", encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("MARSTEK_PORT", "99999")
    with pytest.raises(ValidationError):
        load_settings()
