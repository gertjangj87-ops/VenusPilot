"""Standalone / headless smart-home adapter (no external hub required)."""

from __future__ import annotations

from datetime import datetime
import logging

import httpx

from venuspilot.adapters.registry import register_smarthome
from venuspilot.core.config import Settings
from venuspilot.core.models import StatusSnapshot

logger = logging.getLogger("venuspilot.adapters.smarthome.none")


class NullSmartHomeAdapter:
    """No-op smart-home adapter for headless deployments using only `/schedule` and the HTTP API."""

    @property
    def is_configured(self) -> bool:
        return False

    async def push_status(self, snapshot: StatusSnapshot) -> bool:  # noqa: ARG002
        return False

    async def push_avd_state(self, **kwargs: object) -> bool:  # noqa: ARG002
        return False

    async def send_alert(
        self,
        alert_key: str,
        message: str,
        *,
        bypass_cooldown: bool = False,  # noqa: ARG002
        now_utc: datetime | None = None,  # noqa: ARG002
        now_mono: float | None = None,  # noqa: ARG002
    ) -> bool:
        logger.warning("Alert [%s] (headless mode): %s", alert_key, message)
        return False

    async def fetch_history_7d(
        self,
        *,
        client: httpx.AsyncClient | None = None,  # noqa: ARG002
    ) -> tuple[list[tuple[datetime, float]], list[tuple[datetime, float]]]:
        return [], []

    async def poll_live_pv_w(self, *, client: httpx.AsyncClient | None = None) -> float | None:  # noqa: ARG002
        return None

    async def poll_ev_charging(self, *, client: httpx.AsyncClient | None = None) -> bool | None:  # noqa: ARG002
        return None


@register_smarthome(
    "none",
    description="Headless standalone mode (no smart-home hub; uses built-in /schedule and HTTP API)",
    tier="core",
)
def _build_null_smarthome(settings: Settings, **kwargs: object) -> NullSmartHomeAdapter:  # noqa: ARG001
    return NullSmartHomeAdapter()
