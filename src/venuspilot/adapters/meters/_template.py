"""Starter template for adding a direct smart-meter provider to VenusPilot (e.g. HomeWizard P1, Shelly Pro 3EM)."""

from __future__ import annotations

from datetime import datetime, timezone
import math

import httpx

from venuspilot.core.models import MeterReading


class TemplateMeterProvider:
    """Minimal skeleton conforming to the `MeterProvider` protocol."""

    def __init__(self, url: str) -> None:
        self.url = url

    async def read(self, *, client: httpx.AsyncClient | None = None) -> MeterReading:
        """Read latest net grid power (`+` import / `-` export) and optional kWh totals."""
        owns = client is None
        http = client or httpx.AsyncClient(timeout=5.0)
        try:
            # TODO: Fetch JSON from your local meter device using `http.get(self.url)`
            power_w = 0.0
            if not math.isfinite(power_w):
                raise ValueError(f"Non-finite meter reading: {power_w!r}")
            return MeterReading(
                power_w=power_w,
                import_w=max(0.0, power_w),
                export_w=max(0.0, -power_w),
                import_t1_kwh=None,
                import_t2_kwh=None,
                export_t1_kwh=None,
                export_t2_kwh=None,
                updated_at=datetime.now(timezone.utc),
                stale=False,
                age_s=0.0,
            )
        finally:
            if owns:
                await http.aclose()


# Uncomment when moving into your own adapter package:
# @register_meter("my_meter", description="Custom local smart meter", tier="community")
# def _build_my_meter(settings: Settings) -> TemplateMeterProvider:
#     return TemplateMeterProvider(url=settings.meter.url)
