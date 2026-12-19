"""Tests for Marstek Venus E 3.0 Modbus TCP driver, read-back, glitch filter & balancing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from venuspilot.config import BatteryConfig, ModbusConfig
from venuspilot.modbus import (
    FORCE_MODE_CHARGE,
    FORCE_MODE_STOP,
    REG_AC_POWER,
    REG_AC_VOLTAGE,
    REG_BATT_CURRENT,
    REG_BATT_POWER_DC,
    REG_BATT_SOC,
    REG_BATT_VOLTAGE,
    REG_FORCE_CHARGE_W,
    REG_FORCE_MODE,
    REG_INVERTER_STATE,
    REG_MAX_CHARGE_W,
    REG_MAX_DISCHARGE_W,
    REG_RS485_CONTROL,
    REG_TARGET_SOC,
    REG_TOTAL_CHARGE_KWH,
    REG_TOTAL_DISCHARGE_KWH,
    REG_USER_WORK_MODE,
    RS485_DISABLE,
    RS485_ENABLE,
    WORK_MODE_SELF_CONSUMPTION,
    BalanceMonitor,
    MarstekModbusDriver,
    ModeCommand,
    SocGlitchFilter,
)
from venuspilot.models import BatteryMode, NeutralStrategy


@dataclass
class _FakeResp:
    registers: list[int]

    def isError(self) -> bool:  # noqa: N802
        return False


class _FakeModbusClient:
    def __init__(self, *, auto_reset_force_at_target: bool = False) -> None:
        self.connected = True
        self.auto_reset_force_at_target = auto_reset_force_at_target
        self.writes: list[tuple[int, int]] = []
        self.regs: dict[int, int] = {
            REG_BATT_VOLTAGE: 5120,      # 51.20 V
            REG_BATT_CURRENT: 0,
            REG_BATT_POWER_DC: 0,
            REG_BATT_POWER_DC + 1: 0,
            REG_BATT_SOC: 50,
            REG_AC_VOLTAGE: 2305,        # 230.5 V
            REG_AC_POWER: 0,
            REG_AC_POWER + 1: 0,
            REG_TOTAL_CHARGE_KWH: 0,
            REG_TOTAL_CHARGE_KWH + 1: 12345,     # 123.45 kWh
            REG_TOTAL_DISCHARGE_KWH: 0,
            REG_TOTAL_DISCHARGE_KWH + 1: 10000,  # 100.00 kWh
            REG_INVERTER_STATE: 1,
            REG_RS485_CONTROL: RS485_DISABLE,
            REG_FORCE_MODE: FORCE_MODE_STOP,
            REG_TARGET_SOC: 100,
            REG_FORCE_CHARGE_W: 800,
            REG_USER_WORK_MODE: WORK_MODE_SELF_CONSUMPTION,
            REG_MAX_CHARGE_W: 800,
            REG_MAX_DISCHARGE_W: 800,
        }

    async def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.connected = False

    async def read_holding_registers(self, address: int, count: int = 1, slave: int = 1) -> _FakeResp:
        return _FakeResp([self.regs.get(address + i, 0) for i in range(count)])

    async def write_register(self, address: int, value: int, slave: int = 1) -> _FakeResp:
        self.writes.append((address, value))
        self.regs[address] = value
        # Simulate Marstek firmware automatically resetting 42010 -> 0 when SoC reached target
        if (
            self.auto_reset_force_at_target
            and address == REG_FORCE_MODE
            and value == FORCE_MODE_CHARGE
            and self.regs[REG_BATT_SOC] >= self.regs[REG_TARGET_SOC]
        ):
            self.regs[REG_FORCE_MODE] = FORCE_MODE_STOP
        return _FakeResp([value])


@pytest.mark.asyncio
async def test_shadow_mode_never_writes_modbus_registers(caplog) -> None:
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=True, readback_delay_s=0.0),
        BatteryConfig(),
        client=fake,
    )
    tel = await driver.poll()
    assert tel.soc_filtered_pct == 50.0
    assert tel.total_charge_kwh == 123.45

    with caplog.at_level("INFO", logger="venuspilot.modbus"):
        ok, did_write = await driver.apply_mode(
            ModeCommand(mode=BatteryMode.LADEN, charge_power_w=800, target_soc_pct=85, reason="Goedkoop netladen")
        )
        # Same mode/power/target with different reason MUST NOT re-log (write-on-change!)
        ok2, did_write2 = await driver.apply_mode(
            ModeCommand(mode=BatteryMode.LADEN, charge_power_w=800, target_soc_pct=85, reason="Andere reden")
        )
    assert ok is True and ok2 is True
    assert did_write is False and did_write2 is False
    assert fake.writes == []
    shadow_logs = [r.message for r in caplog.records if "[SHADOW MODE]" in r.message]
    assert len(shadow_logs) == 1
    assert "42011=85" in shadow_logs[0]
    assert "Goedkoop netladen" in shadow_logs[0]


@pytest.mark.asyncio
async def test_laden_write_order_includes_42011_and_write_on_change() -> None:
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, enable_rs485_before_force_mode=True),
        BatteryConfig(),
        client=fake,
    )
    cmd = ModeCommand(mode=BatteryMode.LADEN, charge_power_w=780, target_soc_pct=82)
    ok, did_write = await driver.apply_mode(cmd)
    assert ok is True
    assert did_write is True
    # 780 rounds to 800 W (50 W step); 42020 & 42011 first, then 42000=0x55AA, then 42010=1 LAST
    assert fake.writes == [
        (REG_FORCE_CHARGE_W, 800),
        (REG_TARGET_SOC, 82),
        (REG_RS485_CONTROL, RS485_ENABLE),
        (REG_FORCE_MODE, FORCE_MODE_CHARGE),
    ]

    # Write-on-change: repeating exact same command performs zero writes
    fake.writes.clear()
    ok2, did_write2 = await driver.apply_mode(cmd)
    assert ok2 is True
    assert did_write2 is False
    assert fake.writes == []


@pytest.mark.asyncio
async def test_readback_accepts_42010_auto_reset_when_target_soc_reached() -> None:
    fake = _FakeModbusClient(auto_reset_force_at_target=True)
    fake.regs[REG_BATT_SOC] = 85  # Already at target SoC 85%
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=2),
        BatteryConfig(),
        client=fake,
    )
    ok, did_write = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.LADEN, charge_power_w=800, target_soc_pct=85)
    )
    assert ok is True
    assert did_write is True
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_STOP


@pytest.mark.asyncio
async def test_neutraal_strategies() -> None:
    fake = _FakeModbusClient()
    driver_self = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, neutral_strategy=NeutralStrategy.MAX_DISCHARGE_ZERO),
        BatteryConfig(),
        client=fake,
    )
    ok, _ = await driver_self.apply_mode(ModeCommand(mode=BatteryMode.NEUTRAAL))
    assert ok is True
    assert fake.regs[REG_USER_WORK_MODE] == WORK_MODE_SELF_CONSUMPTION
    assert fake.regs[REG_MAX_DISCHARGE_W] == 0
    assert fake.regs[REG_MAX_CHARGE_W] == 800

    fake2 = _FakeModbusClient()
    driver_fb = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, neutral_strategy=NeutralStrategy.FORCE_STANDBY),
        BatteryConfig(),
        client=fake2,
    )
    ok2, _ = await driver_fb.apply_mode(ModeCommand(mode=BatteryMode.EV_PAUZE))
    assert ok2 is True
    assert fake2.regs[REG_RS485_CONTROL] == RS485_ENABLE
    assert fake2.regs[REG_FORCE_MODE] == FORCE_MODE_STOP


def test_soc_glitch_filter_blocks_bms_zero_drop() -> None:
    flt = SocGlitchFilter(max_jump_pct=15.0, confirm_reads=3)
    assert flt.filter(80.0) == 80.0
    # Transient BMS 0% glitch: 80 -> 0 -> 80 ignored cleanly
    assert flt.filter(0.0) == 80.0
    assert flt.filter(80.0) == 80.0
    # Item 7: ±2% tolerance between consecutive suspect polls: 50 -> 70 -> 71 -> 71 accepted on 3rd read
    flt2 = SocGlitchFilter(max_jump_pct=15.0, confirm_reads=3)
    assert flt2.filter(50.0) == 50.0
    assert flt2.filter(70.0) == 50.0
    assert flt2.filter(71.0) == 50.0
    assert flt2.filter(71.0) == 71.0


def test_balance_monitor_taper_and_timeout() -> None:
    mon = BalanceMonitor(
        ModbusConfig(
            balance_soft_days=7,
            balance_hard_days=14,
            balance_taper_w=50,
            balance_taper_minutes=10,
            balance_timeout_minutes=120,
        )
    )
    t0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

    assert mon.status(t0 - timedelta(days=3), now_utc=t0) == (False, False)
    assert mon.status(t0 - timedelta(days=8), now_utc=t0) == (True, False)
    assert mon.status(t0 - timedelta(days=15), now_utc=t0) == (True, True)

    # Item 5: 15 min in NEUTRAAL peak pause (is_actively_charging_context=False) at 99% / 0 W MUST NOT complete!
    assert mon.observe(soc_pct=99.0, ac_power_w=0, is_actively_charging_context=False, now_utc=t0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=0, is_actively_charging_context=False, now_utc=t0 + timedelta(minutes=15)) is False

    # 10 min in LADEN (is_actively_charging_context=True) at 99% / 30 W DOES complete!
    assert mon.observe(soc_pct=99.0, ac_power_w=30, is_actively_charging_context=True, now_utc=t0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=30, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=10)) is True

    # Safety timeout at SoC 98% when actively charging completes at 120 min
    assert mon.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_utc=t0) is False
    assert mon.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=120)) is True

    # Firmware auto-reset during LADEN at SoC >= 99% also advances completion
    assert mon.observe(soc_pct=99.5, ac_power_w=0, is_actively_charging_context=False, firmware_reset_done=True, now_utc=t0) is False
    assert mon.observe(soc_pct=99.5, ac_power_w=0, is_actively_charging_context=False, firmware_reset_done=True, now_utc=t0 + timedelta(minutes=10)) is True


@pytest.mark.asyncio
async def test_leaving_laden_writes_42010_zero_before_42000_disable() -> None:
    """Item 8: Leaving LADEN -> ONTLADEN or NEUTRAAL always writes 42010=0 BEFORE 42000=0x55BB."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0),
        BatteryConfig(),
        client=fake,
    )
    # Enter LADEN first
    ok, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.LADEN, charge_power_w=800, target_soc_pct=90))
    assert ok is True

    # Leave LADEN -> ONTLADEN
    fake.writes.clear()
    ok2, did_write = await driver.apply_mode(ModeCommand(mode=BatteryMode.ONTLADEN))
    assert ok2 is True and did_write is True
    addrs = [a for a, _ in fake.writes]
    assert REG_FORCE_MODE in addrs and REG_RS485_CONTROL in addrs
    assert addrs.index(REG_FORCE_MODE) < addrs.index(REG_RS485_CONTROL)
    assert dict(fake.writes)[REG_FORCE_MODE] == FORCE_MODE_STOP
    assert dict(fake.writes)[REG_RS485_CONTROL] == RS485_DISABLE

    # Re-enter LADEN, then leave LADEN -> NEUTRAAL
    await driver.apply_mode(ModeCommand(mode=BatteryMode.LADEN, charge_power_w=800, target_soc_pct=90))
    fake.writes.clear()
    ok3, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.NEUTRAAL))
    assert ok3 is True
    addrs_n = [a for a, _ in fake.writes]
    assert addrs_n.index(REG_FORCE_MODE) < addrs_n.index(REG_RS485_CONTROL)
    assert dict(fake.writes)[REG_MAX_DISCHARGE_W] == 0


@pytest.mark.asyncio
async def test_per_register_write_on_change_and_reconnect_reset() -> None:
    """Item 9: ONTLADEN <-> NEUTRAAL writes ONLY 44003; reconnect clears cache and writes full sequence."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0),
        BatteryConfig(),
        client=fake,
    )
    # Cold start: writes full ONTLADEN sequence
    ok, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.ONTLADEN))
    assert ok is True
    assert len(fake.writes) == 5

    # Switch ONTLADEN -> NEUTRAAL: MUST write ONLY 44003=0
    fake.writes.clear()
    ok2, did_write2 = await driver.apply_mode(ModeCommand(mode=BatteryMode.NEUTRAAL))
    assert ok2 is True and did_write2 is True
    assert fake.writes == [(REG_MAX_DISCHARGE_W, 0)]

    # Switch NEUTRAAL -> ONTLADEN: MUST write ONLY 44003=800
    fake.writes.clear()
    ok3, did_write3 = await driver.apply_mode(ModeCommand(mode=BatteryMode.ONTLADEN))
    assert ok3 is True and did_write3 is True
    assert fake.writes == [(REG_MAX_DISCHARGE_W, 800)]

    # Simulate Modbus disconnect/reconnect -> cache cleared -> full sequence written again!
    fake.connected = False
    fake.writes.clear()
    ok4, did_write4 = await driver.apply_mode(ModeCommand(mode=BatteryMode.NEUTRAAL))
    assert ok4 is True and did_write4 is True
    assert len(fake.writes) == 5
    assert fake.writes[0] == (REG_FORCE_MODE, FORCE_MODE_STOP)
    assert fake.writes[1] == (REG_RS485_CONTROL, RS485_DISABLE)
    assert fake.writes[-1] == (REG_MAX_DISCHARGE_W, 0)


def test_balance_monitor_pauses_cumulative_timeout_and_tolerates_single_oscillation() -> None:
    """Audit 2.2a: Peak pause preserves cumulative high-SoC time; taper survives single >80W spike."""
    mon = BalanceMonitor(
        ModbusConfig(
            balance_taper_w=50,
            balance_taper_minutes=10,
            balance_timeout_minutes=120,
        )
    )
    t0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

    # Accumulate 70 min at SoC 98.5% in LADEN
    assert mon.observe(soc_pct=98.5, ac_power_w=120, is_actively_charging_context=True, now_utc=t0) is False
    assert mon.observe(soc_pct=98.5, ac_power_w=120, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=70)) is False

    # 30-min peak pause in NEUTRAAL at SoC 98.5% / 0 W -> pauses without completing OR wiping 70m!
    assert mon.observe(soc_pct=98.5, ac_power_w=0, is_actively_charging_context=False, now_utc=t0 + timedelta(minutes=85)) is False
    assert mon.observe(soc_pct=98.5, ac_power_w=0, is_actively_charging_context=False, now_utc=t0 + timedelta(minutes=100)) is False

    # Resume LADEN -> needs only 50 more minutes (70 + 50 = 120 min), not a full 120 min!
    assert mon.observe(soc_pct=98.5, ac_power_w=120, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=105)) is False
    assert mon.observe(soc_pct=98.5, ac_power_w=120, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=155)) is True

    # Taper oscillation test (40 W -> single 110 W spike -> 40 W -> completes at 10 min!)
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_utc=t0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=110, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=5)) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=10)) is True

    # Two consecutive polls > 80 W DO reset taper timer!
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_utc=t0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=110, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=3)) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=115, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=4)) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=10)) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_utc=t0 + timedelta(minutes=20)) is True


@pytest.mark.asyncio
async def test_poll_seeds_cold_start_cache_detects_drift_and_retries_laden_after_auto_reset() -> None:
    """Audit 3.1, 3.3, 3.4: Cold-start poll avoids 42010=0 write; drift triggers recovery; LADEN not skipped after 42010->0."""
    fake = _FakeModbusClient(auto_reset_force_at_target=True)
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )

    # 1. Audit 3.3: Cold-start poll seeds cache (42010=0, 42000=0x55BB, 43000=1, 44002=800, 44003=800)
    await driver.poll()
    # Applying NEUTRAAL now writes ONLY 44003=0 (does NOT write 42010=0 while 42000==0x55BB!)
    ok, did_write = await driver.apply_mode(ModeCommand(mode=BatteryMode.NEUTRAAL))
    assert ok is True and did_write is True
    assert fake.writes == [(REG_MAX_DISCHARGE_W, 0)]

    # 2. Audit 3.1: External change (e.g. Marstek app or Bypass reset flips 44003 back to 800)
    fake.regs[REG_MAX_DISCHARGE_W] = 800
    await driver.poll()
    assert driver.consume_drift() is True
    assert driver.last_verified_registers == {}
    # Recovery apply_mode re-writes full NEUTRAAL sequence
    fake.writes.clear()
    ok2, did_write2 = await driver.apply_mode(ModeCommand(mode=BatteryMode.NEUTRAAL))
    assert ok2 is True and did_write2 is True
    assert fake.regs[REG_MAX_DISCHARGE_W] == 0

    # 3. Audit 3.1 exemption + 3.4 LADEN-skip fix:
    # Ramp SoC smoothly (avoiding >15% BMS glitch filter) up to 85%, then enter LADEN (target=85)
    # -> firmware auto-resets 42010 -> 0
    for soc_step in (62, 74, 85):
        fake.regs[REG_BATT_SOC] = soc_step
        await driver.poll()
    cmd_laden = ModeCommand(mode=BatteryMode.LADEN, charge_power_w=800, target_soc_pct=85)
    ok3, _ = await driver.apply_mode(cmd_laden)
    assert ok3 is True
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_STOP

    # Poll at SoC=85 with 42010=0 MUST NOT flag drift (target SoC reached exemption)
    await driver.poll()
    assert driver.consume_drift() is False

    # Later SoC drops smoothly to 70% and planner emits the EXACT SAME LADEN command -> MUST NOT skip!
    fake.regs[REG_BATT_SOC] = 72
    fake.writes.clear()
    ok4, did_write4 = await driver.apply_mode(cmd_laden)
    assert ok4 is True and did_write4 is True
    assert (REG_FORCE_MODE, FORCE_MODE_CHARGE) in fake.writes
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_CHARGE
