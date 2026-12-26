"""Tests for EPEX 15-min fetcher, 2027 Zonneplan tariff formula, Open-Meteo & config validation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from venuspilot.adapters.prices.energyzero_nl.provider import (
    ENERGYZERO_LEGACY_URL,
    ENERGYZERO_PUBLIC_URL,
    fetch_epex_prices,
    parse_energyzero_public_response,
    validate_daily_quarter_counts,
)
from venuspilot.adapters.prices.tariffs import is_daylight_utc
from venuspilot.adapters.solar.open_meteo.provider import (
    OPEN_METEO_URL,
    fetch_pv_forecast,
)
from venuspilot.core.config import LocationConfig, PvPlaneConfig, TariffConfig


def test_zonneplan_2027_tariff_exact_formula() -> None:
    tariff = TariffConfig()
    # Buy = 1.21 * epex_bare + 0.1265 (0.0200 + 0.1065 already incl. VAT)
    assert tariff.buy_price(0.10) == pytest.approx(0.2475, abs=1e-9)
    assert tariff.buy_price(0.00) == pytest.approx(0.1265, abs=1e-9)
    assert tariff.buy_price(-0.15) == pytest.approx(1.21 * (-0.15) + 0.1265, abs=1e-9)
    # Free-charging threshold: spot < -0.10455 -> buy_price < 0
    assert tariff.buy_price(-0.105) < 0.0
    assert tariff.buy_price(-0.104) > 0.0

    # Sell (Zonnebonus 2027):
    # 1. Daylight & spot > 0 -> (spot + bonus) * 1.10
    noon_utc = datetime(2027, 6, 21, 11, 0, tzinfo=timezone.utc)  # 13:00 CEST (daylight)
    assert is_daylight_utc(noon_utc, latitude=52.10, longitude=5.10) is True
    assert tariff.sell_price(0.052, slot_start_utc=noon_utc) == pytest.approx((0.052 + 0.02) * 1.10, abs=1e-9)
    assert tariff.sell_price(0.10, slot_start_utc=noon_utc) == pytest.approx(0.1320, abs=1e-9)

    # 2. Outside daylight (night) -> bare spot (NO +0.02, NO * 1.10)
    night_utc = datetime(2027, 1, 15, 22, 0, tzinfo=timezone.utc)  # 23:00 CET (night)
    assert is_daylight_utc(night_utc, latitude=52.10, longitude=5.10) is False
    assert tariff.sell_price(0.20, slot_start_utc=night_utc) == pytest.approx(0.2000, abs=1e-9)
    assert tariff.sell_price(0.10, slot_start_utc=night_utc) == pytest.approx(0.1000, abs=1e-9)
    assert tariff.sell_price(0.00, slot_start_utc=night_utc) == pytest.approx(0.0000, abs=1e-9)

    # 3. spot <= 0 -> multiplier NEVER applied (prevents -0.10 * 1.10 = -0.11!)
    assert tariff.sell_price(0.00, slot_start_utc=noon_utc) == pytest.approx(0.0000, abs=1e-9)
    assert tariff.sell_price(-0.02, slot_start_utc=noon_utc) == pytest.approx(-0.02, abs=1e-9)
    assert tariff.sell_price(-0.10, slot_start_utc=noon_utc) == pytest.approx(-0.10, abs=1e-9)
    assert tariff.sell_price(-0.10, slot_start_utc=night_utc) == pytest.approx(-0.10, abs=1e-9)
    assert tariff.sell_price(-0.15, slot_start_utc=noon_utc) == pytest.approx(-0.15, abs=1e-9)
    assert tariff.sell_price(-0.15) == pytest.approx(-0.15, abs=1e-9)

    # Even with sell_bonus_eur_kwh=0.0 and sell_bonus_positive_only=False, negative spot is never amplified
    tariff_zero_bonus = TariffConfig(sell_bonus_eur_kwh=0.0, sell_bonus_multiplier=1.10, sell_bonus_positive_only=False)
    assert tariff_zero_bonus.sell_price(0.10, slot_start_utc=noon_utc) == pytest.approx(0.1100, abs=1e-9)
    assert tariff_zero_bonus.sell_price(0.10, slot_start_utc=night_utc) == pytest.approx(0.1000, abs=1e-9)
    assert tariff_zero_bonus.sell_price(0.00, slot_start_utc=noon_utc) == pytest.approx(0.0000, abs=1e-9)
    assert tariff_zero_bonus.sell_price(-0.10, slot_start_utc=noon_utc) == pytest.approx(-0.1000, abs=1e-9)
    assert tariff_zero_bonus.sell_price(-0.10, slot_start_utc=night_utc) == pytest.approx(-0.1000, abs=1e-9)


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
    # Slot 0 is 00:00 CET (night): Zonnebonus inactive -> bare spot (0.10)
    assert slots[0].sell_eur_kwh == pytest.approx(0.10, abs=1e-9)
    # Slot 48 is 12:00 CET (daylight): Zonnebonus active -> (spot + 0.02) * 1.10
    assert slots[48].sell_eur_kwh == pytest.approx((slots[48].spot_eur_kwh + 0.02) * 1.10, abs=1e-9)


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


def test_config_validation_and_env_overrides(tmp_path, monkeypatch) -> None:
    """BatteryConfig.round_power_w, CalibrationConfig bounds, FileNotFoundError, env revalidation, and P1_DONGLE_WS_URL."""
    from pydantic import ValidationError

    from venuspilot.core.config import (
        BatteryConfig,
        CalibrationConfig,
        load_settings,
    )

    # 1. BatteryConfig.round_power_w NEVER exceeds limit_w after step rounding!
    batt = BatteryConfig(power_step_w=50)
    assert batt.round_power_w(830, 820) == 800
    assert batt.round_power_w(840, 840) == 800
    assert batt.round_power_w(800, 800) == 800

    # 2. CalibrationConfig bounds validation
    with pytest.raises(ValidationError, match="rte_min"):
        CalibrationConfig(rte_min=0.40)
    with pytest.raises(ValidationError, match="rte_default"):
        CalibrationConfig(rte_min=0.74, rte_default=0.90, rte_max=0.86)
    with pytest.raises(ValidationError, match="pv_factor_default"):
        CalibrationConfig(pv_factor_min=0.50, pv_factor_default=1.50, pv_factor_max=1.30)

    # 3. load_settings raises FileNotFoundError on explicit missing path or CONFIG_PATH
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "does_not_exist.yaml")
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "env_missing.yaml"))
    with pytest.raises(FileNotFoundError):
        load_settings()

    # 4. P1_DONGLE_WS_URL takes precedence over legacy HOMEY_DONGLE_WS_URL fallback
    cfg_file = tmp_path / "ok.yaml"
    cfg_file.write_text("log_level: INFO\n", encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("HOMEY_DONGLE_WS_URL", "ws://192.168.1.60/ws")
    assert load_settings().p1_bridge.dongle_ws_url == "ws://192.168.1.60/ws"
    monkeypatch.setenv("P1_DONGLE_WS_URL", "ws://192.168.1.171/ws")
    assert load_settings().p1_bridge.dongle_ws_url == "ws://192.168.1.171/ws"

    # 5. load_settings revalidates env overrides (MARSTEK_PORT=99999 MUST fail!)
    monkeypatch.setenv("MARSTEK_PORT", "99999")
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.asyncio
async def test_energyzero_after_1300_fetches_two_days_and_merges_192_quarters() -> None:
    """PR 3: After 13:00 local, EnergyZero does 2 GET calls (today + tomorrow) and merges 192 quarters."""
    today_start = datetime(2026, 12, 23, 23, 0, tzinfo=timezone.utc)      # 2026-12-24 00:00 CET
    tomorrow_start = datetime(2026, 12, 24, 23, 0, tzinfo=timezone.utc)   # 2026-12-25 00:00 CET
    now_utc = datetime(2026, 12, 24, 13, 10, tzinfo=timezone.utc)         # 14:10 CET (> 13:00)

    with respx.mock as mock:
        route = mock.get(ENERGYZERO_PUBLIC_URL).mock(
            side_effect=[
                httpx.Response(200, json=_build_quarter_payload(today_start, 96)),
                httpx.Response(200, json=_build_quarter_payload(tomorrow_start, 96)),
            ]
        )
        slots, tomorrow_ok = await fetch_epex_prices(
            TariffConfig(), now_utc=now_utc, tz_name="Europe/Amsterdam", include_past_today=True
        )

    assert route.call_count == 2
    assert tomorrow_ok is True
    assert len(slots) == 192


@pytest.mark.asyncio
async def test_energyzero_before_1300_makes_strictly_one_get_call() -> None:
    """PR 3: Before 13:00 local, EnergyZero makes strictly 1 GET call (does not probe tomorrow early)."""
    today_start = datetime(2026, 12, 23, 23, 0, tzinfo=timezone.utc)
    now_utc = datetime(2026, 12, 24, 11, 55, tzinfo=timezone.utc)  # 12:55 CET (< 13:00)

    with respx.mock as mock:
        route = mock.get(ENERGYZERO_PUBLIC_URL).mock(
            return_value=httpx.Response(200, json=_build_quarter_payload(today_start, 96))
        )
        slots, tomorrow_ok = await fetch_epex_prices(
            TariffConfig(), now_utc=now_utc, tz_name="Europe/Amsterdam", include_past_today=True
        )

    assert route.call_count == 1
    assert tomorrow_ok is False
    assert len(slots) == 96


@pytest.mark.asyncio
async def test_energyzero_after_1300_tomorrow_404_keeps_today_without_legacy_fallback() -> None:
    """PR 3: If tomorrow returns HTTP 404 after 13:00, keep today's 96 quarters without legacy hourly fallback."""
    today_start = datetime(2026, 12, 23, 23, 0, tzinfo=timezone.utc)
    now_utc = datetime(2026, 12, 24, 12, 15, tzinfo=timezone.utc)  # 13:15 CET (> 13:00)

    with respx.mock as mock:
        pub_route = mock.get(ENERGYZERO_PUBLIC_URL).mock(
            side_effect=[
                httpx.Response(200, json=_build_quarter_payload(today_start, 96)),
                httpx.Response(404),
            ]
        )
        legacy_route = mock.get(ENERGYZERO_LEGACY_URL).mock(return_value=httpx.Response(200, json={"Prices": []}))
        slots, tomorrow_ok = await fetch_epex_prices(
            TariffConfig(), now_utc=now_utc, tz_name="Europe/Amsterdam", include_past_today=True
        )

    assert pub_route.call_count == 2
    assert legacy_route.call_count == 0
    assert tomorrow_ok is False
    assert len(slots) == 96


@pytest.mark.asyncio
async def test_open_meteo_dni_dhi_virtual_planes_and_write_once_da_forecast(tmp_path) -> None:
    """4: Open-Meteo captures DNI/DHI, virtual 4-plane geometry is physically sound, and pv_forecast_da_w is write-once."""
    from venuspilot.adapters.solar.open_meteo.provider import compute_virtual_plane_irradiances
    from venuspilot.core.storage import Storage

    # 1. Virtual 4-plane irradiance geometry (June 21, NL 52.1N 5.1E)
    g_e_morn, g_s_morn, g_w_morn, g_f_morn = compute_virtual_plane_irradiances(
        datetime(2027, 6, 21, 6, 30, tzinfo=timezone.utc), dni_w_m2=700.0, dhi_w_m2=100.0
    )
    assert g_e_morn > g_w_morn  # Morning sun hits East much stronger than West

    g_e_noon, g_s_noon, g_w_noon, g_f_noon = compute_virtual_plane_irradiances(
        datetime(2027, 6, 21, 11, 30, tzinfo=timezone.utc), dni_w_m2=800.0, dhi_w_m2=120.0
    )
    assert g_s_noon > g_e_noon and g_s_noon > g_w_noon  # Solar noon hits South strongest

    g_e_aft, g_s_aft, g_w_aft, g_f_aft = compute_virtual_plane_irradiances(
        datetime(2027, 6, 21, 16, 30, tzinfo=timezone.utc), dni_w_m2=700.0, dhi_w_m2=100.0
    )
    assert g_w_aft > g_e_aft  # Afternoon sun hits West much stronger than East

    # 2. Open-Meteo fetch parses DNI/DHI alongside GTI
    payload = {
        "minutely_15": {
            "time": ["2027-06-21T11:15", "2027-06-21T11:30"],
            "global_tilted_irradiance": [600.0, 650.0],
            "direct_normal_irradiance": [720.0, 760.0],
            "diffuse_radiation": [110.0, 105.0],
        }
    }
    with respx.mock as mock:
        mock.get(OPEN_METEO_URL).mock(return_value=httpx.Response(200, json=payload))
        fc = await fetch_pv_forecast(LocationConfig(), [PvPlaneConfig(kwp=4.0)])

    ts0 = datetime(2027, 6, 21, 11, 0, tzinfo=timezone.utc)
    assert fc[ts0].raw_w == pytest.approx(2400.0, abs=0.1)
    assert fc[ts0].dni_w_m2 == pytest.approx(720.0, abs=0.1)
    assert fc[ts0].dhi_w_m2 == pytest.approx(110.0, abs=0.1)

    # 3. Write-once `pv_forecast_da_w` in SQLite (later intra-day updates must NOT overwrite it!)
    storage = Storage(tmp_path / "da.db")
    try:
        storage.freeze_day_ahead_pv_forecast(
            fc,
            start_utc=datetime(2027, 6, 21, 0, 0, tzinfo=timezone.utc),
            end_utc=datetime(2027, 6, 22, 0, 0, tzinfo=timezone.utc),
        )
        # Intra-day update with changed forecast (1800 W) updates pv_forecast_raw_w, keeps pv_forecast_da_w frozen at 2400 W!
        storage.upsert_telemetry_15m(ts0, pv_forecast_raw_w=1800.0, pv_forecast_da_w=1800.0, dni_w_m2=500.0, dhi_w_m2=150.0)
        rows = storage.get_telemetry_range(ts0, ts0 + timedelta(minutes=15))
        assert len(rows) == 1
        assert rows[0]["pv_forecast_da_w"] == pytest.approx(2400.0, abs=0.1)
        assert rows[0]["pv_forecast_raw_w"] == pytest.approx(1800.0, abs=0.1)
        assert rows[0]["dni_w_m2"] == pytest.approx(500.0, abs=0.1)
        assert rows[0]["dhi_w_m2"] == pytest.approx(150.0, abs=0.1)

        # Cached PV forecast round-trip preserves DNI/DHI
        storage.save_cached_pv_forecast(fc)
        loaded = storage.load_cached_pv_forecast()
        assert loaded[ts0].dni_w_m2 == pytest.approx(720.0, abs=0.1)
        assert loaded[ts0].dhi_w_m2 == pytest.approx(110.0, abs=0.1)
    finally:
        storage.close()
