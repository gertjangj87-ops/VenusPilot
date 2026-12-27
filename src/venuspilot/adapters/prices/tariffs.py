"""Reusable tariff models separating wholesale spot prices from local taxes/markups."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math

from venuspilot.core.config import TariffConfig


def is_daylight_utc(
    dt_utc: datetime,
    *,
    latitude: float = 52.10,
    longitude: float = 5.10,
) -> bool:
    """Return True if the sun is above the standard sunrise/sunset horizon (-0.833 deg).

    Uses the NOAA / Spencer analytical solar position equations (no external dependencies,
    accurate to ~1-2 minutes across mid-latitudes including the Netherlands).
    """
    ts = dt_utc.astimezone(timezone.utc)
    doy = ts.timetuple().tm_yday
    days_in_year = 366 if calendar.isleap(ts.year) else 365
    hour_utc = ts.hour + ts.minute / 60.0 + ts.second / 3600.0
    gamma = (2.0 * math.pi / days_in_year) * (doy - 1.0 + (hour_utc - 12.0) / 24.0)

    # Equation of time (minutes) and solar declination (radians)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2.0 * gamma)
        - 0.040849 * math.sin(2.0 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2.0 * gamma)
        + 0.000907 * math.sin(2.0 * gamma)
        - 0.002697 * math.cos(3.0 * gamma)
        + 0.001480 * math.sin(3.0 * gamma)
    )

    utc_minutes = ts.hour * 60.0 + ts.minute + ts.second / 60.0
    true_solar_time = (utc_minutes + eqtime + 4.0 * longitude) % 1440.0
    hour_angle_rad = math.radians(true_solar_time / 4.0 - 180.0)
    lat_rad = math.radians(latitude)

    cos_zenith = (
        math.sin(lat_rad) * math.sin(decl)
        + math.cos(lat_rad) * math.cos(decl) * math.cos(hour_angle_rad)
    )
    cos_zenith = max(-1.0, min(1.0, cos_zenith))
    elevation_deg = 90.0 - math.degrees(math.acos(cos_zenith))
    return elevation_deg > -0.833


@dataclass(frozen=True)
class NlDynamic2027Tariff:
    """Dutch 2027 dynamic tariff without net metering (default Zonneplan 2027 formula).

    - Import (all-in): `(1 + vat_rate) * spot + buy_markup_eur_kwh + energy_tax_eur_kwh`
      Default: `1.21 * spot + 0.1265`
    - Export (Zonnebonus 2027):
      - During daylight (sunrise..sunset) when `spot > 0` and `spot + sell_bonus_eur_kwh > 0`:
        `(spot + sell_bonus_eur_kwh) * sell_bonus_multiplier` (default `(spot + 0.02) * 1.10`)
      - Outside daylight or when `spot <= 0` (or `spot + sell_bonus_eur_kwh <= 0`):
        bare `spot` (no bonus, no multiplier, unclamped so negative prices remain negative).
    """

    vat_rate: float = 0.21
    buy_markup_eur_kwh: float = 0.0200
    energy_tax_eur_kwh: float = 0.1065
    sell_bonus_eur_kwh: float = 0.0200
    sell_bonus_multiplier: float = 1.10
    sell_bonus_daylight_only: bool = True
    sell_bonus_positive_only: bool = True

    def buy_price(self, spot_eur_kwh: float) -> float:
        return (1.0 + self.vat_rate) * spot_eur_kwh + self.buy_markup_eur_kwh + self.energy_tax_eur_kwh

    def sell_price(
        self,
        spot_eur_kwh: float,
        *,
        slot_start_utc: datetime | None = None,
        latitude: float = 52.10,
        longitude: float = 5.10,
    ) -> float:
        base = spot_eur_kwh + self.sell_bonus_eur_kwh
        if self.sell_bonus_positive_only and (spot_eur_kwh <= 0.0 or base <= 0.0):
            return spot_eur_kwh
        if self.sell_bonus_daylight_only and slot_start_utc is not None:
            midpoint = slot_start_utc.astimezone(timezone.utc) + timedelta(minutes=7, seconds=30)
            if not is_daylight_utc(midpoint, latitude=latitude, longitude=longitude):
                return spot_eur_kwh
        if spot_eur_kwh <= 0.0:
            return base
        return base * self.sell_bonus_multiplier


@dataclass(frozen=True)
class FixedTariff:
    """Flat fixed retail contract (separate constant buy and export rates)."""

    buy_eur_kwh: float = 0.28
    sell_eur_kwh: float = 0.05

    def buy_price(self, spot_eur_kwh: float) -> float:  # noqa: ARG002
        return self.buy_eur_kwh

    def sell_price(
        self,
        spot_eur_kwh: float,  # noqa: ARG002
        *,
        slot_start_utc: datetime | None = None,  # noqa: ARG002
        latitude: float = 52.10,  # noqa: ARG002
        longitude: float = 5.10,  # noqa: ARG002
    ) -> float:
        return self.sell_eur_kwh


@dataclass(frozen=True)
class PassthroughTariff:
    """Use provider prices directly without adding VAT/taxes (for all-in utility APIs)."""

    def buy_price(self, spot_eur_kwh: float) -> float:
        return spot_eur_kwh

    def sell_price(
        self,
        spot_eur_kwh: float,
        *,
        slot_start_utc: datetime | None = None,  # noqa: ARG002
        latitude: float = 52.10,  # noqa: ARG002
        longitude: float = 5.10,  # noqa: ARG002
    ) -> float:
        return spot_eur_kwh


def build_tariff_model(cfg: TariffConfig) -> NlDynamic2027Tariff | FixedTariff | PassthroughTariff:
    """Instantiate the configured tariff model."""
    if cfg.type == "fixed":
        return FixedTariff(
            buy_eur_kwh=cfg.fixed_buy_eur_kwh if cfg.fixed_buy_eur_kwh is not None else 0.28,
            sell_eur_kwh=cfg.fixed_sell_eur_kwh if cfg.fixed_sell_eur_kwh is not None else 0.05,
        )
    if cfg.type == "passthrough":
        return PassthroughTariff()
    return NlDynamic2027Tariff(
        vat_rate=cfg.vat_rate,
        buy_markup_eur_kwh=cfg.buy_markup_eur_kwh,
        energy_tax_eur_kwh=cfg.energy_tax_eur_kwh,
        sell_bonus_eur_kwh=cfg.sell_bonus_eur_kwh,
        sell_bonus_multiplier=cfg.sell_bonus_multiplier,
        sell_bonus_daylight_only=cfg.sell_bonus_daylight_only,
        sell_bonus_positive_only=cfg.sell_bonus_positive_only,
    )
