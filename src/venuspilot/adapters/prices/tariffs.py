"""Reusable tariff models separating wholesale spot prices from local taxes/markups."""

from __future__ import annotations

from dataclasses import dataclass

from venuspilot.core.config import TariffConfig


@dataclass(frozen=True)
class NlDynamic2027Tariff:
    """Dutch 2027 dynamic tariff without net metering (default Zonneplan formula)."""

    vat_rate: float = 0.21
    buy_markup_eur_kwh: float = 0.0200
    energy_tax_eur_kwh: float = 0.1065
    sell_bonus_eur_kwh: float = 0.0200

    def buy_price(self, spot_eur_kwh: float) -> float:
        return (1.0 + self.vat_rate) * spot_eur_kwh + self.buy_markup_eur_kwh + self.energy_tax_eur_kwh

    def sell_price(self, spot_eur_kwh: float) -> float:
        return spot_eur_kwh + self.sell_bonus_eur_kwh


@dataclass(frozen=True)
class FixedTariff:
    """Flat fixed retail contract (separate constant buy and export rates)."""

    buy_eur_kwh: float = 0.28
    sell_eur_kwh: float = 0.05

    def buy_price(self, spot_eur_kwh: float) -> float:  # noqa: ARG002
        return self.buy_eur_kwh

    def sell_price(self, spot_eur_kwh: float) -> float:  # noqa: ARG002
        return self.sell_eur_kwh


@dataclass(frozen=True)
class PassthroughTariff:
    """Use provider prices directly without adding VAT/taxes (for all-in utility APIs)."""

    def buy_price(self, spot_eur_kwh: float) -> float:
        return spot_eur_kwh

    def sell_price(self, spot_eur_kwh: float) -> float:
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
    )
