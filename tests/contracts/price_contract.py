"""Reusable contract test suite for any `PriceProvider` adapter."""

from __future__ import annotations

import math

import pytest

from venuspilot.adapters.prices.base import PriceProvider
from venuspilot.core.models import PriceSlot


class PriceProviderContractTests:
    """Base contract suite inherited by price provider test classes."""

    async def fetch_sample_prices(self) -> tuple[PriceProvider, list[PriceSlot], bool]:
        raise NotImplementedError("Subclasses must return `(provider, slots, tomorrow_available)`")

    @pytest.mark.asyncio
    async def test_contract_slots_are_utc_15m_finite_and_ordered(self) -> None:
        provider, slots, tomorrow_ok = await self.fetch_sample_prices()
        assert isinstance(provider, PriceProvider)
        assert isinstance(tomorrow_ok, bool)
        assert len(slots) >= 1

        prev_start = None
        for s in slots:
            assert s.start_utc.tzinfo is not None
            assert s.end_utc.tzinfo is not None
            assert int((s.end_utc - s.start_utc).total_seconds()) == 900
            assert s.start_utc.minute in {0, 15, 30, 45}
            assert math.isfinite(s.spot_eur_kwh)
            assert math.isfinite(s.buy_eur_kwh)
            assert math.isfinite(s.sell_eur_kwh)
            if prev_start is not None:
                assert s.start_utc > prev_start
            prev_start = s.start_utc
