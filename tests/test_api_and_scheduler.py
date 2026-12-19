"""Tests for FastAPI endpoints, EV debounce logic, /schedule widget, and Homey Local API client."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from venuspilot.api import create_app
from venuspilot.config import HomeyConfig, Settings
from venuspilot.homey import HomeyClient
from venuspilot.modbus import MarstekModbusDriver
from venuspilot.models import BatteryMode, PriceSlot
from venuspilot.scheduler import VenusPilotEngine
from venuspilot.storage import Storage


def _seed_engine(settings: Settings) -> VenusPilotEngine:
    storage = Storage(":memory:")
    driver = MarstekModbusDriver(settings.modbus, settings.battery)
    engine = VenusPilotEngine(settings, storage=storage, modbus=driver)
    # Seed peak-first prices so normal mode is ONTLADEN (and EV flips it to EV-PAUZE)
    now_q = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now_q = now_q.replace(minute=(now_q.minute // 15) * 15)
    engine._price_slots = [
        PriceSlot(
            start_utc=now_q + timedelta(minutes=15 * i),
            end_utc=now_q + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.35 if i < 8 else 0.05,
            buy_eur_kwh=settings.tariff.buy_price(0.35 if i < 8 else 0.05),
            sell_eur_kwh=settings.tariff.sell_price(0.35 if i < 8 else 0.05),
        )
        for i in range(16)
    ]
    engine._prices_fetched_at = datetime.now(timezone.utc)
    engine._pv_fetched_at = datetime.now(timezone.utc)
    engine._tomorrow_available = True
    return engine


@pytest.mark.asyncio
async def test_ev_debounce_blocks_immediately_and_delays_release() -> None:
    settings = Settings()
    settings.modbus.dry_run = True
    settings.planner.ev_release_debounce_s = 1  # Fast 1s debounce for unit test

    engine = _seed_engine(settings)
    try:
        # Initial plan without EV -> ONTLADEN
        await engine.replan_and_apply()
        assert engine.active_mode == BatteryMode.ONTLADEN

        # charging=True -> immediate EV-PAUZE (<1s)
        res_on = await engine.handle_ev_event(charging=True, power_w=7400)
        assert res_on["ev_charging"] is True
        assert engine.active_mode == BatteryMode.EV_PAUZE

        # charging=False -> debounce pending, stays in EV-PAUZE initially
        res_off = await engine.handle_ev_event(charging=False)
        assert res_off["debounce_pending"] is True
        assert engine.ev_charging is True
        assert engine.active_mode == BatteryMode.EV_PAUZE

        # If charging=True arrives again before debounce completes, release is cancelled
        await asyncio.sleep(0.3)
        await engine.handle_ev_event(charging=True, power_w=7400)
        await asyncio.sleep(0.9)
        assert engine.ev_charging is True
        assert engine.active_mode == BatteryMode.EV_PAUZE

        # Now stop and let full debounce expire -> releases back to ONTLADEN
        await engine.handle_ev_event(charging=False)
        await asyncio.sleep(1.25)
        assert engine.ev_charging is False
        assert engine.active_mode == BatteryMode.ONTLADEN
    finally:
        await engine.stop()


def test_api_endpoints_auth_and_schedule_widget() -> None:
    settings = Settings()
    settings.modbus.dry_run = True
    settings.api.webhook_secret = "supersecret"
    settings.planner.ev_release_debounce_s = 45

    engine = _seed_engine(settings)
    app = create_app(engine, manage_lifecycle=False)
    client = TestClient(app)

    assert client.get("/health").status_code == 200
    assert client.get("/api/status").json()["dry_run"] is True
    assert client.get("/api/schedule").status_code == 200

    widget = client.get("/schedule")
    assert widget.status_code == 200
    assert "VenusPilot" in widget.text
    assert "/api/schedule" in widget.text

    # Mutating endpoint rejects missing/wrong secret
    assert client.post("/api/ev", json={"charging": True}).status_code == 401
    resp = client.post(
        "/api/ev",
        headers={"X-API-Key": "supersecret"},
        json={"charging": True, "power_w": 7400},
    )
    assert resp.status_code == 200
    assert resp.json()["ev_charging"] is True
    assert resp.json()["active_mode"] == "EV-PAUZE"

    engine.storage.close()


@pytest.mark.asyncio
async def test_homey_local_api_pushes_7_avd_fields_and_dedupes_alerts() -> None:
    cfg = HomeyConfig(
        base_url="http://192.168.1.10",
        api_key="homey-bearer-token",
        avd_device_id="avd-uuid-1",
        alert_webhook_event="venuspilot_alert",
        alert_cooldown_s=1800,
    )
    with respx.mock:
        put_route = respx.put(
            url__startswith="http://192.168.1.10/api/manager/devices/device/avd-uuid-1/capability/"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))
        alert_route = respx.get(
            "http://192.168.1.10/api/manager/logic/webhook/venuspilot_alert"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))

        client = HomeyClient(cfg)
        ok = await client.push_avd_state(
            soc_pct=65.4,
            power_w=-420,
            mode_label="SHADOW: ONTLADEN",
            base_load_w=400.0,
            pv_factor=0.85,
            rte_pct=80.0,
            savings_today_eur=1.37,
        )
        assert ok is True
        assert put_route.call_count == 7
        assert put_route.calls[0].request.headers["Authorization"] == "Bearer homey-bearer-token"

        t0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        assert await client.send_alert("modbus_outage", "Down", now_utc=t0) is True
        # Second alert within cooldown is suppressed
        assert await client.send_alert("modbus_outage", "Still down", now_utc=t0 + timedelta(minutes=5)) is False
        # Recovery bypasses cooldown
        assert await client.send_alert("modbus_outage", "Back up", bypass_cooldown=True, now_utc=t0 + timedelta(minutes=6)) is True
        assert alert_route.call_count == 2


@pytest.mark.asyncio
async def test_horizon_jump_logs_before_and_after_snapshot(caplog, monkeypatch) -> None:
    settings = Settings()
    settings.modbus.dry_run = True
    engine = _seed_engine(settings)

    async def _noop_refresh(*, force: bool = False) -> None:
        return None

    monkeypatch.setattr(engine, "_refresh_external_forecasts", _noop_refresh)
    try:
        # 1. Initial plan before 13:05 CET (tomorrow_available=False, shorter horizon)
        engine._tomorrow_available = False
        await engine.replan_and_apply()

        # 2. Tomorrow's prices arrive -> horizon jumps and tomorrow_available flips True
        now_q = engine._price_slots[0].start_utc
        engine._price_slots = [
            PriceSlot(
                start_utc=now_q + timedelta(minutes=15 * i),
                end_utc=now_q + timedelta(minutes=15 * (i + 1)),
                spot_eur_kwh=0.10 if i < 40 else 0.35,
                buy_eur_kwh=settings.tariff.buy_price(0.10 if i < 40 else 0.35),
                sell_eur_kwh=settings.tariff.sell_price(0.10 if i < 40 else 0.35),
            )
            for i in range(112)
        ]
        engine._tomorrow_available = True

        with caplog.at_level("INFO", logger="venuspilot.scheduler"):
            await engine.replan_and_apply()

        jump_logs = [r.message for r in caplog.records if "HORIZON-SPRONG SNAPSHOT" in r.message]
        assert len(jump_logs) == 1
        assert "VOOR: horizon=16q" in jump_logs[0]
        assert "NA:   horizon=112q" in jump_logs[0]
        assert "v_end=" in jump_logs[0]
    finally:
        await engine.stop()
