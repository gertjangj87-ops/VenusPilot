"""Base Protocol for smart-home, dashboard, alerting, and optional sensor adapters."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

import httpx

from venuspilot.core.models import StatusSnapshot


@runtime_checkable
class SmartHomeAdapter(Protocol):
    """Integrates VenusPilot with a smart-home platform (Homey, Home Assistant, MQTT, or None)."""

    @property
    def is_configured(self) -> bool: ...

    async def push_status(self, snapshot: StatusSnapshot) -> bool:
        """Push live battery/calibration/savings status to the smart-home platform."""
        ...

    async def send_alert(
        self,
        alert_key: str,
        message: str,
        *,
        bypass_cooldown: bool = False,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
    ) -> bool:
        """Send a deduplicated operational alert with cooldown protection."""
        ...

    async def fetch_history_7d(
        self,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[tuple[datetime, float]], list[tuple[datetime, float]]]:
        """Optional: return `(grid_15m_rows, pv_15m_rows)` over the past 7 days."""
        ...

    async def poll_live_pv_w(self, *, client: httpx.AsyncClient | None = None) -> float | None:
        """Optional: poll live PV inverter power (W) for calibration."""
        ...

    async def poll_ev_charging(self, *, client: httpx.AsyncClient | None = None) -> bool | None:
        """Optional: poll EV charger state (`True`/`False`, or `None` if unconfigured/unreachable)."""
        ...
