"""Starter template for adding a new smart-home / notification adapter (e.g. Home Assistant, MQTT)."""

from __future__ import annotations

from datetime import datetime
import logging
import time

import httpx

from venuspilot.core.models import StatusSnapshot

logger = logging.getLogger("venuspilot.adapters.smarthome.template")


class TemplateSmartHomeAdapter:
    """Minimal skeleton conforming to the `SmartHomeAdapter` protocol."""

    def __init__(self, *, base_url: str = "", token: str = "", cooldown_s: int = 1800) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.cooldown_s = cooldown_s
        self._last_alert_mono: dict[str, float] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.token)

    async def push_status(self, snapshot: StatusSnapshot) -> bool:
        """Push live battery/calibration/savings status to your smart-home hub."""
        if not self.is_configured:
            return False
        # TODO: Send `snapshot` fields (soc_pct, power_w, mode_label, base_load_w, pv_factor, rte_pct, savings_today_eur)
        logger.debug("Would push status snapshot: mode=%s soc=%.1f%%", snapshot.mode_label, snapshot.soc_pct)
        return True

    async def send_alert(
        self,
        alert_key: str,
        message: str,
        *,
        bypass_cooldown: bool = False,
        now_utc: datetime | None = None,  # noqa: ARG002
        now_mono: float | None = None,
    ) -> bool:
        """Send a deduplicated operational alert using `time.monotonic()` cooldown."""
        if not self.is_configured:
            logger.warning("Alert [%s] (adapter not configured): %s", alert_key, message)
            return False
        ts_mono = now_mono if now_mono is not None else time.monotonic()
        last = self._last_alert_mono.get(alert_key)
        if not bypass_cooldown and last is not None and 0.0 <= (ts_mono - last) < self.cooldown_s:
            return False
        # TODO: Dispatch push notification / webhook / MQTT message
        self._last_alert_mono[alert_key] = ts_mono
        logger.info("Sent alert [%s]: %s", alert_key, message)
        return True

    async def fetch_history_7d(
        self,
        *,
        client: httpx.AsyncClient | None = None,  # noqa: ARG002
    ) -> tuple[list[tuple[datetime, float]], list[tuple[datetime, float]]]:
        """Optional: return `(grid_15m_rows, pv_15m_rows)` over the past 7 days."""
        return [], []

    async def poll_live_pv_w(self, *, client: httpx.AsyncClient | None = None) -> float | None:  # noqa: ARG002
        """Optional: poll live PV inverter power (W)."""
        return None

    async def poll_ev_charging(self, *, client: httpx.AsyncClient | None = None) -> bool | None:  # noqa: ARG002
        """Optional: poll EV charger state (`True` charging, `False` idle, `None` unavailable)."""
        return None


# Uncomment when moving into your own adapter package:
# @register_smarthome("my_hub", description="Custom smart-home integration", tier="community")
# def _build_my_hub(settings: Settings, **kwargs: object) -> TemplateSmartHomeAdapter:
#     opts = settings.smarthome.options
#     return TemplateSmartHomeAdapter(base_url=str(opts.get("base_url", "")), token=str(opts.get("token", "")))
