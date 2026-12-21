"""Reusable contract test suite for any `MeterProvider` adapter."""

from __future__ import annotations

import math

import pytest

from venuspilot.adapters.meters.base import MeterProvider
from venuspilot.core.models import MeterReading


class MeterProviderContractTests:
    """Base contract suite inherited by smart-meter provider test classes."""

    async def read_sample_meter(self) -> tuple[MeterProvider, MeterReading]:
        raise NotImplementedError("Subclasses must return `(provider, reading)`")

    @pytest.mark.asyncio
    async def test_contract_meter_reading_is_finite_and_sign_consistent(self) -> None:
        provider, reading = await self.read_sample_meter()
        assert isinstance(provider, MeterProvider)
        assert isinstance(reading, MeterReading)
        assert math.isfinite(reading.power_w)
        assert reading.import_w >= 0.0
        assert reading.export_w >= 0.0
        assert abs((reading.import_w - reading.export_w) - reading.power_w) <= 0.2
