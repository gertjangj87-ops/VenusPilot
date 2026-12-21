"""Homey Pro / Self-Hosted smart-home adapter (AVD push, alerts, 7d Insights, live PV & EV)."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
import math
import time
from typing import Any
from urllib.parse import quote

import httpx

from venuspilot.adapters.registry import register_smarthome
from venuspilot.core.config import HomeyConfig, Settings
from venuspilot.core.models import StatusSnapshot

logger = logging.getLogger("venuspilot.adapters.smarthome.homey")


def _parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _floor_to_quarter(dt: datetime) -> datetime:
    utc = dt.astimezone(timezone.utc)
    minute = (utc.minute // 15) * 15
    return utc.replace(minute=minute, second=0, microsecond=0)


def _parse_insights_timestamp(t_raw: Any) -> datetime:
    """Parse Homey Insights timestamp (ISO-8601 string OR integer/float epoch ms or s)."""
    if isinstance(t_raw, (int, float)) and not isinstance(t_raw, bool):
        if not math.isfinite(float(t_raw)):
            raise ValueError(f"Non-finite epoch timestamp: {t_raw!r}")
        ts_val = float(t_raw)
        if ts_val > 1e11:
            ts_val /= 1000.0
        return datetime.fromtimestamp(ts_val, tz=timezone.utc)
    text = str(t_raw).strip()
    if text.isdigit():
        ts_val = float(text)
        if ts_val > 1e11:
            ts_val /= 1000.0
        return datetime.fromtimestamp(ts_val, tz=timezone.utc)
    return _parse_iso_utc(text)


def _expand_insights_to_quarters(entries: list[dict[str, Any]]) -> list[tuple[datetime, float]]:
    """Convert Homey Insights `{t, v}` points into 15-min `(slot_start_utc, avg_w)` tuples."""
    parsed: list[tuple[datetime, float]] = []
    for item in entries:
        t_raw = item.get("t")
        v_raw = item.get("v")
        if t_raw is None or v_raw is None:
            continue
        try:
            dt = _parse_insights_timestamp(t_raw)
            val = float(v_raw)
            if not math.isfinite(val):
                continue
            parsed.append((dt, val))
        except (TypeError, ValueError, OSError, OverflowError):
            continue

    if not parsed:
        return []

    parsed.sort(key=lambda pair: pair[0])

    step_s: float = 900.0
    if len(parsed) >= 2:
        deltas = sorted(
            (parsed[i + 1][0] - parsed[i][0]).total_seconds()
            for i in range(len(parsed) - 1)
            if (parsed[i + 1][0] - parsed[i][0]).total_seconds() > 0
        )
        if deltas:
            step_s = deltas[len(deltas) // 2]

    buckets: dict[datetime, list[float]] = defaultdict(list)
    if step_s >= 3000.0:
        for ts, val in parsed:
            hour_start = ts.replace(minute=0, second=0, microsecond=0)
            for q in range(4):
                buckets[hour_start + timedelta(minutes=15 * q)].append(val)
    else:
        for ts, val in parsed:
            buckets[_floor_to_quarter(ts)].append(val)

    return [
        (slot_start, round(sum(vals) / len(vals), 1))
        for slot_start, vals in sorted(buckets.items())
    ]


async def fetch_homey_insights_7d(
    homey_cfg: HomeyConfig,
    uri: str,
    log_id: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> list[tuple[datetime, float]]:
    """Fetch last 7 days of a Homey Insights log via Homey Local API Key."""
    if not homey_cfg.api_key or not uri or not log_id:
        return []

    enc_uri = quote(uri, safe="")
    enc_log_id = quote(log_id, safe="")
    url = f"{homey_cfg.base_url.rstrip('/')}/api/manager/insights/log/{enc_uri}/{enc_log_id}/entry"
    headers = {"Authorization": f"Bearer {homey_cfg.api_key}"}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=15.0)
    try:
        resp = await http.get(url, headers=headers, params={"resolution": "last7Days"})
        resp.raise_for_status()
        body = resp.json()
        if isinstance(body, dict):
            unit = body.get("unit") if body.get("unit") is not None else body.get("units")
            if isinstance(unit, str) and unit.strip() and unit.strip().lower() not in {"w", "watt", "watts"}:
                logger.warning(
                    "Homey Insights log %s/%s reported unexpected unit=%r (expected 'W') — verify capability ID!",
                    uri,
                    log_id,
                    unit,
                )
            values = body.get("values", [])
        else:
            values = []
        return _expand_insights_to_quarters(values)
    finally:
        if owns_client:
            await http.aclose()


async def fetch_homey_live_pv_w(
    homey_cfg: HomeyConfig,
    *,
    client: httpx.AsyncClient | None = None,
) -> float | None:
    """Optionally poll live PV inverter power (W) from Homey Local API."""
    device_id = homey_cfg.insights.pv_live_device_id
    cap_id = homey_cfg.insights.pv_live_capability
    if not homey_cfg.api_key or not device_id or not cap_id:
        return None

    encoded_id = quote(device_id, safe="")
    url = f"{homey_cfg.base_url.rstrip('/')}/api/manager/devices/device/{encoded_id}"
    headers = {"Authorization": f"Bearer {homey_cfg.api_key}"}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=10.0)
    try:
        resp = await http.get(url, headers=headers)
        resp.raise_for_status()
        device = resp.json()
        cap_obj = (device.get("capabilitiesObj") or {}).get(cap_id)
        if isinstance(cap_obj, dict) and cap_obj.get("value") is not None:
            val = float(cap_obj["value"])
            if not math.isfinite(val):
                logger.warning("Ignoring non-finite live PV power value=%r from Homey", cap_obj["value"])
                return None
            return max(0.0, val)
        return None
    except Exception as exc:
        logger.warning("Failed to poll live PV power from Homey: %s", exc)
        return None
    finally:
        if owns_client:
            await http.aclose()


async def fetch_homey_ev_charging_state(
    homey_cfg: HomeyConfig,
    *,
    client: httpx.AsyncClient | None = None,
) -> bool | None:
    """Optional EV charger polling fallback via Homey Local API."""
    device_id = homey_cfg.ev_device_id
    cap_id = homey_cfg.ev_power_capability
    if not homey_cfg.api_key or not device_id or not cap_id:
        return None

    encoded_id = quote(device_id, safe="")
    url = f"{homey_cfg.base_url.rstrip('/')}/api/manager/devices/device/{encoded_id}"
    headers = {"Authorization": f"Bearer {homey_cfg.api_key}"}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=10.0)
    try:
        resp = await http.get(url, headers=headers)
        resp.raise_for_status()
        device = resp.json()
        cap_obj = (device.get("capabilitiesObj") or {}).get(cap_id)
        if not isinstance(cap_obj, dict) or cap_obj.get("value") is None:
            return None
        val = cap_obj["value"]
        if isinstance(val, bool):
            return val
        num = float(val)
        if not math.isfinite(num):
            logger.warning("Ignoring non-finite EV power value=%r from Homey", val)
            return None
        return num >= homey_cfg.ev_active_threshold_w
    except Exception as exc:
        logger.warning("Failed to poll EV charger fallback from Homey: %s", exc)
        return None
    finally:
        if owns_client:
            await http.aclose()


class HomeySmartHomeAdapter:
    """`SmartHomeAdapter` for Homey Pro / Self-Hosted Local API (AVD, alerts, Insights, PV, EV)."""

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

    async def push_status(self, snapshot: StatusSnapshot) -> bool:
        """`SmartHomeAdapter.push_status` implementation delegating to Homey AVD capabilities."""
        return await self.push_avd_state(
            soc_pct=snapshot.soc_pct,
            power_w=snapshot.power_w,
            mode_label=snapshot.mode_label,
            base_load_w=snapshot.base_load_w,
            pv_factor=snapshot.pv_factor,
            rte_pct=snapshot.rte_pct,
            savings_today_eur=snapshot.savings_today_eur,
        )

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
        dev_id = quote(self.cfg.avd_device_id, safe="")
        http, owns = await self._get_http()
        all_ok = True
        try:
            for cap_id, value in updates:
                if not cap_id:
                    continue
                url = f"{base}/api/manager/devices/device/{dev_id}/capability/{quote(cap_id, safe='')}"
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
        now_utc: datetime | None = None,  # noqa: ARG002
        now_mono: float | None = None,
    ) -> bool:
        """Send an alert to Homey Logic Webhook with monotonic cooldown."""
        if not self.cfg.base_url or not self.cfg.alert_webhook_event:
            logger.warning("Alert [%s] (Homey not configured): %s", alert_key, message)
            return False

        raw_path = (self.cfg.homey_webhook_path or "/webhook").strip()
        is_legacy_template = "{event}" in raw_path
        if is_legacy_template and not self.cfg.api_key:
            logger.warning("Alert [%s] (Homey API key missing for legacy path): %s", alert_key, message)
            return False

        ts_mono = now_mono if now_mono is not None else time.monotonic()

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
            url = f"{base}{path.format(event=quote(self.cfg.alert_webhook_event, safe=''))}"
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

    async def fetch_history_7d(
        self,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[list[tuple[datetime, float]], list[tuple[datetime, float]]]:
        ins = self.cfg.insights
        http = client or self._external_client
        grid_rows = (
            await fetch_homey_insights_7d(self.cfg, ins.grid_power_uri, ins.grid_power_id, client=http)
            if (ins.grid_power_uri and ins.grid_power_id)
            else []
        )
        pv_rows = (
            await fetch_homey_insights_7d(self.cfg, ins.pv_power_uri, ins.pv_power_id, client=http)
            if (ins.pv_power_uri and ins.pv_power_id)
            else []
        )
        return grid_rows, pv_rows

    async def poll_live_pv_w(self, *, client: httpx.AsyncClient | None = None) -> float | None:
        return await fetch_homey_live_pv_w(self.cfg, client=client or self._external_client)

    async def poll_ev_charging(self, *, client: httpx.AsyncClient | None = None) -> bool | None:
        return await fetch_homey_ev_charging_state(self.cfg, client=client or self._external_client)


# Backwards-compatible class alias
HomeyClient = HomeySmartHomeAdapter


@register_smarthome(
    "homey",
    description="Homey Pro / Self-Hosted Local API (AVD push, alerts, 7d Insights, live PV & EV poll)",
    tier="core",
)
def _build_homey_smarthome(settings: Settings, *, client: httpx.AsyncClient | None = None) -> HomeySmartHomeAdapter:
    return HomeySmartHomeAdapter(settings.homey, client=client)
