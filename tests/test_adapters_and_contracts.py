"""Contract & integration tests for VenusPilot's modular Core + Adapters architecture."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from contracts.battery_contract import BatteryDriverContractTests
from contracts.meter_contract import MeterProviderContractTests
from contracts.price_contract import PriceProviderContractTests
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
    create_solar_provider,
    list_adapters,
)
from venuspilot.adapters.solar.none.provider import NullSolarProvider
from venuspilot.adapters.solar.open_meteo.provider import OPEN_METEO_URL, OpenMeteoSolarProvider
from venuspilot.core.config import (
    BatteryConfig,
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


def test_registry_lists_all_builtin_adapters_and_rejects_unknown() -> None:
    grouped = list_adapters()
    assert {m.name for m in grouped["battery"]} >= {"marstek_venus_e3", "simulator"}
    assert {m.name for m in grouped["price"]} >= {"energyzero_nl"}
    assert {m.name for m in grouped["solar"]} >= {"open_meteo", "none"}
    assert {m.name for m in grouped["meter"]} >= {"p1_bridge_http"}
    assert {m.name for m in grouped["p1_source"]} >= {"homey_dongle_ws"}
    assert "smarthome" not in grouped

    s = Settings.model_validate(
        {
            "battery": {"type": "simulator"},
            "prices": {"type": "energyzero_nl"},
            "solar": {"type": "none"},
            "meter": {"type": "p1_bridge_http"},
        }
    )
    assert isinstance(create_battery_driver(s), SimulatedBatteryDriver)
    assert isinstance(create_price_provider(s), EnergyZeroNlPriceProvider)
    assert isinstance(create_solar_provider(s), NullSolarProvider)
    assert isinstance(create_meter_provider(s), P1BridgeHttpMeterProvider)

    s_bad = Settings.model_validate({"battery": {"type": "nonexistent_battery"}})
    with pytest.raises(KeyError, match="Unknown battery adapter"):
        create_battery_driver(s_bad)


def test_config_supports_both_modular_schema_and_legacy_v01_backwards_compatibility(tmp_path) -> None:
    # 1. New modular config.yaml.example loads cleanly
    modular = load_settings("config/config.yaml.example")
    assert modular.battery.type == "marstek_venus_e3"
    assert modular.modbus.host == ""
    assert modular.modbus.soc_register_mode == "gen3_34002"
    assert modular.prices.type == "energyzero_nl"
    assert modular.solar.type == "open_meteo"
    assert modular.meter.type == "p1_bridge_http"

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
""",
        encoding="utf-8",
    )
    legacy = load_settings(legacy_file)
    assert legacy.solar.planes[0].kwp == pytest.approx(3.2)
    assert legacy.prices.tariff.buy_markup_eur_kwh == pytest.approx(0.025)
    assert legacy.modbus.host == "10.0.0.50"
    assert legacy.meter.url == "http://custom-p1:8081/api/p1"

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


@pytest.mark.asyncio
async def test_simulator_full_cycle_in_dry_run_mode() -> None:
    """SimulatedBatteryDriver actively simulates charging, discharging, PV absorption & SoC even in dry_run=True."""
    from venuspilot.core.safety import ModeCommand

    cfg = BatteryConfig(usable_capacity_kwh=4.70, min_soc_pct=12.0, max_soc_pct=100.0, max_charge_w=800, max_discharge_w=800)
    sim = SimulatedBatteryDriver(cfg, initial_soc_pct=50.0, dry_run=True, rte=0.80, idle_loss_w=0.0)
    assert sim.capabilities.is_simulated is True

    # 1. CHARGE in dry_run=True: zero hardware writes, yet SoC rises & stops cleanly at target_soc_pct
    ok, wrote = await sim.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=55, reason="cheap"))
    assert ok is True and wrote is False
    assert sim.consume_write_register_calls() == 0

    t0 = await sim.poll(now_mono=0.0)
    assert t0.ac_power_w == 800
    assert t0.soc_filtered_pct == pytest.approx(50.0, abs=0.1)

    # Advance 15 minutes (900s): 800W * 0.25h * 0.80 = 0.16 kWh -> +3.0% SoC
    t1 = await sim.poll(now_mono=900.0)
    assert t1.soc_filtered_pct > 52.5
    assert t1.total_charge_kwh == pytest.approx(0.20, abs=0.01)

    # Advance another 15 minutes: hits 55% target_soc_pct and stops automatically
    t2 = await sim.poll(now_mono=1800.0)
    assert t2.soc_filtered_pct == pytest.approx(55.0, abs=0.2)
    assert t2.charge_stopped_by_bms is True
    assert t2.force_mode_reg == 0

    # 2. DISCHARGE (self-consumption) against real P1 import (+500 W): discharges -500 W & lowers SoC
    await sim.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE, reason="evening peak"))
    sim.update_grid_context(500.0)
    t3 = await sim.poll(now_mono=2700.0)
    assert t3.ac_power_w == -500
    assert t3.soc_filtered_pct < t2.soc_filtered_pct
    assert t3.total_discharge_kwh > 0.10

    # 3. HOLD blocks discharge on positive import (+500 W), but absorbs PV export (-600 W)
    await sim.apply_mode(ModeCommand(mode=BatteryMode.HOLD, reason="save for peak"))
    sim.update_grid_context(500.0)
    t4 = await sim.poll(now_mono=3600.0)
    assert t4.ac_power_w == 0

    sim.update_grid_context(-600.0)
    t5 = await sim.poll(now_mono=4500.0)
    assert t5.ac_power_w == 600
    assert t5.soc_filtered_pct > t4.soc_filtered_pct

    # 4. EXPORT force-discharges down to target_soc_pct
    await sim.apply_mode(ModeCommand(mode=BatteryMode.EXPORT, discharge_power_w=800, target_soc_pct=50, reason="export spike"))
    t6 = await sim.poll(now_mono=5400.0)
    assert t6.ac_power_w < 0
    assert t6.soc_filtered_pct < t5.soc_filtered_pct


@pytest.mark.asyncio
async def test_simulator_state_persists_across_engine_restarts(tmp_path) -> None:
    """Simulated battery SoC and kWh counters survive container restarts via SQLite."""
    from venuspilot.core.safety import ModeCommand

    db_path = str(tmp_path / "sim_persist.db")
    settings = Settings.model_validate(
        {
            "battery": {"type": "simulator", "driver": {"initial_soc_pct": 40.0, "idle_loss_w": 0.0}},
            "modbus": {"dry_run": True},
            "solar": {"type": "none"},
            "storage": {"db_path": db_path},
        }
    )

    eng1 = VenusPilotEngine(settings)
    await eng1.battery.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=80, reason="test"))
    await eng1.battery.poll(now_mono=0.0)
    tel1 = await eng1.battery.poll(now_mono=900.0)
    assert tel1.soc_filtered_pct > 42.0
    assert tel1.total_charge_kwh > 0.15
    await eng1.stop()

    # Second engine instance on same DB restores exact SoC and counters
    eng2 = VenusPilotEngine(settings)
    try:
        tel2 = await eng2.battery.poll(now_mono=10.0)
        assert tel2.soc_filtered_pct == pytest.approx(tel1.soc_filtered_pct, abs=0.2)
        assert tel2.total_charge_kwh == pytest.approx(tel1.total_charge_kwh, abs=0.01)
    finally:
        await eng2.stop()


@pytest.mark.asyncio
async def test_simulator_digital_twin_grid_math_in_engine(tmp_path) -> None:
    """With a simulated battery + real P1 meter, home_net_load_w is never double-counted and simulated_grid_w balances."""
    from venuspilot.core.models import MeterReading
    from venuspilot.core.safety import ModeCommand

    class _StaticMeter:
        async def read(self, *, client=None):  # noqa: ARG002
            return MeterReading(
                power_w=600.0,
                import_w=600.0,
                export_w=0.0,
                updated_at=datetime.now(timezone.utc),
                stale=False,
                age_s=0.5,
            )

    settings = Settings.model_validate(
        {
            "battery": {"type": "simulator", "driver": {"initial_soc_pct": 60.0, "idle_loss_w": 0.0}},
            "modbus": {"dry_run": True},
            "solar": {"type": "none"},
            "storage": {"db_path": str(tmp_path / "twin.db")},
        }
    )
    engine = VenusPilotEngine(settings, meter=_StaticMeter())
    try:
        await engine.battery.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE, reason="cover 600W load"))
        await engine.poll_once()

        assert engine.latest_telemetry is not None
        assert engine.latest_telemetry.ac_power_w == -600
        # Accumulator received simulated grid power (600 + (-600) = 0 W), NOT raw 600 W
        assert engine._accumulator.grid_samples[-1] == pytest.approx(0.0, abs=1.0)
        assert engine._accumulator.batt_ac_samples[-1] == pytest.approx(-600.0, abs=1.0)

        live = await engine.live_dict()
        status = engine.status_dict()
        assert live["battery"]["simulated"] is True
        assert live["battery"]["ac_power_w"] == -600
        assert live["p1"]["power_w"] == pytest.approx(600.0)
        assert live["home_net_load_w"] == pytest.approx(600.0)
        assert live["simulated_grid_w"] == pytest.approx(0.0)
        # /api/live and /api/status must expose consistent, non-null battery telemetry + webhook_secret_configured
        for key in ("age_s", "soc_raw_pct", "total_charge_kwh", "total_discharge_kwh", "modbus_uptime_pct"):
            assert live["battery"][key] is not None
            assert status["battery"][key] is not None
        assert live["webhook_secret_configured"] is False
        assert status["webhook_secret_configured"] is False
        # Brand-new simulator seeds last_full_balance_at so day-0 balancing_active is False (days_since_balance ~ 0.0)
        assert status["days_since_balance"] is not None
        assert status["days_since_balance"] < 0.1
    finally:
        await engine.stop()


def test_configure_logging_mutes_httpx_info_noise_outside_debug() -> None:
    import logging

    from venuspilot.core.logging_utils import configure_logging

    configure_logging("INFO", attach_ring_buffer=False)
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


@pytest.mark.asyncio
async def test_partial_quarter_modbus_outage_discards_batt_avg_and_battery_type_switch_resets_rte_anchor(tmp_path) -> None:
    """Partial-quarter Modbus outage drops batt_ac_avg_w; switching battery.type clears simulator RTE anchor."""
    from venuspilot.core.scheduler import QuarterAccumulator

    db_path = str(tmp_path / "outage_and_switch.db")
    st = Storage(db_path)
    slot_start = datetime(2027, 1, 15, 18, 0, tzinfo=timezone.utc)
    acc = QuarterAccumulator(slot_start=slot_start)
    # 10 grid samples across the quarter, but only 2 battery samples (partial Modbus outage < 50%)
    for i in range(10):
        acc.add(
            grid_w=600.0,
            pv_w=0.0,
            batt_ac_w=-600.0 if i < 2 else None,
            soc_pct=50.0 if i < 2 else None,
            chg_kwh=None,
            dis_kwh=None,
            ev_charging=False,
        )
    acc.flush(st, final=True)
    rows = st.get_telemetry_range(slot_start, slot_start + timedelta(minutes=15))
    assert len(rows) == 1
    assert rows[0]["grid_avg_w"] == pytest.approx(600.0)
    assert rows[0]["batt_ac_avg_w"] is None

    # Seed simulator RTE anchor, then instantiate engine with marstek_venus_e3 -> anchor MUST be cleared!
    sim_settings = Settings.model_validate(
        {"battery": {"type": "simulator"}, "solar": {"type": "none"}, "storage": {"db_path": db_path}}
    )
    eng_sim = VenusPilotEngine(sim_settings, storage=st)
    st.set_states_atomic(
        [
            ("rte_anchor_ts", None, "2027-01-01T00:00:00Z"),
            ("rte_anchor_soc", 50.0, None),
            ("rte_anchor_chg_kwh", 20.0, None),
            ("rte_anchor_dis_kwh", 16.0, None),
        ]
    )
    await eng_sim.stop()

    real_settings = Settings.model_validate(
        {
            "battery": {"type": "marstek_venus_e3"},
            "modbus": {"host": ""},
            "solar": {"type": "none"},
            "storage": {"db_path": db_path},
        }
    )
    eng_real = VenusPilotEngine(real_settings)
    try:
        cal = eng_real.storage.load_calibration(real_settings.calibration)
        assert cal.rte_anchor_ts is None
        assert cal.rte_anchor_chg_kwh is None
        assert eng_real.storage.get_state_text("last_battery_type") == "marstek_venus_e3"
    finally:
        await eng_real.stop()
