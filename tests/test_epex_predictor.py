"""Tests for b3nn0/EpexPredictor forecast-tail integration, full 7-day LP horizon, and uncertainty damping."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest
import respx

from venuspilot.adapters.prices.epex_predictor.provider import (
    ForecastTailPriceProvider,
    parse_epex_predictor_response,
)
from venuspilot.adapters.registry import create_price_provider
from venuspilot.core.config import (
    BatteryConfig,
    CalibrationConfig,
    PlannerConfig,
    PriceForecastConfig,
    Settings,
    TariffConfig,
)
from venuspilot.core.models import BatteryMode, CalibrationSnapshot, PriceSlot
from venuspilot.core.planner import build_plan
from venuspilot.core.storage import Storage


def _make_slots(
    start_utc: datetime,
    spots: list[float],
    *,
    tariff: TariffConfig | None = None,
    is_predicted: bool = False,
) -> list[PriceSlot]:
    t = tariff or TariffConfig()
    out: list[PriceSlot] = []
    for i, sp in enumerate(spots):
        st = start_utc + timedelta(minutes=15 * i)
        out.append(
            PriceSlot(
                start_utc=st,
                end_utc=st + timedelta(minutes=15),
                spot_eur_kwh=sp,
                buy_eur_kwh=t.buy_price(sp),
                sell_eur_kwh=t.sell_price(sp, slot_start_utc=st),
                is_predicted=is_predicted,
            )
        )
    return out


class _StubPrimaryPriceProvider:
    def __init__(self, slots: list[PriceSlot], tomorrow_ok: bool) -> None:
        self._slots = slots
        self._tomorrow_ok = tomorrow_ok

    async def fetch_prices(
        self,
        *,
        now_utc: datetime | None = None,
        include_past_today: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[PriceSlot], bool]:
        return list(self._slots), self._tomorrow_ok


def test_parse_epex_predictor_response_eur_and_ct_and_known_until() -> None:
    tariff = TariffConfig()
    payload = {
        "knownUntil": "2027-01-15T23:45:00+01:00",
        "prices": [
            {"startsAt": "2027-01-15T23:30:00+01:00", "total": 0.0800},
            {"startsAt": "2027-01-15T23:45:00+01:00", "total": 0.0750},
            {"startsAt": "2027-01-16T00:00:00+01:00", "total": -0.0200},
            {"startsAt": "2027-01-16T00:07:00+01:00", "total": 0.0500},  # skewed -> dropped
            {"startsAt": "2027-01-16T00:15:00+01:00", "total": float("nan")},  # non-finite -> dropped
        ],
    }
    slots, known_until = parse_epex_predictor_response(payload, tariff, unit="EUR_PER_KWH")
    assert known_until == datetime(2027, 1, 15, 22, 45, tzinfo=timezone.utc)
    assert len(slots) == 3
    assert slots[0].is_predicted is False
    assert slots[1].is_predicted is False
    assert slots[2].is_predicted is True
    assert slots[2].spot_eur_kwh == pytest.approx(-0.02)
    assert slots[2].sell_eur_kwh < 0.0  # negative export preserved

    # CT_PER_KWH divides by 100
    ct_payload = {
        "prices": [{"startsAt": "2027-01-16T00:00:00+01:00", "total": 12.5}],
    }
    ct_slots, _ = parse_epex_predictor_response(ct_payload, tariff, unit="CT_PER_KWH")
    assert len(ct_slots) == 1
    assert ct_slots[0].spot_eur_kwh == pytest.approx(0.125)
    assert ct_slots[0].is_predicted is True


@pytest.mark.asyncio
async def test_forecast_tail_provider_official_wins_and_fallback_on_error() -> None:
    tariff = TariffConfig()
    start = datetime(2027, 1, 15, 8, 0, tzinfo=timezone.utc)
    official = _make_slots(start, [0.10, 0.11, 0.12, 0.13], tariff=tariff, is_predicted=False)
    primary = _StubPrimaryPriceProvider(official, tomorrow_ok=False)
    fc_cfg = PriceForecastConfig(enabled=True, url="http://epexpredictor", region="NL", hours=72)
    provider = ForecastTailPriceProvider(primary, fc_cfg, tariff)

    with respx.mock:
        respx.get("http://epexpredictor/prices").mock(
            return_value=httpx.Response(
                200,
                json={
                    "knownUntil": (start + timedelta(minutes=45)).isoformat(),
                    "prices": [
                        # Overlapping official slot with a DIFFERENT value — official MUST win
                        {"startsAt": (start + timedelta(minutes=30)).isoformat(), "total": 0.99},
                        {"startsAt": (start + timedelta(minutes=45)).isoformat(), "total": 0.88},
                        # Strictly after last official slot — appended as predicted
                        {"startsAt": (start + timedelta(minutes=60)).isoformat(), "total": 0.05},
                        {"startsAt": (start + timedelta(minutes=75)).isoformat(), "total": 0.04},
                    ],
                },
            )
        )
        merged, tomorrow_ok = await provider.fetch_prices(now_utc=start)

    assert tomorrow_ok is False  # Strictly reflects official Day-Ahead status!
    assert len(merged) == 6
    assert [s.is_predicted for s in merged] == [False, False, False, False, True, True]
    assert merged[2].spot_eur_kwh == pytest.approx(0.12)
    assert merged[3].spot_eur_kwh == pytest.approx(0.13)
    assert merged[4].spot_eur_kwh == pytest.approx(0.05)

    # Graceful fallback when EpexPredictor is down (503)
    with respx.mock:
        respx.get("http://epexpredictor/prices").mock(return_value=httpx.Response(503))
        fallback_slots, fb_tmrw = await provider.fetch_prices(now_utc=start)

    assert fb_tmrw is False
    assert len(fallback_slots) == 4
    assert all(not s.is_predicted for s in fallback_slots)


def test_registry_wraps_primary_provider_when_forecast_enabled() -> None:
    s_off = Settings()
    p_off = create_price_provider(s_off)
    assert not isinstance(p_off, ForecastTailPriceProvider)

    s_on = Settings(prices={"type": "energyzero_nl", "forecast": {"enabled": True}})
    p_on = create_price_provider(s_on)
    assert isinstance(p_on, ForecastTailPriceProvider)


def test_storage_round_trips_is_predicted_and_legacy_4_tuple(tmp_path) -> None:
    db = Storage(str(tmp_path / "test.db"))
    try:
        start = datetime(2027, 1, 15, 10, 0, tzinfo=timezone.utc)
        slots = [
            *_make_slots(start, [0.10, 0.11], is_predicted=False),
            *_make_slots(start + timedelta(minutes=30), [0.08, 0.09], is_predicted=True),
        ]
        db.save_cached_price_slots(slots, now_utc=start)
        loaded = db.load_cached_price_slots()
        assert len(loaded) == 4
        assert [s.is_predicted for s in loaded] == [False, False, True, True]

        # Legacy 4-element format loads cleanly with is_predicted=False
        legacy = [[start.isoformat(), 0.10, 0.25, 0.10]]
        db.set_state("cached_price_slots_json", value_text=json.dumps(legacy), now_utc=start)
        legacy_loaded = db.load_cached_price_slots()
        assert len(legacy_loaded) == 1
        assert legacy_loaded[0].is_predicted is False
    finally:
        db.close()


def test_planner_full_7_day_range_uncertainty_and_soft_balance_window() -> None:
    tariff = TariffConfig()
    batt = BatteryConfig(usable_capacity_kwh=4.7, max_charge_w=2500, max_discharge_w=1200)
    cal = CalibrationSnapshot(base_load_w=450.0, pv_factor=0.85, measured_rte=0.80)
    start = datetime(2027, 1, 15, 0, 0, tzinfo=timezone.utc)

    # Build 7 full days (672 quarters): day 0 official, days 1..6 predicted
    official_spots = [0.08 if (h < 6) else (0.18 if 17 <= h < 21 else 0.12) for q in range(96) for h in [q // 4]]
    pred_spots = []
    for day in range(1, 7):
        for q in range(96):
            h = q // 4
            if day == 1 and 7 <= h < 11:
                pred_spots.append(0.35)  # Strong Dunkelflaute peak tomorrow morning
            elif h < 5:
                pred_spots.append(0.06)
            elif 17 <= h < 21:
                pred_spots.append(0.22)
            else:
                pred_spots.append(0.11)

    all_slots = _make_slots(start, official_spots, tariff=tariff, is_predicted=False) + _make_slots(
        start + timedelta(days=1), pred_spots, tariff=tariff, is_predicted=True
    )
    assert len(all_slots) == 672

    plan = build_plan(
        price_slots=all_slots,
        pv_forecast={},
        current_soc_pct=20.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(horizon_quarters=672),
        calibration_cfg=CalibrationConfig(),
        tariff_cfg=tariff,
        tomorrow_available=False,
        forecast_uncertainty_eur_kwh=0.015,
        now_utc=start,
    )
    assert plan.horizon_quarters == 672
    assert plan.predicted_quarters == 576
    assert plan.slots[0].is_predicted is False
    assert plan.slots[96].is_predicted is True
    assert plan.to_dict()["predicted_quarters"] == 576
    assert plan.to_dict()["slots"][96]["is_predicted"] is True

    # Soft balance on a 7-day horizon must NOT procrastinate past today + tomorrow (first 192q)
    bal_plan = build_plan(
        price_slots=all_slots,
        pv_forecast={},
        current_soc_pct=40.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(horizon_quarters=672),
        calibration_cfg=CalibrationConfig(),
        tariff_cfg=tariff,
        balancing_soft=True,
        tomorrow_available=False,
        forecast_uncertainty_eur_kwh=0.015,
        now_utc=start,
    )
    assert bal_plan.balancing_active is True
    first_full = next(i for i, s in enumerate(bal_plan.slots) if s.expected_soc_pct >= 99.0)
    assert first_full < 192


def test_planner_uncertainty_damps_small_predicted_noise_but_keeps_large_dunkelflaute() -> None:
    tariff = TariffConfig()
    batt = BatteryConfig(usable_capacity_kwh=4.7, max_charge_w=1500, max_discharge_w=1200, degradation_eur_per_kwh=0.02)
    cal = CalibrationSnapshot(base_load_w=500.0, pv_factor=0.85, measured_rte=0.80)
    start = datetime(2027, 1, 15, 8, 0, tzinfo=timezone.utc)

    # Marginal predicted spread: buy(0.05) = 0.187, buy(0.125) = 0.27775
    # Break-even without unc: (0.187 + 0.01)/0.80 + 0.02 ≈ 0.2663 (profitable)
    # Break-even with 0.025 unc: ≈ 0.2913 (unprofitable -> damped!)
    noisy_slots = _make_slots(start, [0.05] * 12, tariff=tariff, is_predicted=False) + _make_slots(
        start + timedelta(hours=3), [0.125] * 12, tariff=tariff, is_predicted=True
    )
    plan_no_unc = build_plan(
        price_slots=noisy_slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(horizon_quarters=96, min_arbitrage_margin_eur=0.01),
        tariff_cfg=tariff,
        forecast_uncertainty_eur_kwh=0.0,
        now_utc=start,
    )
    plan_with_unc = build_plan(
        price_slots=noisy_slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(horizon_quarters=96, min_arbitrage_margin_eur=0.01),
        tariff_cfg=tariff,
        forecast_uncertainty_eur_kwh=0.025,
        now_utc=start,
    )
    chg_no_unc = sum(s.charge_grid_kwh for s in plan_no_unc.slots[:12])
    chg_with_unc = sum(s.charge_grid_kwh for s in plan_with_unc.slots[:12])
    assert chg_no_unc > 0.5
    assert chg_with_unc == pytest.approx(0.0, abs=1e-6)

    # Large Dunkelflaute peak tomorrow (spot € 0.35 -> buy € 0.55) STILL charges today even with 0.025 unc!
    dunkelflaute_slots = _make_slots(start, [0.05] * 12, tariff=tariff, is_predicted=False) + _make_slots(
        start + timedelta(hours=3), [0.35] * 12, tariff=tariff, is_predicted=True
    )
    plan_df = build_plan(
        price_slots=dunkelflaute_slots,
        pv_forecast={},
        current_soc_pct=12.0,
        calibration=cal,
        battery_cfg=batt,
        planner_cfg=PlannerConfig(horizon_quarters=96, min_arbitrage_margin_eur=0.01),
        tariff_cfg=tariff,
        forecast_uncertainty_eur_kwh=0.025,
        now_utc=start,
    )
    assert any(s.mode == BatteryMode.CHARGE for s in plan_df.slots[:12])
