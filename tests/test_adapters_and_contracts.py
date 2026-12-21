"""Contract & integration tests for VenusPilot's modular Core + Adapters architecture."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from contracts.battery_contract import BatteryDriverContractTests
from contracts.meter_contract import MeterProviderContractTests
from contracts.price_contract import PriceProviderContractTests
from contracts.smarthome_contract import SmartHomeAdapterContractTests
from contracts.solar_contract import SolarProviderContractTests
from test_modbus import _FakeModbusClient
from venuspilot.adapters.batteries.base import BatteryCapabilities
from venuspilot.adapters.batteries.marstek_venus_e3.driver import MarstekModbusDriver
from venuspilot.adapters.batteries.simulator.driver import SimulatedBatteryDriver
from venuspilot.adapters.meters.p1_bridge_http.provider import P1BridgeHttpMeterProvider
from venuspilot.adapters.prices.energyzero_nl.provider import (
    ENERGYZERO_PUBLIC_URL,
    EnergyZeroNlPriceProvider,
)
from venuspilot.adapters.prices.tariffs import FixedTariff, NlDynamic2027Tariff, PassthroughTariff, build_tariff_model
from venuspilot.adapters.registry import (
    create_battery_driver,
    create_meter_provider,
    create_price_provider,
    create_smarthome_adapter,
    create_solar_provider,
    list_adapters,
)
from venuspilot.adapters.smarthome.homey.adapter import HomeySmartHomeAdapter
from venuspilot.adapters.smarthome.none.adapter import NullSmartHomeAdapter
from venuspilot.adapters.solar.none.provider import NullSolarProvider
from venuspilot.adapters.solar.open_meteo.provider import OPEN_METEO_URL, OpenMeteoSolarProvider
from venuspilot.core.config import (
    BatteryConfig,
    HomeyConfig,
    LocationConfig,
    ModbusConfig,
    PvPlaneConfig,
    Settings,
    TariffConfig,
    load_settings,
)
from venuspilot.core.models import BatteryMode, PriceSlot
from venuspilot.core.scheduler import VenusPilotEngine
from venuspilot.core.storage import Storage


class TestMarstekBatteryContract(BatteryDriverContractTests):
    def make_driver(self, *, dry_run: bool) -> MarstekModbusDriver:
        fake = _FakeModbusClient()
        return MarstekModbusDriver(
            ModbusConfig(dry_run=dry_run, readback_delay_s=0.0, inter_request_delay_ms=0),
            BatteryConfig(),
            client=fake,
        )


class TestSimulatorBatteryContract(BatteryDriverContractTests):
    def make_driver(self, *, dry_run: bool) -> SimulatedBatteryDriver:
        return SimulatedBatteryDriver(BatteryConfig(), initial_soc_pct=55.0, dry_run=dry_run)


class TestEnergyZeroPriceContract(PriceProviderContractTests):
    async def fetch_sample_prices(self):
        provider = EnergyZeroNlPriceProvider(TariffConfig())
        t0 = datetime(2027, 6, 15, 0, 0, tzinfo=timezone.utc)
        base_entries = [
            {
                "start": (t0 + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end": (t0 + timedelta(minutes=15 * (i + 1))).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "price": {"value": -0.05 if 44 <= i < 56 else 0.12},
            }
            for i in range(96)
        ]
        with respx.mock(assert_all_called=True) as mock:
            mock.get(ENERGYZERO_PUBLIC_URL).mock(
                return_value=httpx.Response(
                    200,
                    json={"interval": "RESPONSE_INTERVAL_QUARTER", "base": base_entries},
                )
            )
            async with httpx.AsyncClient() as http:
                slots, tomorrow_ok = await provider.fetch_prices(
                    now_utc=t0,
                    include_past_today=True,
                    client=http,
                )
        # Negative export price must stay negative (never clamped to 0!)
        assert any(s.sell_eur_kwh < 0.0 for s in slots)
        return provider, slots, tomorrow_ok


class TestOpenMeteoSolarContract(SolarProviderContractTests):
    async def fetch_sample_forecast(self):
        provider = OpenMeteoSolarProvider(LocationConfig(), [PvPlaneConfig(kwp=4.0)])
        with respx.mock(assert_all_called=True) as mock:
            mock.get(OPEN_METEO_URL).mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "minutely_15": {
                            "time": ["2027-06-15T12:00", "2027-06-15T12:15"],
                            "global_tilted_irradiance": [650.0, None],
                        }
                    },
                )
            )
            async with httpx.AsyncClient() as http:
                fc = await provider.fetch_forecast(client=http)
        assert len(fc) == 2
        return provider, fc


class TestNullSolarContract(SolarProviderContractTests):
    async def fetch_sample_forecast(self):
        provider = NullSolarProvider()
        fc = await provider.fetch_forecast()
        assert fc == {}
        return provider, fc


class TestP1BridgeHttpMeterContract(MeterProviderContractTests):
    async def read_sample_meter(self):
        url = "http://p1-bridge.local:8081/api/p1"
        provider = P1BridgeHttpMeterProvider(url=url)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(url).mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "power_w": -420.5,
                        "import_w": 0.0,
                        "export_w": 420.5,
                        "import_t1_kwh": 100.0,
                        "import_t2_kwh": 200.0,
                        "export_t1_kwh": 50.0,
                        "export_t2_kwh": 75.0,
                        "updated_at": "2027-06-15T12:00:00Z",
                        "age_s": 0.8,
                        "stale": False,
                    },
                )
            )
            async with httpx.AsyncClient() as http:
                reading = await provider.read(client=http)
        assert reading.stale is False
        assert reading.power_w == pytest.approx(-420.5)
        return provider, reading


class TestHomeySmartHomeContract(SmartHomeAdapterContractTests):
    def make_adapter(self) -> HomeySmartHomeAdapter:
        # Unconfigured Homey adapter must safely no-op without raising
        return HomeySmartHomeAdapter(HomeyConfig())


class TestNullSmartHomeContract(SmartHomeAdapterContractTests):
    def make_adapter(self) -> NullSmartHomeAdapter:
        return NullSmartHomeAdapter()


def test_registry_lists_all_builtin_adapters_and_rejects_unknown() -> None:
    grouped = list_adapters()
    assert {m.name for m in grouped["battery"]} >= {"marstek_venus_e3", "simulator"}
    assert {m.name for m in grouped["price"]} >= {"energyzero_nl"}
    assert {m.name for m in grouped["solar"]} >= {"open_meteo", "none"}
    assert {m.name for m in grouped["meter"]} >= {"p1_bridge_http"}
    assert {m.name for m in grouped["p1_source"]} >= {"homey_dongle_ws"}
    assert {m.name for m in grouped["smarthome"]} >= {"homey", "none"}

    s = Settings.model_validate(
        {
            "battery": {"type": "simulator"},
            "prices": {"type": "energyzero_nl"},
            "solar": {"type": "none"},
            "meter": {"type": "p1_bridge_http"},
            "smarthome": {"type": "none"},
        }
    )
    assert isinstance(create_battery_driver(s), SimulatedBatteryDriver)
    assert isinstance(create_price_provider(s), EnergyZeroNlPriceProvider)
    assert isinstance(create_solar_provider(s), NullSolarProvider)
    assert isinstance(create_meter_provider(s), P1BridgeHttpMeterProvider)
    assert isinstance(create_smarthome_adapter(s), NullSmartHomeAdapter)

    s_bad = Settings.model_validate({"battery": {"type": "nonexistent_battery"}})
    with pytest.raises(KeyError, match="Unknown battery adapter"):
        create_battery_driver(s_bad)


def test_config_supports_both_modular_schema_and_legacy_v01_backwards_compatibility(tmp_path) -> None:
    # 1. New modular config.yaml.example loads cleanly
    modular = load_settings("config/config.yaml.example")
    assert modular.battery.type == "marstek_venus_e3"
    assert modular.modbus.host == "192.168.1.50"
    assert modular.prices.type == "energyzero_nl"
    assert modular.solar.type == "open_meteo"
    assert modular.meter.type == "p1_bridge_http"
    assert modular.smarthome.type == "homey"

    # 2. Legacy v0.1 flat config.yaml remains 100% compatible
    legacy_file = tmp_path / "legacy.yaml"
    legacy_file.write_text(
        """
pv_planes:
  - name: east
    kwp: 3.2
    tilt: 30
    azimuth: -90
tariff:
  vat_rate: 0.21
  buy_markup_eur_kwh: 0.025
  energy_tax_eur_kwh: 0.11
  sell_bonus_eur_kwh: 0.015
modbus:
  host: "10.0.0.50"
  dry_run: false
p1_bridge:
  venuspilot_p1_url: "http://custom-p1:8081/api/p1"
homey:
  base_url: "http://10.0.0.10"
""",
        encoding="utf-8",
    )
    legacy = load_settings(legacy_file)
    assert legacy.solar.planes[0].kwp == pytest.approx(3.2)
    assert legacy.prices.tariff.buy_markup_eur_kwh == pytest.approx(0.025)
    assert legacy.modbus.host == "10.0.0.50"
    assert legacy.meter.url == "http://custom-p1:8081/api/p1"
    assert legacy.homey.base_url == "http://10.0.0.10"

    # 3. Tariff model factory
    assert isinstance(build_tariff_model(TariffConfig(type="nl_dynamic_2027")), NlDynamic2027Tariff)
    fixed = build_tariff_model(TariffConfig(type="fixed", fixed_buy_eur_kwh=0.30, fixed_sell_eur_kwh=0.04))
    assert isinstance(fixed, FixedTariff) and fixed.buy_price(0.99) == 0.30 and fixed.sell_price(0.99) == 0.04
    pt = build_tariff_model(TariffConfig(type="passthrough"))
    assert isinstance(pt, PassthroughTariff) and pt.buy_price(0.17) == 0.17


@pytest.mark.asyncio
async def test_engine_honors_battery_capabilities_disabling_export(tmp_path) -> None:
    """A BatteryDriver declaring `supports_export=False` automatically disables EXPORT in the LP."""
    settings = Settings.model_validate(
        {
            "battery": {"type": "simulator"},
            "solar": {"type": "none"},
            "smarthome": {"type": "none"},
            "planner": {"allow_grid_export_arbitrage": True},
            "storage": {"db_path": str(tmp_path / "cap.db")},
        }
    )
    sim_battery = SimulatedBatteryDriver(settings.battery, initial_soc_pct=90.0, dry_run=True)
    sim_battery.capabilities = BatteryCapabilities(supports_export=False)
    engine = VenusPilotEngine(settings, storage=Storage(str(tmp_path / "cap.db")), battery=sim_battery)

    t0 = datetime.now(timezone.utc).replace(minute=(datetime.now(timezone.utc).minute // 15) * 15, second=0, microsecond=0)
    # Huge € 0.65 export spike that WOULD trigger EXPORT if supported, MUST stay DISCHARGE/HOLD when supports_export=False
    slots = [
        PriceSlot(
            start_utc=t0 + timedelta(minutes=15 * i),
            end_utc=t0 + timedelta(minutes=15 * (i + 1)),
            spot_eur_kwh=0.65 if i < 8 else 0.05,
            buy_eur_kwh=0.91 if i < 8 else 0.19,
            sell_eur_kwh=0.67 if i < 8 else 0.07,
        )
        for i in range(96)
    ]
    engine._price_slots = slots
    engine._prices_fetched_at = datetime.now(timezone.utc)
    engine._pv_fetched_at = datetime.now(timezone.utc)
    engine._tomorrow_available = True
    try:
        plan = await engine.replan_and_apply(force_fetch=False)
        assert plan is not None
        assert all(s.mode != BatteryMode.EXPORT for s in plan.slots)
        assert any(s.mode == BatteryMode.DISCHARGE for s in plan.slots[:8])
    finally:
        await engine.stop()
