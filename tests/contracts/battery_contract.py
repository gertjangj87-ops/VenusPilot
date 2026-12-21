"""Reusable contract test suite for any `BatteryDriver` adapter.

Every community battery driver PR should subclass `BatteryDriverContractTests`
and implement `make_driver(self, *, dry_run: bool)` to automatically verify all
core safety invariants (Shadow Mode, write-on-change, SoC bounds, clean close).
"""

from __future__ import annotations

import math

import pytest

from venuspilot.adapters.batteries.base import BatteryCapabilities, BatteryDriver
from venuspilot.core.models import BatteryMode
from venuspilot.core.safety import ModeCommand


class BatteryDriverContractTests:
    """Base contract suite inherited by battery adapter test classes."""

    def make_driver(self, *, dry_run: bool) -> BatteryDriver:
        raise NotImplementedError("Subclasses must return a configured BatteryDriver instance")

    def test_contract_implements_protocol_and_capabilities(self) -> None:
        driver = self.make_driver(dry_run=True)
        assert isinstance(driver, BatteryDriver)
        assert isinstance(driver.capabilities, BatteryCapabilities)
        assert driver.capabilities.min_power_step_w >= 1

    @pytest.mark.asyncio
    async def test_contract_shadow_mode_performs_zero_hardware_writes(self) -> None:
        driver = self.make_driver(dry_run=True)
        try:
            for cmd in (
                ModeCommand(mode=BatteryMode.HOLD, reason="contract hold"),
                ModeCommand(mode=BatteryMode.CHARGE, charge_power_w=500, target_soc_pct=85, reason="contract charge"),
                ModeCommand(mode=BatteryMode.DISCHARGE, reason="contract discharge"),
                ModeCommand(mode=BatteryMode.EV_PAUSE, reason="contract ev"),
            ):
                ok, did_write = await driver.apply_mode(cmd)
                assert ok is True
                assert did_write is False
            assert driver.consume_write_register_calls() == 0
        finally:
            await driver.close()

    @pytest.mark.asyncio
    async def test_contract_poll_returns_valid_telemetry_and_write_on_change(self) -> None:
        driver = self.make_driver(dry_run=False)
        try:
            tel = await driver.poll(now_mono=10.0)
            assert tel.timestamp.tzinfo is not None
            assert 0.0 <= tel.soc_raw_pct <= 100.0
            assert 0.0 <= tel.soc_filtered_pct <= 100.0
            assert math.isfinite(tel.battery_voltage_v)
            assert math.isfinite(tel.ac_voltage_v)
            assert driver.uptime_pct > 0.0

            # First apply writes; identical second apply is skipped (write-on-change)
            cmd = ModeCommand(mode=BatteryMode.HOLD, reason="contract hold")
            ok1, wrote1 = await driver.apply_mode(cmd)
            assert ok1 is True
            assert wrote1 is True

            ok2, wrote2 = await driver.apply_mode(cmd)
            assert ok2 is True
            assert wrote2 is False

            down, _ = driver.check_outage(now_mono=20.0)
            assert down is False
        finally:
            await driver.close()
