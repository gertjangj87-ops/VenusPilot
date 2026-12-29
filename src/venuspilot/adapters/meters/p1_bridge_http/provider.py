"""HTTP smart-meter provider reading VenusPilot's standalone `p1-bridge` JSON endpoint."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
from typing import Any

import httpx

from venuspilot.adapters.registry import register_meter
from venuspilot.core.config import Settings
from venuspilot.core.models import MeterReading

logger = logging.getLogger("venuspilot.adapters.meters.p1_bridge_http")


def _opt_finite(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


class P1BridgeHttpMeterProvider:
    """Polls `/api/p1?allow_stale=true` on the standalone P1-Bridge container."""

    def __init__(self, url: str = "http://p1-bridge:8081/api/p1", *, timeout_s: float = 5.0) -> None:
        self.url = url
        self.timeout_s = timeout_s

    async def read(self, *, client: httpx.AsyncClient | None = None) -> MeterReading:
        owns = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout_s)
        try:
            resp = await http.get(self.url, params={"allow_stale": "true"}, timeout=self.timeout_s)
            resp.raise_for_status()
            data = resp.json()
        finally:
            if owns:
                await http.aclose()

        stale = bool(data.get("stale", True))
        raw_power = data.get("power_w")
        if raw_power is None and stale:
            power_w = 0.0
        else:
            power_w = _opt_finite(raw_power)
            if power_w is None:
                raise ValueError(f"Non-finite or missing power_w from P1-Bridge: {raw_power!r}")
        import_w = _opt_finite(data.get("import_w")) or max(0.0, power_w)
        export_w = _opt_finite(data.get("export_w")) or max(0.0, -power_w)
        age_s = _opt_finite(data.get("age_s"))
        updated_raw = data.get("updated_at")
        updated_at: datetime | None = None
        if isinstance(updated_raw, str) and updated_raw.strip():
            try:
                text = updated_raw.strip()
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                dt = datetime.fromisoformat(text)
                updated_at = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                updated_at = None

        return MeterReading(
            power_w=power_w,
            import_w=import_w,
            export_w=export_w,
            import_t1_kwh=_opt_finite(data.get("import_t1_kwh")),
            import_t2_kwh=_opt_finite(data.get("import_t2_kwh")),
            export_t1_kwh=_opt_finite(data.get("export_t1_kwh")),
            export_t2_kwh=_opt_finite(data.get("export_t2_kwh")),
            updated_at=updated_at,
            stale=bool(data.get("stale", True)),
            age_s=age_s,
        )


@register_meter(
    "p1_bridge_http",
    description="HTTP JSON client for the standalone VenusPilot P1-Bridge service",
    tier="core",
)
def _build_p1_bridge_http(settings: Settings) -> P1BridgeHttpMeterProvider:
    opts = settings.meter.options or {}
    return P1BridgeHttpMeterProvider(
        url=settings.p1_bridge.venuspilot_p1_url,
        timeout_s=float(opts.get("timeout_s", 5.0)),
    )
