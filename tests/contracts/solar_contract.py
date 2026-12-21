"""Reusable contract test suite for any `SolarProvider` adapter."""

from __future__ import annotations

from datetime import datetime
import math

import pytest

from venuspilot.adapters.solar.base import SolarProvider
from venuspilot.core.models import PvForecastSlot


class SolarProviderContractTests:
    """Base contract suite inherited by solar provider test classes."""

    async def fetch_sample_forecast(self) -> tuple[SolarProvider, dict[datetime, PvForecastSlot]]:
        raise NotImplementedError("Subclasses must return `(provider, forecast_dict)`")

    @pytest.mark.asyncio
    async def test_contract_forecast_is_utc_quarter_aligned_and_non_negative(self) -> None:
        provider, forecast = await self.fetch_sample_forecast()
        assert isinstance(provider, SolarProvider)
        for ts, slot in forecast.items():
            assert ts.tzinfo is not None
            assert ts == slot.start_utc
            assert ts.minute in {0, 15, 30, 45}
            assert ts.second == 0
            assert math.isfinite(slot.raw_w)
            assert slot.raw_w >= 0.0
