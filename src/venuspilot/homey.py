"""Module 5a: Homey Pro / Self-Hosted Local API client (Bearer API Key only)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from venuspilot.config import HomeyConfig

logger = logging.getLogger("venuspilot.homey")


class HomeyClient:
    """Pushes the 7 AVD values and sends deduplicated alerts via Homey Local API."""

    def __init__(
        self,
        cfg: HomeyConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cfg = cfg
        self._external_client = client
        self._last_alert_at: dict[str, datetime] = {}
        self._warned_unconfigured = False

    @property
    def is_configured(self) -> bool:
        return bool(self.cfg.base_url and self.cfg.api_key and self.cfg.avd_device_id)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.api_key}",
            "Content-Type": "application/json",
        }

    async def _get_http(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_client is not None:
            return self._external_client, False
        return httpx.AsyncClient(timeout=10.0), True

    async def push_avd_state(
        self,
        *,
        soc_pct: float,
        power_w: int,
        mode_label: str,
        base_load_w: float,
        pv_factor: float,
        rte_pct: float,
        savings_today_eur: float,
    ) -> bool:
        """Write all 7 values directly to the Homey Advanced Virtual Device."""
        if not self.is_configured:
            if not self._warned_unconfigured:
                logger.info(
                    "Homey AVD push skipped (HOMEY_API_KEY or HOMEY_AVD_DEVICE_ID not configured)"
                )
                self._warned_unconfigured = True
            return False

        caps = self.cfg.avd_capabilities
        pushed_power = -int(power_w) if self.cfg.homey_power_invert_sign else int(power_w)
        updates: list[tuple[str, Any]] = [
            (caps.soc, round(soc_pct, 1)),
            (caps.power, pushed_power),
            (caps.mode, mode_label),
            (caps.base_load, round(base_load_w, 0)),
            (caps.pv_factor, round(pv_factor, 2)),
            (caps.rte, round(rte_pct, 1)),
            (caps.savings_today, round(savings_today_eur, 2)),
        ]

        base = self.cfg.base_url.rstrip("/")
        dev_id = self.cfg.avd_device_id
        http, owns = await self._get_http()
        all_ok = True
        try:
            for cap_id, value in updates:
                if not cap_id:
                    continue
                url = f"{base}/api/manager/devices/device/{dev_id}/capability/{cap_id}"
                try:
                    resp = await http.put(url, headers=self._headers(), json={"value": value})
                    resp.raise_for_status()
                except Exception as exc:
                    all_ok = False
                    logger.warning("Homey AVD capability %s update failed: %s", cap_id, exc)
        finally:
            if owns:
                await http.aclose()

        return all_ok

    async def send_alert(
        self,
        alert_key: str,
        message: str,
        *,
        bypass_cooldown: bool = False,
        now_utc: datetime | None = None,
    ) -> bool:
        """Send an alert to Homey Logic Webhook (Local API) with per-key cooldown."""
        if not self.cfg.base_url or not self.cfg.api_key or not self.cfg.alert_webhook_event:
            logger.warning("Alert [%s] (Homey not configured): %s", alert_key, message)
            return False

        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        last_sent = self._last_alert_at.get(alert_key)
        if not bypass_cooldown and last_sent is not None:
            elapsed = (ts_now - last_sent).total_seconds()
            if elapsed < self.cfg.alert_cooldown_s:
                logger.debug("Suppressing duplicate alert '%s' (cooldown %.0fs left)", alert_key, self.cfg.alert_cooldown_s - elapsed)
                return False

        url = f"{self.cfg.base_url.rstrip('/')}/api/manager/logic/webhook/{self.cfg.alert_webhook_event}"
        http, owns = await self._get_http()
        try:
            resp = await http.get(
                url,
                headers={"Authorization": f"Bearer {self.cfg.api_key}"},
                params={"tag": message},
            )
            resp.raise_for_status()
            self._last_alert_at[alert_key] = ts_now
            logger.info("Sent Homey alert [%s]: %s", alert_key, message)
            return True
        except Exception as exc:
            logger.error("Failed to send Homey alert [%s]: %s", alert_key, exc)
            return False
        finally:
            if owns:
                await http.aclose()
