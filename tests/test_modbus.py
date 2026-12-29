"""Tests for Marstek Venus E 3.0 Modbus TCP driver, read-back, glitch filter & balancing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from venuspilot.core.config import BatteryConfig, ModbusConfig
from venuspilot.adapters.batteries.marstek_venus_e3.driver import (
    FORCE_MODE_CHARGE,
    FORCE_MODE_DISCHARGE,
    FORCE_MODE_STOP,
    REG_AC_POWER,
    REG_AC_VOLTAGE,
    REG_BATT_CURRENT,
    REG_BATT_POWER_DC,
    REG_BATT_SOC,
    REG_BATT_SOC_GEN3,
    REG_BATT_VOLTAGE,
    REG_FORCE_CHARGE_W,
    REG_FORCE_DISCHARGE_W,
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
from venuspilot.core.models import BatteryMode, NeutralStrategy


@dataclass
class _FakeResp:
    registers: list[int]

    def isError(self) -> bool:  # noqa: N802
        return False


class _FakeModbusClient:
    def __init__(
        self,
        *,
        auto_reset_force_at_target: bool = False,
        ignore_writes_to: set[int] | None = None,
        fail_next_write: bool = False,
    ) -> None:
        self.connected = True
        self.auto_reset_force_at_target = auto_reset_force_at_target
        self.ignore_writes_to: set[int] = set(ignore_writes_to or ())
        self.fail_next_write = fail_next_write
        self.close_calls = 0
        self.reads: list[tuple[int, int]] = []
        self.writes: list[tuple[int, int]] = []
        self.regs: dict[int, int] = {
            REG_BATT_POWER_DC: 0,        # 30001: int16 * 1 W
            REG_AC_POWER: 0,             # 30006: int16 * 1 W
            REG_BATT_VOLTAGE: 5120,      # 30100: uint16 * 0.01 V -> 51.20 V
            REG_BATT_CURRENT: 0,         # 30101: int16 * 0.1 A
            REG_BATT_SOC: 50,            # 32104: legacy uint16 * 1 %
            REG_AC_VOLTAGE: 2305,        # 32200: uint16 * 0.1 V -> 230.5 V
            REG_TOTAL_CHARGE_KWH: 0,
            REG_TOTAL_CHARGE_KWH + 1: 12345,     # 123.45 kWh
            REG_TOTAL_DISCHARGE_KWH: 0,
            REG_TOTAL_DISCHARGE_KWH + 1: 10000,  # 100.00 kWh
            REG_INVERTER_STATE: 1,
            REG_RS485_CONTROL: RS485_DISABLE,
            REG_FORCE_MODE: FORCE_MODE_STOP,
            REG_TARGET_SOC: 100,
            REG_FORCE_CHARGE_W: 800,
            REG_FORCE_DISCHARGE_W: 800,
            REG_USER_WORK_MODE: WORK_MODE_SELF_CONSUMPTION,
            REG_MAX_CHARGE_W: 800,
            REG_MAX_DISCHARGE_W: 800,
        }

    async def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False

    async def read_holding_registers(self, address: int, count: int = 1, device_id: int = 1) -> _FakeResp:
        _ = device_id
        self.reads.append((address, count))
        out = []
        for i in range(count):
            addr = address + i
            if addr == REG_BATT_SOC_GEN3 and REG_BATT_SOC_GEN3 not in self.regs:
                raw_legacy = self.regs.get(REG_BATT_SOC, 0)
                out.append(raw_legacy * 10 if 0 <= raw_legacy <= 100 else raw_legacy)
            else:
                out.append(self.regs.get(addr, 0))
        return _FakeResp(out)

    async def write_register(self, address: int, value: int, device_id: int = 1) -> _FakeResp:
        _ = device_id
        if self.fail_next_write:
            self.fail_next_write = False
            raise TimeoutError("simulated Modbus write timeout")
        self.writes.append((address, value))
        if address not in self.ignore_writes_to:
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
            ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85, reason="Cheap grid charge")
        )
        # Same mode/power/target with different reason MUST NOT re-log (write-on-change!)
        ok2, did_write2 = await driver.apply_mode(
            ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85, reason="Another reason")
        )
    assert ok is True and ok2 is True
    assert did_write is False and did_write2 is False
    assert fake.writes == []
    shadow_logs = [r.message for r in caplog.records if "[SHADOW MODE]" in r.message]
    assert len(shadow_logs) == 1
    assert "42011=85" in shadow_logs[0]
    assert "Cheap grid charge" in shadow_logs[0]


@pytest.mark.asyncio
async def test_charge_write_order_includes_42011_and_write_on_change() -> None:
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, enable_rs485_before_force_mode=True),
        BatteryConfig(),
        client=fake,
    )
    cmd = ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=780, target_soc_pct=82)
    ok, did_write = await driver.apply_mode(cmd)
    assert ok is True
    assert did_write is True
    # MOD-05: 780 rounds to 800 W (50 W step); 44002 cap ensured, 42000=0x55AA FIRST, then 42020 & 42011, then 42010=1 LAST
    assert fake.writes == [
        (REG_MAX_CHARGE_W, 800),
        (REG_RS485_CONTROL, RS485_ENABLE),
        (REG_FORCE_CHARGE_W, 800),
        (REG_TARGET_SOC, 82),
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
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85)
    )
    assert ok is True
    assert did_write is True
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_STOP


@pytest.mark.asyncio
async def test_hold_strategies() -> None:
    fake = _FakeModbusClient()
    driver_self = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, neutral_strategy=NeutralStrategy.MAX_DISCHARGE_ZERO),
        BatteryConfig(),
        client=fake,
    )
    ok, _ = await driver_self.apply_mode(ModeCommand(mode=BatteryMode.HOLD))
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
    ok2, _ = await driver_fb.apply_mode(ModeCommand(mode=BatteryMode.EV_PAUSE))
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

    # Item 5: 15 min in HOLD peak pause (is_actively_charging_context=False) at 99% / 0 W MUST NOT complete!
    assert mon.observe(soc_pct=99.0, ac_power_w=0, is_actively_charging_context=False, now_mono=1000.0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=0, is_actively_charging_context=False, now_mono=1900.0) is False

    # 10 min in CHARGE (is_actively_charging_context=True) at 99% / 30 W DOES complete!
    assert mon.observe(soc_pct=99.0, ac_power_w=30, is_actively_charging_context=True, now_mono=2000.0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=30, is_actively_charging_context=True, now_mono=2600.0) is True

    # Safety timeout at SoC 98% when actively charging completes at 120 min (stepping <=120s per poll; M4 outage clamp)
    t_bal = 3000.0
    assert mon.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_mono=t_bal) is False
    # Single 2-hour jump is clamped to 120s (does NOT complete falsely after a network outage!)
    assert mon.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_mono=t_bal + 7200.0) is False
    assert mon.high_soc_elapsed_s == pytest.approx(120.0)
    t_bal += 7200.0
    done = False
    for _ in range(59):
        t_bal += 120.0
        done = mon.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_mono=t_bal)
    assert done is True

    # Firmware auto-reset during CHARGE at SoC >= 99% also advances completion
    assert mon.observe(soc_pct=99.5, ac_power_w=0, is_actively_charging_context=False, firmware_reset_done=True, now_mono=11000.0) is False
    assert mon.observe(soc_pct=99.5, ac_power_w=0, is_actively_charging_context=False, firmware_reset_done=True, now_mono=11600.0) is True


@pytest.mark.asyncio
async def test_leaving_charge_writes_42010_zero_before_42000_disable() -> None:
    """Item 8: Leaving CHARGE -> DISCHARGE or HOLD always writes 42010=0 BEFORE 42000=0x55BB."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0),
        BatteryConfig(),
        client=fake,
    )
    # Enter CHARGE first
    ok, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=90))
    assert ok is True

    # Leave CHARGE -> DISCHARGE
    fake.writes.clear()
    ok2, did_write = await driver.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE))
    assert ok2 is True and did_write is True
    addrs = [a for a, _ in fake.writes]
    assert REG_FORCE_MODE in addrs and REG_RS485_CONTROL in addrs
    assert addrs.index(REG_FORCE_MODE) < addrs.index(REG_RS485_CONTROL)
    assert dict(fake.writes)[REG_FORCE_MODE] == FORCE_MODE_STOP
    assert dict(fake.writes)[REG_RS485_CONTROL] == RS485_DISABLE

    # Re-enter CHARGE, then leave CHARGE -> HOLD
    await driver.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=90))
    fake.writes.clear()
    ok3, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD))
    assert ok3 is True
    addrs_n = [a for a, _ in fake.writes]
    assert addrs_n.index(REG_FORCE_MODE) < addrs_n.index(REG_RS485_CONTROL)
    assert dict(fake.writes)[REG_MAX_DISCHARGE_W] == 0


@pytest.mark.asyncio
async def test_per_register_write_on_change_and_reconnect_reset() -> None:
    """Item 9: DISCHARGE <-> HOLD writes ONLY 44003; reconnect clears cache and writes full sequence."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0),
        BatteryConfig(),
        client=fake,
    )
    # Cold start: writes full DISCHARGE sequence
    ok, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE))
    assert ok is True
    assert len(fake.writes) == 5

    # Switch DISCHARGE -> HOLD: MUST write ONLY 44003=0
    fake.writes.clear()
    ok2, did_write2 = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD))
    assert ok2 is True and did_write2 is True
    assert fake.writes == [(REG_MAX_DISCHARGE_W, 0)]

    # Switch HOLD -> DISCHARGE: MUST write ONLY 44003=800
    fake.writes.clear()
    ok3, did_write3 = await driver.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE))
    assert ok3 is True and did_write3 is True
    assert fake.writes == [(REG_MAX_DISCHARGE_W, 800)]

    # Simulate Modbus disconnect/reconnect -> cache cleared -> full sequence written again!
    fake.connected = False
    fake.writes.clear()
    ok4, did_write4 = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD))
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

    # Accumulate 70 min at SoC 98.5% in CHARGE (in 60s polls respecting M4 120s clamp)
    t_m = 1000.0
    assert mon.observe(soc_pct=98.5, ac_power_w=120, is_actively_charging_context=True, now_mono=t_m) is False
    for _ in range(70):
        t_m += 60.0
        assert mon.observe(soc_pct=98.5, ac_power_w=120, is_actively_charging_context=True, now_mono=t_m) is False

    # 30-min peak pause in HOLD at SoC 98.5% / 0 W -> pauses without completing OR wiping 70m!
    assert mon.observe(soc_pct=98.5, ac_power_w=0, is_actively_charging_context=False, now_mono=t_m + 15 * 60.0) is False
    assert mon.observe(soc_pct=98.5, ac_power_w=0, is_actively_charging_context=False, now_mono=t_m + 30 * 60.0) is False

    # Resume CHARGE -> needs only 50 more minutes (70 + 50 = 120 min), not a full 120 min!
    t_m += 35 * 60.0
    assert mon.observe(soc_pct=98.5, ac_power_w=120, is_actively_charging_context=True, now_mono=t_m) is False
    done = False
    for _ in range(50):
        t_m += 60.0
        done = mon.observe(soc_pct=98.5, ac_power_w=120, is_actively_charging_context=True, now_mono=t_m)
    assert done is True

    # Taper oscillation test (40 W -> single 110 W spike -> 40 W -> completes at 10 min!)
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_mono=20000.0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=110, is_actively_charging_context=True, now_mono=20000.0 + 5 * 60.0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_mono=20000.0 + 10 * 60.0) is True

    # Two consecutive polls > 80 W DO reset taper timer!
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_mono=30000.0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=110, is_actively_charging_context=True, now_mono=30000.0 + 3 * 60.0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=115, is_actively_charging_context=True, now_mono=30000.0 + 4 * 60.0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_mono=30000.0 + 10 * 60.0) is False
    assert mon.observe(soc_pct=99.0, ac_power_w=40, is_actively_charging_context=True, now_mono=30000.0 + 20 * 60.0) is True


@pytest.mark.asyncio
async def test_poll_seeds_cold_start_cache_detects_drift_and_retries_charge_after_auto_reset() -> None:
    """Audit 3.1, 3.3, 3.4: Cold-start poll avoids 42010=0 write; drift triggers recovery; CHARGE not skipped after 42010->0."""
    fake = _FakeModbusClient(auto_reset_force_at_target=True)
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )

    # 1. Audit 3.3: Cold-start poll seeds cache (42010=0, 42000=0x55BB, 43000=1, 44002=800, 44003=800)
    await driver.poll()
    # Applying HOLD now writes ONLY 44003=0 (does NOT write 42010=0 while 42000==0x55BB!)
    ok, did_write = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD))
    assert ok is True and did_write is True
    assert fake.writes == [(REG_MAX_DISCHARGE_W, 0)]

    # 2. Audit 3.1: External change (e.g. Marstek app or Bypass reset flips 44003 back to 800)
    fake.regs[REG_MAX_DISCHARGE_W] = 800
    await driver.poll()
    assert driver.consume_drift() is True
    assert driver.last_verified_registers == {}
    # Recovery apply_mode re-writes full HOLD sequence
    fake.writes.clear()
    ok2, did_write2 = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD))
    assert ok2 is True and did_write2 is True
    assert fake.regs[REG_MAX_DISCHARGE_W] == 0

    # 3. Audit 3.1 exemption + 3.4 CHARGE-skip fix:
    # Ramp SoC smoothly (avoiding >15% BMS glitch filter) up to 85%, then enter CHARGE (target=85)
    # -> firmware auto-resets 42010 -> 0
    for soc_step in (62, 74, 85):
        fake.regs[REG_BATT_SOC] = soc_step
        await driver.poll()
    cmd_charge = ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85)
    ok3, _ = await driver.apply_mode(cmd_charge)
    assert ok3 is True
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_STOP

    # Poll at SoC=85 with 42010=0 MUST NOT flag drift (target SoC reached exemption)
    await driver.poll()
    assert driver.consume_drift() is False

    # MOD-02: Re-applying the exact same CHARGE command while still at SoC=85% MUST NOT rewrite 42010=1!
    fake.writes.clear()
    ok_skip, did_write_skip = await driver.apply_mode(cmd_charge)
    assert ok_skip is True and did_write_skip is False
    assert fake.writes == []

    # Later SoC drops smoothly to 72% (observed by poll) and planner emits the SAME CHARGE command -> MUST re-enable!
    fake.regs[REG_BATT_SOC] = 72
    await driver.poll()
    fake.writes.clear()
    ok4, did_write4 = await driver.apply_mode(cmd_charge)
    assert ok4 is True and did_write4 is True
    assert (REG_FORCE_MODE, FORCE_MODE_CHARGE) in fake.writes
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_CHARGE


@pytest.mark.asyncio
async def test_pymodbus_contract_signature_matches_driver_and_fake() -> None:
    """SIL-4 #21: Contract test against real pymodbus 3.16.3 signature (`device_id=`, no `slave=`)."""
    import inspect
    from pymodbus.client import AsyncModbusTcpClient

    read_params = inspect.signature(AsyncModbusTcpClient.read_holding_registers).parameters
    write_params = inspect.signature(AsyncModbusTcpClient.write_register).parameters
    assert "device_id" in read_params and "slave" not in read_params
    assert "device_id" in write_params and "slave" not in write_params

    fake = _FakeModbusClient()
    fake_read_params = inspect.signature(fake.read_holding_registers).parameters
    fake_write_params = inspect.signature(fake.write_register).parameters
    assert "device_id" in fake_read_params and "slave" not in fake_read_params
    assert "device_id" in fake_write_params and "slave" not in fake_write_params
    with pytest.raises(TypeError):
        await fake.read_holding_registers(address=32100, count=1, slave=1)  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_modbus_defaults_keepalive_and_apply_mode_closes_socket_on_error() -> None:
    """SIL-4 #14: timeout=2.0, retries=0, TCP keepalives applied, apply_mode closes socket on timeout."""
    import socket

    cfg = ModbusConfig(dry_run=False, readback_delay_s=0.0, inter_request_delay_ms=0)
    assert cfg.timeout_s == 2.0
    assert cfg.retries == 0

    sockopts: list[tuple[int, int, int]] = []

    class _FakeSock:
        def setsockopt(self, level: int, optname: int, value: int) -> None:
            sockopts.append((level, optname, value))

    class _FakeTransport:
        def get_extra_info(self, name: str):
            return _FakeSock() if name == "socket" else None

    fake = _FakeModbusClient(fail_next_write=True)
    fake.connected = False
    fake.transport = _FakeTransport()  # type: ignore[attr-defined]
    driver = MarstekModbusDriver(cfg, BatteryConfig(), client=fake)

    with pytest.raises(TimeoutError):
        await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD))

    # Socket MUST have received SO_KEEPALIVE + idle/intvl/cnt AND been closed on error!
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in sockopts
    assert any(val == 30 for _, _, val in sockopts)
    assert any(val == 10 for _, _, val in sockopts)
    assert any(val == 3 for _, _, val in sockopts)
    assert fake.close_calls == 1
    assert driver._applying_mode is False


@pytest.mark.asyncio
async def test_modbus_applying_mode_guard_and_drift_circuit_breaker() -> None:
    """SIL-4 #11 & #12: `_applying_mode` suppresses false drift; 3 read-back failures open 60m circuit breaker."""
    fake = _FakeModbusClient(ignore_writes_to={REG_MAX_DISCHARGE_W})
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=2, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    # Seed initial state as DISCHARGE cleanly first
    fake.ignore_writes_to.clear()
    await driver.poll(now_mono=100.0)
    ok, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE), now_mono=100.0)
    assert ok is True

    # 1. `_applying_mode` suppresses false drift during 3s read-back window
    fake.regs[REG_MAX_DISCHARGE_W] = 0
    driver._applying_mode = True
    await driver.poll(now_mono=105.0)
    driver._applying_mode = False
    assert driver.consume_drift() is False

    # 2. Now firmware refuses writes to 44003 (stuck at 800) -> 3 consecutive apply_mode failures open circuit breaker!
    fake.regs[REG_MAX_DISCHARGE_W] = 800
    fake.ignore_writes_to.add(REG_MAX_DISCHARGE_W)
    cmd_hold = ModeCommand(mode=BatteryMode.HOLD)
    # Force `_last_applied` to HOLD via first failed attempt then two more on same cmd
    driver._last_applied = cmd_hold
    for i, t_mono in enumerate((200.0, 240.0, 600.0), start=1):
        ok_f, _ = await driver.apply_mode(cmd_hold, now_mono=t_mono)
        assert ok_f is False
        assert driver.drift_circuit_open is (i >= 3)

    assert driver.consume_drift_circuit_alert() is True
    assert driver.consume_drift_circuit_alert() is False

    # 3. While circuit is OPEN (< 60m), poll() MUST NOT trigger drift recovery writes!
    await driver.poll(now_mono=1000.0)
    assert driver.consume_drift() is False

    # 4. At +60m (600 + 3600 = 4200s), circuit allows ONE half-open probe
    await driver.poll(now_mono=4205.0)
    assert driver.consume_drift() is True
    # Subsequent poll 30s later is suppressed again for another 60m
    await driver.poll(now_mono=4235.0)
    assert driver.consume_drift() is False

    # 5. Reset triggers: (b) clean matching poll resets circuit breaker!
    fake.ignore_writes_to.clear()
    fake.regs[REG_MAX_DISCHARGE_W] = 0
    await driver.poll(now_mono=4265.0)
    assert driver.drift_circuit_open is False

    # Reset trigger (a): new ModeCommand resets circuit breaker!
    driver._drift_circuit_open = True
    ok_new, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE), now_mono=4300.0)
    assert ok_new is True
    assert driver.drift_circuit_open is False


@pytest.mark.asyncio
async def test_modbus_poll_rejects_implausible_sentinel_values() -> None:
    """SIL-4 #13: Rejects -2147483648 W (0x8000_0000) and >100 V sentinel polls before touching SoC filter."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=True, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    # 0x8000_0000 -> -2147483648 W sentinel
    fake.regs[REG_AC_POWER] = 0x8000
    fake.regs[REG_AC_POWER + 1] = 0x0000
    with pytest.raises(ValueError, match="Implausible Modbus telemetry sentinel"):
        await driver.poll()
    assert driver.poll_successes == 0
    assert driver.soc_filter.last_valid_soc is None

    # Out-of-range battery voltage (200.00 V)
    fake.regs[REG_AC_POWER] = 0
    fake.regs[REG_BATT_VOLTAGE] = 20000
    with pytest.raises(ValueError, match="Implausible Modbus telemetry sentinel"):
        await driver.poll()
    assert driver.poll_successes == 0


@pytest.mark.asyncio
async def test_balance_monitor_97pct_dip_3poll_hysteresis_persistence_and_98pct_target_reset() -> None:
    """SIL-4 #10: 1-poll 97% dip keeps 119m progress; 3 polls <97% resets; restore survives restart; 98% auto-reset accepted."""
    cfg = ModbusConfig(dry_run=False, readback_delay_s=0.0, inter_request_delay_ms=0, balance_timeout_minutes=120)
    mon = BalanceMonitor(cfg)

    # Accumulate 119 min at SoC 98% using monotonic timestamps (<=120s poll steps)
    t_b = 1000.0
    assert mon.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_mono=t_b) is False
    for _ in range(119):
        t_b += 60.0
        assert mon.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_mono=t_b) is False
    assert mon.high_soc_elapsed_s == pytest.approx(119 * 60.0)

    # Single 97% dip (and even 2 polls at 96.5%) MUST NOT wipe 119 min!
    assert mon.observe(soc_pct=97.0, ac_power_w=120, is_actively_charging_context=True, now_mono=1000.0 + 119.5 * 60.0) is False
    assert mon.high_soc_elapsed_s == pytest.approx(119 * 60.0)
    assert mon.observe(soc_pct=96.5, ac_power_w=120, is_actively_charging_context=True, now_mono=1000.0 + 120 * 60.0) is False
    assert mon.observe(soc_pct=96.5, ac_power_w=120, is_actively_charging_context=True, now_mono=1000.0 + 120.5 * 60.0) is False
    assert mon.high_soc_elapsed_s == pytest.approx(119 * 60.0)

    # Simulate container restart restoring persisted 119m progress -> finishes after 1 more min!
    mon2 = BalanceMonitor(cfg)
    mon2.restore_high_soc_elapsed_s(mon.high_soc_elapsed_s)
    assert mon2.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_mono=5000.0) is False
    assert mon2.observe(soc_pct=98.0, ac_power_w=120, is_actively_charging_context=True, now_mono=5060.0) is True

    # 3 consecutive polls strictly < 97% DO reset progress!
    assert mon.observe(soc_pct=96.5, ac_power_w=120, is_actively_charging_context=True, now_mono=1000.0 + 121 * 60.0) is False
    assert mon.high_soc_elapsed_s == 0.0

    # Firmware auto-reset 42010 -> 0 at SoC=98% when target=100%: accepted on read-back & no drift!
    fake = _FakeModbusClient()
    fake.regs[REG_BATT_SOC] = 98
    fake.regs[REG_FORCE_MODE] = FORCE_MODE_STOP
    fake.ignore_writes_to.add(REG_FORCE_MODE)  # Firmware immediately resets 42010 -> 0 at 98%
    driver = MarstekModbusDriver(cfg, BatteryConfig(), client=fake)
    ok, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=100))
    assert ok is True
    await driver.poll()
    assert driver.consume_drift() is False


@pytest.mark.asyncio
async def test_modbus_real_loopback_reconnect_delay_zero_and_ctx_transport_keepalive() -> None:
    """Real pymodbus AsyncModbusTcpClient check: reconnect_delay=0 and SO_KEEPALIVE/TCP_KEEPIDLE=30 via ctx.transport."""
    import asyncio
    import socket

    async def _close_immediately(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Hold open briefly until client closes, then clean up so srv.wait_closed() never hangs
        try:
            await _reader.read(16)
        finally:
            writer.close()

    server = await asyncio.start_server(_close_immediately, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    driver = MarstekModbusDriver(
        ModbusConfig(host="127.0.0.1", port=port, dry_run=False, timeout_s=2.0, retries=0),
        BatteryConfig(),
    )
    try:
        await driver._ensure_connected()
        assert driver._client is not None
        assert driver._client.comm_params.reconnect_delay == 0
        transport = getattr(getattr(driver._client, "ctx", None), "transport", None)
        assert transport is not None
        sock = transport.get_extra_info("socket")
        assert sock is not None
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
        if hasattr(socket, "TCP_KEEPIDLE"):
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 30
        elif hasattr(socket, "TCP_KEEPALIVE"):
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE) == 30
        if hasattr(socket, "TCP_KEEPINTVL"):
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 10
        if hasattr(socket, "TCP_KEEPCNT"):
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3
    finally:
        await driver.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_modbus_charge_power_is_none_default_vs_explicit_value() -> None:
    """Modbus driver preserves explicit charge_power_w (incl. 0 W via `is None` check) and defaults None -> max_charge_w."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, inter_request_delay_ms=0),
        BatteryConfig(max_charge_w=800),
        client=fake,
    )
    ok_explicit, _ = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=400, target_soc_pct=85)
    )
    assert ok_explicit is True
    assert fake.regs[REG_FORCE_CHARGE_W] == 400

    ok_zero, _ = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=0, target_soc_pct=85)
    )
    assert ok_zero is True
    assert fake.regs[REG_FORCE_CHARGE_W] == 0

    ok_default, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, target_soc_pct=85))
    assert ok_default is True
    assert fake.regs[REG_FORCE_CHARGE_W] == 800


@pytest.mark.asyncio
async def test_circuit_breaker_uses_last_attempted_blocks_4th_same_cmd_and_resets_on_new_or_force() -> None:
    """Commit 1 #2: New failing command opens breaker after 3 tries; 4th same cmd does 0 writes; new cmd or force resets."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=2, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    # Start cleanly in DISCHARGE (`_last_applied == DISCHARGE`)
    ok_init, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE), now_mono=100.0)
    assert ok_init is True

    # Firmware now refuses writes to 44003 -> switching to HOLD fails 3 consecutive times (`_last_applied` stays DISCHARGE!)
    fake.ignore_writes_to.add(REG_MAX_DISCHARGE_W)
    cmd_hold = ModeCommand(mode=BatteryMode.HOLD)
    for idx, t in enumerate((200.0, 260.0, 600.0), start=1):
        ok, did_write = await driver.apply_mode(cmd_hold, now_mono=t)
        assert ok is False and did_write is True
        if idx < 3:
            assert driver.drift_circuit_open is False
    assert driver.drift_circuit_open is True

    # 4th call with the SAME failing command within 60m -> MUST NOT reset breaker and MUST do ZERO writes!
    fake.writes.clear()
    ok4, did_write4 = await driver.apply_mode(cmd_hold, now_mono=900.0)
    assert ok4 is False
    assert did_write4 is False
    assert fake.writes == []
    assert driver.drift_circuit_open is True

    # A DIFFERENT command (CHARGE) DOES reset the circuit breaker and writes normally
    ok_charge, did_write_charge = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=90),
        now_mono=910.0,
    )
    assert ok_charge is True and did_write_charge is True
    assert driver.drift_circuit_open is False

    # Trip breaker on HOLD again, then verify `force=True` DOES reset breaker and writes!
    for t in (1000.0, 1060.0, 1400.0):
        await driver.apply_mode(cmd_hold, now_mono=t)
    assert driver.drift_circuit_open is True
    fake.ignore_writes_to.clear()
    ok_forced, did_write_forced = await driver.apply_mode(cmd_hold, force=True, now_mono=1500.0)
    assert ok_forced is True and did_write_forced is True
    assert driver.drift_circuit_open is False


@pytest.mark.asyncio
async def test_commit2_modbus_soc_65535_guard_is_settled_full_drift_reset_sentinel_outage_and_deadband() -> None:
    """Commit 2A: soc_raw=65535 read-back guard, is_settled, full drift reset, sentinel outage, taper deadband."""
    # 1. SocGlitchFilter.is_settled stays False on unconfirmed startup 0% glitch, True once confirmed
    filt = SocGlitchFilter(max_jump_pct=15.0, confirm_reads=3)
    assert filt.is_settled is False
    assert filt.filter(0.0) == 0.0
    assert filt.is_settled is False
    assert filt.filter(55.0) == 55.0
    assert filt.is_settled is True

    # 2. soc_raw=65535 (0xFFFF) during CHARGE read-back with force_mode=0 MUST NOT pass as target_reached!
    fake = _FakeModbusClient()
    fake.regs[REG_BATT_SOC] = 65535
    fake.ignore_writes_to.add(REG_FORCE_MODE)  # force_mode remains 0!
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=1, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    cmd_charge = ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85)
    # Without fallback last_valid_soc -> fails directly
    ok_no_fb, _ = await driver.apply_mode(cmd_charge, now_mono=10.0)
    assert ok_no_fb is False
    # With fallback last_valid_soc=50.0 -> still fails (50% < 85%) instead of using 65535%!
    driver.soc_filter.filter(50.0)
    ok_with_fb, _ = await driver.apply_mode(cmd_charge, force=True, now_mono=20.0)
    assert ok_with_fb is False

    # 3. Successful apply_mode() resets BOTH `_drift_streak` and `_drift_next_retry_mono`!
    fake.ignore_writes_to.clear()
    fake.regs[REG_BATT_SOC] = 50
    driver._drift_streak = 3
    driver._drift_next_retry_mono = 99999.0
    ok_clean, _ = await driver.apply_mode(cmd_charge, force=True, now_mono=30.0)
    assert ok_clean is True
    assert driver._drift_streak == 0
    assert driver._drift_next_retry_mono is None

    # 4. Sentinel ValueError in poll() counts toward check_outage()!
    fake.regs[REG_AC_POWER] = 0x8000
    fake.regs[REG_AC_POWER + 1] = 0x0000  # -2147483648 W sentinel
    driver_outage = MarstekModbusDriver(
        ModbusConfig(dry_run=False, outage_alert_after_s=300, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    with pytest.raises(ValueError, match="Implausible Modbus telemetry sentinel"):
        await driver_outage.poll(now_mono=100.0)
    down1, _ = driver_outage.check_outage(now_mono=200.0)
    assert down1 is False
    with pytest.raises(ValueError, match="Implausible Modbus telemetry sentinel"):
        await driver_outage.poll(now_mono=450.0)
    down2, _ = driver_outage.check_outage(now_mono=450.0)
    assert down2 is True

    # 5. BalanceMonitor taper deadband: alternating 100 W / 75 W resets taper timer (no infinite hang)
    mon = BalanceMonitor(ModbusConfig(balance_taper_w=50, balance_taper_minutes=10))
    assert mon.observe(soc_pct=99.0, ac_power_w=30, now_mono=0.0) is False
    assert mon._taper_since_mono == 0.0
    assert mon.observe(soc_pct=99.0, ac_power_w=100, now_mono=60.0) is False
    assert mon._taper_since_mono == 0.0
    assert mon.observe(soc_pct=99.0, ac_power_w=75, now_mono=120.0) is False  # deadband keeps streak=1!
    assert mon.observe(soc_pct=99.0, ac_power_w=100, now_mono=180.0) is False  # streak hits 2 -> resets!
    assert mon._taper_since_mono is None


@pytest.mark.asyncio
async def test_export_mode_modbus_write_sequence_readback_and_min_soc_reset() -> None:
    """EXPORT writes 42021 before 42010=2, verifies read-back, accepts min-SoC auto-stop, and exits cleanly."""
    fake = _FakeModbusClient()
    fake.regs[REG_BATT_SOC] = 75
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=2, inter_request_delay_ms=0),
        BatteryConfig(min_soc_pct=12.0, max_discharge_w=800),
        client=fake,
    )

    # 1. MOD-05 & MOD-06: Enter EXPORT at 650 W -> restores 44003=800, enables 42000=0x55AA first, writes 42021=650, 42011=12, 42010=2 LAST
    fake.regs[REG_BATT_SOC] = 22
    ok, did_write = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.EXPORT, discharge_power_w=650, target_soc_pct=12, reason="Peak export")
    )
    assert ok is True
    assert did_write is True
    assert fake.writes == [
        (REG_MAX_DISCHARGE_W, 800),
        (REG_RS485_CONTROL, RS485_ENABLE),
        (REG_FORCE_DISCHARGE_W, 650),
        (REG_TARGET_SOC, 12),
        (REG_FORCE_MODE, FORCE_MODE_DISCHARGE),
    ]

    # 2. Auto-reset of 42010 -> 0 at min_soc_pct (12%) is NOT treated as drift!
    fake.regs[REG_BATT_SOC] = 12
    fake.regs[REG_FORCE_MODE] = FORCE_MODE_STOP
    tel = await driver.poll(now_mono=100.0)
    assert tel.force_discharge_power_reg == 650
    assert driver.consume_drift() is False

    # 3. Leaving EXPORT to HOLD writes 42010=0 BEFORE 42000=0x55BB
    fake.regs[REG_BATT_SOC] = 60
    fake.regs[REG_FORCE_MODE] = FORCE_MODE_DISCHARGE
    fake.writes.clear()
    ok_exit, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD), force=True)
    assert ok_exit is True
    idx_42010 = next(i for i, (addr, val) in enumerate(fake.writes) if addr == REG_FORCE_MODE and val == FORCE_MODE_STOP)
    idx_42000 = next(i for i, (addr, val) in enumerate(fake.writes) if addr == REG_RS485_CONTROL and val == RS485_DISABLE)
    assert idx_42010 < idx_42000


@pytest.mark.asyncio
async def test_pr2_mod01_mod03_mod04_and_safety_hardening() -> None:
    """PR 2: MOD-01 _apply_lock, MOD-03 breaker ignores 1% target_soc wiggle, MOD-04 Gen3 34002 x0.1%, M4 NaN SoC."""
    # 1. MOD-04: Gen 3 register 34002 returns 0.1% precision (524 -> 52.4%)
    fake_gen3 = _FakeModbusClient()
    fake_gen3.regs[REG_BATT_SOC_GEN3] = 524
    driver_gen3 = MarstekModbusDriver(
        ModbusConfig(dry_run=False, soc_register_mode="gen3_34002", readback_delay_s=0.0, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake_gen3,
    )
    tel_gen3 = await driver_gen3.poll()
    assert tel_gen3.soc_raw_pct == pytest.approx(52.4)

    # 2. MOD-03: 1% target_soc_pct shift on same failing CHARGE mode MUST NOT reset drift circuit breaker!
    fake_bad = _FakeModbusClient(ignore_writes_to={REG_FORCE_MODE})
    driver_bad = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=1, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake_bad,
    )
    for step in range(3):
        ok, _ = await driver_bad.apply_mode(
            ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85),
            now_mono=100.0 + step * 10.0,
        )
        assert ok is False
    assert driver_bad.drift_circuit_open is True
    fake_bad.writes.clear()
    # Target shifts from 85% to 86% (same CHARGE mode) -> breaker MUST stay OPEN and write NOTHING!
    ok_wiggle, wrote_wiggle = await driver_bad.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=86),
        now_mono=200.0,
    )
    assert ok_wiggle is False and wrote_wiggle is False
    assert fake_bad.writes == []
    assert driver_bad.drift_circuit_open is True

    # 3. M4: SocGlitchFilter rejects NaN/Inf cleanly
    sf = SocGlitchFilter()
    assert sf.filter(float("nan")) == 0.0
    assert sf.filter(60.0) == 60.0
    assert sf.filter(float("inf")) == 60.0
    assert sf.consume_glitches_suppressed() == 2


@pytest.mark.asyncio
async def test_gen3_register_map_reads_scaling_and_readback_glitch_filter() -> None:
    """Verify Marstek Venus E 3.0 Gen 3 telemetry registers, int16/0.1A/0.1% scaling, no gap reads, and read-back SoC filter."""
    fake = _FakeModbusClient()
    fake.regs[REG_BATT_POWER_DC] = (-750) & 0xFFFF   # 30001: -750 W (int16)
    fake.regs[REG_AC_POWER] = 800                    # 30006: +800 W (evcc convention: + discharge)
    fake.regs[REG_BATT_VOLTAGE] = 5285               # 30100: 52.85 V (uint16 * 0.01 V)
    fake.regs[REG_BATT_CURRENT] = (-145) & 0xFFFF    # 30101: -14.5 A (int16 * 0.1 A)
    fake.regs[REG_AC_VOLTAGE] = 2314                 # 32200: 231.4 V (uint16 * 0.1 V)
    fake.regs[REG_BATT_SOC_GEN3] = 543               # 34002: 54.3 % (uint16 * 0.1 %)
    fake.regs[REG_INVERTER_STATE] = 3                # 35100: discharge

    driver = MarstekModbusDriver(
        ModbusConfig(
            dry_run=False,
            soc_register_mode="gen3_34002",
            ac_power_invert_sign=True,
            readback_delay_s=0.0,
            inter_request_delay_ms=0,
        ),
        BatteryConfig(),
        client=fake,
    )
    tel = await driver.poll(now_mono=10.0)

    # Verify exact Gen 3 addresses and scaling
    assert REG_BATT_POWER_DC == 30001
    assert REG_AC_POWER == 30006
    assert REG_BATT_VOLTAGE == 30100
    assert REG_BATT_CURRENT == 30101
    assert REG_BATT_SOC_GEN3 == 34002
    assert tel.battery_power_dc_w == -750
    assert tel.ac_power_w == -800  # inverted from +800 W to VenusPilot convention (- = discharge)
    assert tel.battery_voltage_v == pytest.approx(52.85)
    assert tel.battery_current_a == pytest.approx(-14.5)
    assert tel.ac_voltage_v == pytest.approx(231.4)
    assert tel.soc_raw_pct == pytest.approx(54.3)
    assert tel.inverter_state == 3

    # Verify strictly split Gen 3 reads with zero legacy gap reads (no 32100..32104 or 32201..32203)
    read_addrs = {addr for addr, _cnt in fake.reads}
    assert {30001, 30006, 30100, 32200, 33000, 34002, 35100}.issubset(read_addrs)
    assert 32100 not in read_addrs
    assert 32202 not in read_addrs
    assert (30100, 2) in fake.reads
    assert (32200, 1) in fake.reads

    # Verify read-back passes SoC through soc_filter (one-off BMS 0% glitch does NOT falsely accept EXPORT cutoff!)
    fake.regs[REG_BATT_SOC_GEN3] = 0
    fake.ignore_writes_to.add(REG_FORCE_MODE)  # 42010 stays 0
    driver.cfg = driver.cfg.model_copy(update={"readback_retries": 1})
    ok, _ = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.EXPORT, discharge_power_w=800, target_soc_pct=12),
        now_mono=20.0,
    )
    assert ok is False
    assert driver.soc_filter.last_valid_soc == pytest.approx(54.3)


@pytest.mark.asyncio
async def test_sign_mismatch_detection_between_30006_and_35100(caplog) -> None:
    """Warn once when reg 30006 AC power sign contradicts reg 35100 inverter_state (charge/discharge)."""
    fake = _FakeModbusClient()
    fake.regs[REG_INVERTER_STATE] = 3  # 3 = discharging
    fake.regs[REG_AC_POWER] = 750      # +750 W while discharging -> sign mismatch if ac_power_invert_sign=False!
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=True, ac_power_invert_sign=False, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    with caplog.at_level("WARNING", logger="venuspilot.modbus"):
        await driver.poll(now_mono=10.0)
        await driver.poll(now_mono=40.0)  # Second poll must NOT spam duplicate warning
    assert driver.sign_mismatch_detected is True
    mismatch_logs = [r for r in caplog.records if "sign mismatch" in r.message.lower()]
    assert len(mismatch_logs) == 1

    # Once sign matches (e.g. inverted properly -> -750 W while discharging), flag clears cleanly
    driver.cfg = driver.cfg.model_copy(update={"ac_power_invert_sign": True})
    await driver.poll(now_mono=70.0)
    assert driver.sign_mismatch_detected is False


@pytest.mark.asyncio
async def test_hold_pv_passthrough_uses_ram_standby_without_touching_eeprom() -> None:
    """HOLD with block_pv_charge=True writes only RAM 42000/42010 and skips EEPROM 44002/44003 on exit."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(
            dry_run=False,
            neutral_strategy=NeutralStrategy.MAX_DISCHARGE_ZERO,
            readback_delay_s=0.0,
            inter_request_delay_ms=0,
        ),
        BatteryConfig(),
        client=fake,
    )
    # 1. Start in normal HOLD (44002=800, 44003=0)
    ok0, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD, block_pv_charge=False))
    assert ok0 is True
    assert fake.regs[REG_MAX_DISCHARGE_W] == 0

    # 2. Switch to HOLD (block_pv_charge=True): ONLY writes RAM 42000=0x55AA (42010 is already 0!)
    fake.writes.clear()
    ok1, wrote1 = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD, block_pv_charge=True))
    assert ok1 is True and wrote1 is True
    written_addrs_enter = {addr for addr, _ in fake.writes}
    assert REG_RS485_CONTROL in written_addrs_enter
    assert REG_MAX_CHARGE_W not in written_addrs_enter
    assert REG_MAX_DISCHARGE_W not in written_addrs_enter

    # 3. Return to normal HOLD (block_pv_charge=False): ONLY writes RAM 42000=0x55BB (zero EEPROM writes!)
    fake.writes.clear()
    ok2, wrote2 = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD, block_pv_charge=False))
    assert ok2 is True and wrote2 is True
    written_addrs_exit = {addr for addr, _ in fake.writes}
    assert written_addrs_exit == {REG_RS485_CONTROL}
    assert REG_MAX_CHARGE_W not in written_addrs_exit
    assert REG_MAX_DISCHARGE_W not in written_addrs_exit


# ---------------------------------------------------------------------------
# Audit hardening tests (DRV-01 .. DRV-08 + concurrency + state-machine fuzzer)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_drv01_incremental_target_soc_and_power_change_rewrites_42010_last() -> None:
    """DRV-01: On Gen 3 firmware, writing 42011 resets 42010 -> 0; incremental updates MUST re-assert 42010 last."""
    from venuspilot.adapters.batteries.marstek_venus_e3.driver import EEPROM_REGISTERS

    class _Gen3QuirkClient(_FakeModbusClient):
        async def write_register(self, address: int, value: int, device_id: int = 1) -> _FakeResp:
            res = await super().write_register(address, value, device_id=device_id)
            if address == REG_TARGET_SOC:
                # Real Marstek Gen 3 firmware quirk: writing 42011 temporarily resets 42010 to 0!
                self.regs[REG_FORCE_MODE] = FORCE_MODE_STOP
            return res

    fake = _Gen3QuirkClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=1, inter_request_delay_ms=0),
        BatteryConfig(max_charge_w=2500, max_discharge_w=1200),
        client=fake,
    )
    await driver.poll()
    ok1, _ = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=1500, target_soc_pct=70)
    )
    assert ok1 is True
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_CHARGE
    driver.consume_modbus_stats()

    # 1. Incremental target_soc update (70% -> 85%): MUST write 42011=85 then 42010=1 on attempt 1 (0 EEPROM writes!)
    fake.writes.clear()
    ok2, wrote2 = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=1500, target_soc_pct=85)
    )
    assert ok2 is True and wrote2 is True
    assert fake.writes == [(REG_TARGET_SOC, 85), (REG_FORCE_MODE, FORCE_MODE_CHARGE)]
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_CHARGE
    st = driver.consume_modbus_stats()
    assert st["writes"] == 2 and st["eeprom_writes"] == 0 and st["ram_writes"] == 2
    assert st["readback_errors"] == 0

    # 2. Incremental 2-tier power update (1500 W -> 2500 W): MUST write 42020=2500 then 42010=1 (0 EEPROM writes!)
    fake.writes.clear()
    ok3, wrote3 = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=2500, target_soc_pct=85)
    )
    assert ok3 is True and wrote3 is True
    assert fake.writes == [(REG_FORCE_CHARGE_W, 2500), (REG_FORCE_MODE, FORCE_MODE_CHARGE)]
    assert not any(addr in EEPROM_REGISTERS for addr, _ in fake.writes)


@pytest.mark.asyncio
async def test_drv02_v150_ram_drift_and_readback_retry_preserve_eeprom_registers() -> None:
    """DRV-02: V150 RAM Force-Mode drop (42010 -> 0) and read-back retry MUST spare matching EEPROM registers."""
    from venuspilot.adapters.batteries.marstek_venus_e3.driver import EEPROM_REGISTERS

    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=2, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    await driver.poll(now_mono=10.0)
    cmd = ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85)
    ok, _ = await driver.apply_mode(cmd, now_mono=10.0)
    assert ok is True
    driver.consume_modbus_stats()

    # 1. Simulate V150 firmware dropping RAM 42010 -> 0 while EEPROM 44002=800 is untouched
    fake.regs[REG_FORCE_MODE] = FORCE_MODE_STOP
    await driver.poll(now_mono=40.0)
    assert driver.consume_drift() is True
    assert driver.last_verified_registers == {}

    fake.writes.clear()
    ok_rec, wrote_rec = await driver.apply_mode(cmd, now_mono=41.0)
    assert ok_rec is True and wrote_rec is True
    assert not any(addr in EEPROM_REGISTERS for addr, _ in fake.writes)
    st = driver.consume_modbus_stats()
    assert st["eeprom_writes"] == 0
    assert st["ram_writes"] > 0
    assert st["drift_events"] == 1

    # 2. Simulate 1st attempt read-back mismatch on RAM 42010 only -> 2nd attempt MUST NOT rewrite EEPROM 44002!
    class _DropFirstForceClient(_FakeModbusClient):
        def __init__(self) -> None:
            super().__init__()
            self.drop_once = True

        async def write_register(self, address: int, value: int, device_id: int = 1) -> _FakeResp:
            res = await super().write_register(address, value, device_id=device_id)
            if address == REG_FORCE_MODE and value == FORCE_MODE_CHARGE and self.drop_once:
                self.drop_once = False
                self.regs[REG_FORCE_MODE] = FORCE_MODE_STOP
            return res

    fake2 = _DropFirstForceClient()
    driver2 = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=2, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake2,
    )
    # Seed EEPROM 44002=800 via poll first
    await driver2.poll(now_mono=10.0)
    fake2.writes.clear()
    ok_r, _ = await driver2.apply_mode(cmd, now_mono=20.0)
    assert ok_r is True
    assert not any(addr in EEPROM_REGISTERS for addr, _ in fake2.writes)
    st2 = driver2.consume_modbus_stats()
    assert st2["eeprom_writes"] == 0
    assert st2["readback_errors"] == 1


@pytest.mark.asyncio
async def test_drv03_write_exception_and_timeout_open_circuit_breaker_and_clear_cache() -> None:
    """DRV-03: Modbus write resp.isError() / TimeoutError counts toward 3-failure 60m breaker & clears cache."""
    import asyncio

    class _ErrResp:
        registers: list[int] = []

        def isError(self) -> bool:  # noqa: N802
            return True

    class _FailWriteClient(_FakeModbusClient):
        def __init__(self) -> None:
            super().__init__()
            self.return_error_on: set[int] = set()
            self.cancel_on: int | None = None

        async def write_register(self, address: int, value: int, device_id: int = 1) -> _FakeResp:
            if self.cancel_on == address:
                self.cancel_on = None
                raise asyncio.CancelledError()
            if address in self.return_error_on:
                return _ErrResp()  # type: ignore[return-value]
            return await super().write_register(address, value, device_id=device_id)

    fake = _FailWriteClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=1, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    await driver.poll(now_mono=10.0)
    fake.return_error_on.add(REG_FORCE_MODE)
    cmd = ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85)

    # 3 consecutive write IOErrors MUST trip the 60m drift circuit breaker!
    for i, t in enumerate((100.0, 140.0, 200.0), start=1):
        with pytest.raises(IOError):
            await driver.apply_mode(cmd, now_mono=t)
        assert driver.last_verified_registers == {}
        assert driver.drift_circuit_open is (i >= 3)

    assert driver.consume_drift_circuit_alert() is True
    st = driver.consume_modbus_stats()
    assert st["write_errors"] == 3

    # 4th call within 60m is suppressed cleanly with 0 writes (no exception!)
    fake.writes.clear()
    ok4, wrote4 = await driver.apply_mode(cmd, now_mono=300.0)
    assert ok4 is False and wrote4 is False
    assert fake.writes == []

    # CancelledError mid-write clears cache & closes socket without tripping circuit breaker
    driver.reset_drift_circuit_breaker()
    fake.return_error_on.clear()
    fake.connected = True
    await driver.poll(now_mono=400.0)
    fake.cancel_on = REG_TARGET_SOC
    with pytest.raises(asyncio.CancelledError):
        await driver.apply_mode(
            ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=90),
            now_mono=410.0,
        )
    assert driver.last_verified_registers == {}
    assert fake.connected is False
    assert driver.drift_circuit_open is False


@pytest.mark.asyncio
async def test_drv04_hard_asyncio_timeout_releases_lock_and_validates_uint16() -> None:
    """DRV-04: Hung connect/read/write hits asyncio.wait_for bound and releases _lock; out-of-range uint16 rejected."""
    import asyncio

    class _HungClient(_FakeModbusClient):
        def __init__(self, hang_op: str) -> None:
            super().__init__()
            self.hang_op = hang_op
            if hang_op == "connect":
                self.connected = False

        async def connect(self) -> bool:
            if self.hang_op == "connect":
                await asyncio.sleep(10.0)
            return await super().connect()

        async def read_holding_registers(self, address: int, count: int = 1, device_id: int = 1) -> _FakeResp:
            if self.hang_op == "read":
                await asyncio.sleep(10.0)
            return await super().read_holding_registers(address, count=count, device_id=device_id)

        async def write_register(self, address: int, value: int, device_id: int = 1) -> _FakeResp:
            if self.hang_op == "write":
                await asyncio.sleep(10.0)
            return await super().write_register(address, value, device_id=device_id)

    # Use minimal valid timeout_s=0.6 -> hard wait_for bound = 1.1s (or override _op_timeout_s via small timeout)
    for op in ("connect", "read", "write"):
        fake = _HungClient(op)
        driver = MarstekModbusDriver(
            ModbusConfig(dry_run=False, timeout_s=0.6, readback_delay_s=0.0, inter_request_delay_ms=0),
            BatteryConfig(),
            client=fake,
        )
        # Override timeout to 0.05s via monkey-attribute on cfg for fast test execution
        driver.cfg = ModbusConfig.model_construct(**{**driver.cfg.model_dump(), "timeout_s": 0.05})
        # _op_timeout_s has floor 0.5s -> still finishes well under 1s
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            if op == "write":
                await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD))
            else:
                await driver.poll()
        assert driver._lock.locked() is False
        assert fake.close_calls >= 1

    # uint16 bounds guard in _write_reg
    fake_ok = _FakeModbusClient()
    drv_ok = MarstekModbusDriver(ModbusConfig(dry_run=False), BatteryConfig(), client=fake_ok)
    with pytest.raises(ValueError, match="uint16"):
        await drv_ok._write_reg(REG_FORCE_CHARGE_W, -1)
    with pytest.raises(ValueError, match="uint16"):
        await drv_ok._write_reg(REG_FORCE_CHARGE_W, 70000)


@pytest.mark.asyncio
async def test_drv05_ota_inverter_state_5_suppresses_writes_and_drift_without_breaker() -> None:
    """DRV-05: Inverter OTA state (35100 == 5) defers writes & drift checks safely without tripping circuit breaker."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    await driver.poll(now_mono=10.0)
    ok0, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.DISCHARGE), now_mono=10.0)
    assert ok0 is True

    # Inverter enters OTA (35100 == 5) and temporarily changes 44003 -> 0
    fake.regs[REG_INVERTER_STATE] = 5
    fake.regs[REG_MAX_DISCHARGE_W] = 0
    await driver.poll(now_mono=40.0)
    assert driver.ota_active is True
    assert driver.consume_drift() is False

    # apply_mode during OTA returns (False, False) with 0 writes and does NOT open circuit breaker
    fake.writes.clear()
    for t in (50.0, 60.0, 70.0, 80.0):
        ok_ota, wrote_ota = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD), now_mono=t)
        assert ok_ota is False and wrote_ota is False
    assert fake.writes == []
    assert driver.drift_circuit_open is False

    # Inverter exits OTA -> normal writes resume immediately
    fake.regs[REG_INVERTER_STATE] = 1
    await driver.poll(now_mono=100.0)
    assert driver.ota_active is False
    ok_after, wrote_after = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD), now_mono=105.0)
    assert ok_after is True and wrote_after is True


@pytest.mark.asyncio
async def test_drv06_extended_poll_sentinels_zero_batt_v_dc_power_ac_voltage_and_counter_drop() -> None:
    """DRV-06: Rejects dead-BMS 0.00V, DC int16 sentinel, >350V AC, and sudden 0.0/0.0 kWh counter drop."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=True, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    # 1. Valid baseline poll establishes counters (123.45 / 100.00 kWh)
    tel_ok = await driver.poll(now_mono=10.0)
    assert tel_ok.battery_voltage_v == pytest.approx(51.20)

    # 2. Dead BMS bus: batt_v = 0.00 V
    fake.regs[REG_BATT_VOLTAGE] = 0
    with pytest.raises(ValueError, match="Implausible Modbus telemetry sentinel"):
        await driver.poll(now_mono=40.0)
    fake.regs[REG_BATT_VOLTAGE] = 5120

    # 3. DC power sentinel: 0x8000 = -32768 W on 30001
    fake.regs[REG_BATT_POWER_DC] = 0x8000
    with pytest.raises(ValueError, match="Implausible Modbus telemetry sentinel"):
        await driver.poll(now_mono=70.0)
    fake.regs[REG_BATT_POWER_DC] = 0

    # 4. AC voltage sentinel: 0xFFFF = 6553.5 V on 32200
    fake.regs[REG_AC_VOLTAGE] = 0xFFFF
    with pytest.raises(ValueError, match="Implausible Modbus telemetry sentinel"):
        await driver.poll(now_mono=100.0)
    fake.regs[REG_AC_VOLTAGE] = 2305

    # 5. Sudden cumulative kWh drop to 0.0 / 0.0 after seeing 123.45 / 100.00 kWh
    fake.regs[REG_TOTAL_CHARGE_KWH + 1] = 0
    fake.regs[REG_TOTAL_DISCHARGE_KWH + 1] = 0
    with pytest.raises(ValueError, match="Implausible Modbus telemetry sentinel"):
        await driver.poll(now_mono=130.0)

    st = driver.consume_modbus_stats()
    assert st["poll_errors"] == 4


@pytest.mark.asyncio
async def test_drv07_target_cutoff_satisfied_ignores_2tier_power_change_at_target_soc() -> None:
    """DRV-07: Changing 2-tier charge/export wattage while already stopped at target_soc does 0 writes."""
    fake = _FakeModbusClient(auto_reset_force_at_target=True)
    fake.regs[REG_BATT_SOC] = 85
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, inter_request_delay_ms=0),
        BatteryConfig(max_charge_w=2500, max_discharge_w=1200),
        client=fake,
    )
    await driver.poll(now_mono=10.0)
    ok1, _ = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=2500, target_soc_pct=85),
        now_mono=15.0,
    )
    assert ok1 is True
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_STOP

    # Next quarter shifts charge power 2500 W -> 1500 W with SAME target_soc=85% -> MUST do 0 writes!
    fake.writes.clear()
    ok2, wrote2 = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=1500, target_soc_pct=85),
        now_mono=915.0,
    )
    assert ok2 is True and wrote2 is False
    assert fake.writes == []

    # Increasing target_soc 85% -> 95% DOES resume charging!
    ok3, wrote3 = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=1500, target_soc_pct=95),
        now_mono=930.0,
    )
    assert ok3 is True and wrote3 is True
    assert fake.regs[REG_TARGET_SOC] == 95
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_CHARGE


@pytest.mark.asyncio
async def test_legacy_rs485_after_force_mode_order_across_all_modes() -> None:
    """Verify `enable_rs485_before_force_mode=False` writes 42010 before 42000=0x55AA for CHARGE/EXPORT/FORCE_STANDBY."""
    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(
            dry_run=False,
            readback_delay_s=0.0,
            inter_request_delay_ms=0,
            enable_rs485_before_force_mode=False,
            neutral_strategy=NeutralStrategy.FORCE_STANDBY,
        ),
        BatteryConfig(),
        client=fake,
    )
    # CHARGE
    ok_c, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85))
    assert ok_c is True
    addrs_c = [a for a, _ in fake.writes]
    assert addrs_c.index(REG_FORCE_MODE) < addrs_c.index(REG_RS485_CONTROL)
    assert addrs_c.index(REG_TARGET_SOC) < addrs_c.index(REG_FORCE_MODE)

    # EXPORT
    fake.writes.clear()
    ok_e, _ = await driver.apply_mode(
        ModeCommand(mode=BatteryMode.EXPORT, discharge_power_w=600, target_soc_pct=20), force=True
    )
    assert ok_e is True
    addrs_e = [a for a, _ in fake.writes]
    assert addrs_e.index(REG_FORCE_MODE) < addrs_e.index(REG_RS485_CONTROL)
    assert addrs_e.index(REG_TARGET_SOC) < addrs_e.index(REG_FORCE_MODE)

    # HOLD (FORCE_STANDBY)
    fake.writes.clear()
    ok_h, _ = await driver.apply_mode(ModeCommand(mode=BatteryMode.HOLD), force=True)
    assert ok_h is True
    assert fake.writes == [(REG_FORCE_MODE, FORCE_MODE_STOP), (REG_RS485_CONTROL, RS485_ENABLE)]


@pytest.mark.asyncio
async def test_concurrent_poll_and_overlapping_apply_mode_ev_pause_serialization() -> None:
    """MOD-01: Overlapping apply_mode(CHARGE) + poll() + urgent apply_mode(EV_PAUSE) serialize cleanly."""
    import asyncio

    fake = _FakeModbusClient()
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.05, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    await driver.poll()

    t_charge = asyncio.create_task(
        driver.apply_mode(ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=800, target_soc_pct=85))
    )
    await asyncio.sleep(0.01)  # Wait until CHARGE is inside readback_delay_s
    t_poll = asyncio.create_task(driver.poll())
    t_ev = asyncio.create_task(driver.apply_mode(ModeCommand(mode=BatteryMode.EV_PAUSE)))

    (ok_c, _), tel_p, (ok_ev, _) = await asyncio.gather(t_charge, t_poll, t_ev)
    assert ok_c is True
    assert ok_ev is True
    assert tel_p.soc_filtered_pct == 50.0
    assert driver.consume_drift() is False
    assert fake.regs[REG_MAX_DISCHARGE_W] == 0
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_STOP


@pytest.mark.asyncio
async def test_uint32_energy_counter_high_word_rollover_and_int16_boundaries() -> None:
    """Verify uint32 high-word rollover (>655.35 kWh) and signed int16 power/current boundaries."""
    fake = _FakeModbusClient()
    # 1 * 65536 + 1000 = 66536 -> 665.36 kWh
    fake.regs[REG_TOTAL_CHARGE_KWH] = 1
    fake.regs[REG_TOTAL_CHARGE_KWH + 1] = 1000
    # 2 * 65536 + 500 = 131572 -> 1315.72 kWh
    fake.regs[REG_TOTAL_DISCHARGE_KWH] = 2
    fake.regs[REG_TOTAL_DISCHARGE_KWH + 1] = 500
    fake.regs[REG_AC_POWER] = (-2500) & 0xFFFF
    fake.regs[REG_BATT_POWER_DC] = (-2650) & 0xFFFF
    fake.regs[REG_BATT_CURRENT] = (-512) & 0xFFFF  # -51.2 A

    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=True, ac_power_invert_sign=False, inter_request_delay_ms=0),
        BatteryConfig(),
        client=fake,
    )
    tel = await driver.poll()
    assert tel.total_charge_kwh == pytest.approx(665.36)
    assert tel.total_discharge_kwh == pytest.approx(1315.72)
    assert tel.ac_power_w == -2500
    assert tel.battery_power_dc_w == -2650
    assert tel.battery_current_a == pytest.approx(-51.2)


@pytest.mark.asyncio
async def test_drv08_probe_battery_cli_inter_request_pause_and_restore(monkeypatch, tmp_path) -> None:
    """DRV-08: _cmd_probe_modbus pauses between writes and restores original registers even on error."""
    import asyncio
    from venuspilot.core import cli as cli_mod

    fake = _FakeModbusClient()
    fake.regs[REG_MAX_DISCHARGE_W] = 1200
    fake.regs[REG_RS485_CONTROL] = RS485_DISABLE
    fake.regs[REG_FORCE_MODE] = FORCE_MODE_STOP

    pauses = 0
    real_sleep = asyncio.sleep

    async def _fast_sleep(_s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(cli_mod.asyncio, "sleep", _fast_sleep)

    orig_init = MarstekModbusDriver.__init__

    def _patched_init(self, modbus_cfg, battery_cfg, *, client=None):
        orig_init(self, modbus_cfg, battery_cfg, client=fake)

    orig_pause = MarstekModbusDriver._inter_request_pause

    async def _counting_pause(self) -> None:
        nonlocal pauses
        pauses += 1
        await orig_pause(self)

    monkeypatch.setattr(MarstekModbusDriver, "__init__", _patched_init)
    monkeypatch.setattr(MarstekModbusDriver, "_inter_request_pause", _counting_pause)

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        "battery:\n  type: marstek_venus_e3\n  driver:\n    host: 127.0.0.1\n    inter_request_delay_ms: 0\n",
        encoding="utf-8",
    )
    rc = await cli_mod._cmd_probe_modbus(
        config_path=str(cfg_path),
        test_neutral=True,
        test_charge_order=True,
    )
    assert rc == 0
    assert pauses > 10
    # Original registers restored cleanly!
    assert fake.regs[REG_MAX_DISCHARGE_W] == 1200
    assert fake.regs[REG_RS485_CONTROL] == RS485_DISABLE
    assert fake.regs[REG_FORCE_MODE] == FORCE_MODE_STOP


@pytest.mark.asyncio
async def test_modbus_driver_state_machine_fuzzer_200_steps() -> None:
    """Deterministic 200-step state-machine fuzzer verifying register truth, EEPROM sparing, and safety invariants."""
    import random
    from venuspilot.adapters.batteries.marstek_venus_e3.driver import EEPROM_REGISTERS

    class _RealisticGen3Client(_FakeModbusClient):
        async def write_register(self, address: int, value: int, device_id: int = 1) -> _FakeResp:
            res = await super().write_register(address, value, device_id=device_id)
            if address == REG_TARGET_SOC:
                self.regs[REG_FORCE_MODE] = FORCE_MODE_STOP
            return res

    rng = random.Random(20261229)
    fake = _RealisticGen3Client(auto_reset_force_at_target=True)
    driver = MarstekModbusDriver(
        ModbusConfig(dry_run=False, readback_delay_s=0.0, readback_retries=2, inter_request_delay_ms=0),
        BatteryConfig(min_soc_pct=15.0, max_soc_pct=100.0, max_charge_w=2500, max_discharge_w=1200),
        client=fake,
    )
    t_mono = 100.0
    await driver.poll(now_mono=t_mono)

    v150_drops = 0
    v150_eeprom_writes = 0
    soc = 50

    for step in range(200):
        t_mono += 30.0
        # Smooth SoC random walk within [15, 100]
        soc = max(15, min(100, soc + rng.randint(-6, 6)))
        fake.regs[REG_BATT_SOC] = soc

        event = rng.random()
        if event < 0.08:
            # Transient BMS 0% glitch during poll -> must be filtered cleanly
            fake.regs[REG_BATT_SOC] = 0
            tel = await driver.poll(now_mono=t_mono)
            assert tel.soc_filtered_pct >= 15.0
            fake.regs[REG_BATT_SOC] = soc
            continue
        if event < 0.14:
            # Random TCP disconnect
            fake.connected = False

        # Pick random mode command across all 5 modes + PV passthrough
        choice = rng.choice(["HOLD", "HOLD_PV", "DISCHARGE", "CHARGE", "EXPORT", "EV_PAUSE"])
        if choice == "HOLD":
            cmd = ModeCommand(mode=BatteryMode.HOLD, block_pv_charge=False)
        elif choice == "HOLD_PV":
            cmd = ModeCommand(mode=BatteryMode.HOLD, block_pv_charge=True)
        elif choice == "DISCHARGE":
            cmd = ModeCommand(mode=BatteryMode.DISCHARGE)
        elif choice == "EV_PAUSE":
            cmd = ModeCommand(mode=BatteryMode.EV_PAUSE)
        elif choice == "CHARGE":
            cmd = ModeCommand(
                mode=BatteryMode.CHARGE,
                charge_power_w=rng.choice([800, 1500, 2500]),
                target_soc_pct=rng.choice([70, 85, 100]),
            )
        else:
            cmd = ModeCommand(
                mode=BatteryMode.EXPORT,
                discharge_power_w=rng.choice([600, 1200]),
                target_soc_pct=rng.choice([15, 30]),
            )

        ok, _ = await driver.apply_mode(cmd, now_mono=t_mono)
        assert ok is True, f"Step {step} failed for {cmd}"

        # Invariant: repeating identical command immediately MUST perform 0 writes
        fake.writes.clear()
        ok_rep, wrote_rep = await driver.apply_mode(cmd, now_mono=t_mono + 1.0)
        assert ok_rep is True and wrote_rep is False
        assert fake.writes == []

        # Simulate V150 RAM Force-Mode drop during active CHARGE (when well below target SoC)
        if cmd.mode == BatteryMode.CHARGE and soc <= cmd.target_soc_pct - 10 and rng.random() < 0.35:
            v150_drops += 1
            fake.regs[REG_FORCE_MODE] = FORCE_MODE_STOP
            await driver.poll(now_mono=t_mono + 15.0)
            assert driver.consume_drift() is True
            fake.writes.clear()
            ok_rec, wrote_rec = await driver.apply_mode(cmd, now_mono=t_mono + 16.0)
            assert ok_rec is True and wrote_rec is True
            v150_eeprom_writes += sum(1 for a, _ in fake.writes if a in EEPROM_REGISTERS)

    assert v150_drops >= 3
    assert v150_eeprom_writes == 0
    assert driver.drift_circuit_open is False
