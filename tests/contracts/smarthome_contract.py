"""Reusable contract test suite for any `SmartHomeAdapter`."""

from __future__ import annotations

import pytest

from venuspilot.adapters.smarthome.base import SmartHomeAdapter
from venuspilot.core.models import StatusSnapshot


class SmartHomeAdapterContractTests:
    """Base contract suite inherited by smart-home adapter test classes."""

    def make_adapter(self) -> SmartHomeAdapter:
        raise NotImplementedError("Subclasses must return a SmartHomeAdapter instance")

    @pytest.mark.asyncio
    async def test_contract_smarthome_protocol_and_safe_optional_hooks(self) -> None:
        adapter = self.make_adapter()
        assert isinstance(adapter, SmartHomeAdapter)
        snap = StatusSnapshot(
            soc_pct=65.0,
            power_w=400,
            mode_label="HOLD",
            base_load_w=350.0,
            pv_factor=0.88,
            rte_pct=80.5,
            savings_today_eur=1.25,
        )
        res_push = await adapter.push_status(snap)
        assert isinstance(res_push, bool)
        res_alert = await adapter.send_alert("contract_test", "Contract test alert", now_mono=10.0)
        assert isinstance(res_alert, bool)
        grid_rows, pv_rows = await adapter.fetch_history_7d()
        assert isinstance(grid_rows, list) and isinstance(pv_rows, list)
        pv_live = await adapter.poll_live_pv_w()
        assert pv_live is None or pv_live >= 0.0
        ev_state = await adapter.poll_ev_charging()
        assert ev_state is None or isinstance(ev_state, bool)
