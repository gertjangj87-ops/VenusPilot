"""Module 5a: Homey Pro / Self-Hosted Local API client (Bearer API Key only)."""

from __future__ import annotations

import logging
import time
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
        self._last_alert_mono: dict[str, float] = {}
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
        now_mono: float | None = None,
    ) -> bool:
        """Send an alert to Homey Logic Webhook (Homey Pro 2023+ / Self-Hosted) with monotonic cooldown.

        Default path `/webhook` calls `GET {base}/webhook?event={event}&tag={message}`
        (no Bearer header required on Homey Pro 2023+). If `homey_webhook_path` contains
        `{event}` (legacy Homey Pro 2016-2019 style), formats the path and includes Bearer auth.
        """
        if not self.cfg.base_url or not self.cfg.alert_webhook_event:
            logger.warning("Alert [%s] (Homey not configured): %s", alert_key, message)
            return False

        raw_path = (self.cfg.homey_webhook_path or "/webhook").strip()
        is_legacy_template = "{event}" in raw_path
        if is_legacy_template and not self.cfg.api_key:
            logger.warning("Alert [%s] (Homey API key missing for legacy path): %s", alert_key, message)
            return False

        # Use monotonic clock in live runtime (immune to NTP jumps); fall back to injected `now_utc` timestamp in tests
        if now_mono is not None:
            ts_mono = now_mono
        elif now_utc is not None:
            ts_mono = now_utc.astimezone(timezone.utc).timestamp()
        else:
            ts_mono = time.monotonic()

        last_sent = self._last_alert_mono.get(alert_key)
        if not bypass_cooldown and last_sent is not None:
            elapsed = ts_mono - last_sent
            if 0.0 <= elapsed < self.cfg.alert_cooldown_s:
                logger.debug(
                    "Suppressing duplicate alert '%s' (cooldown %.0fs left)",
                    alert_key,
                    self.cfg.alert_cooldown_s - elapsed,
                )
                return False

        base = self.cfg.base_url.rstrip("/")
        path = raw_path if raw_path.startswith("/") else f"/{raw_path}"
        if is_legacy_template:
            url = f"{base}{path.format(event=self.cfg.alert_webhook_event)}"
            params = {"tag": message}
            headers = {"Authorization": f"Bearer {self.cfg.api_key}"}
        else:
            url = f"{base}{path}"
            params = {"event": self.cfg.alert_webhook_event, "tag": message}
            headers = {}

        http, owns = await self._get_http()
        try:
            resp = await http.get(url, headers=headers, params=params)
            resp.raise_for_status()
            self._last_alert_mono[alert_key] = ts_mono
            logger.info("Sent Homey alert [%s]: %s", alert_key, message)
            return True
        except Exception as exc:
            logger.error("Failed to send Homey alert [%s]: %s", alert_key, exc)
            return False
        finally:
            if owns:
                await http.aclose()
