"""Lightweight adapter registry for batteries, prices, solar, and smart meters.

Contributors register new adapters in their own package using the category decorators
(`@register_battery`, `@register_price`, `@register_solar`, `@register_meter`,
`@register_p1_source`) without modifying any file in `core/`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import importlib
import logging
from typing import Any, Literal

from venuspilot.core.config import Settings

logger = logging.getLogger("venuspilot.adapters.registry")

AdapterCategory = Literal["battery", "price", "solar", "meter", "p1_source"]
SupportTier = Literal["core", "community", "experimental"]


@dataclass(frozen=True)
class AdapterMeta:
    """Metadata describing a registered adapter."""

    name: str
    category: AdapterCategory
    description: str
    tier: SupportTier
    factory: Callable[..., Any]


_REGISTRY: dict[AdapterCategory, dict[str, AdapterMeta]] = {
    "battery": {},
    "price": {},
    "solar": {},
    "meter": {},
    "p1_source": {},
}

_BUILTIN_MODULES: tuple[str, ...] = (
    "venuspilot.adapters.batteries.marstek_venus_e3",
    "venuspilot.adapters.batteries.simulator",
    "venuspilot.adapters.prices.energyzero_nl",
    "venuspilot.adapters.prices.entsoe",
    "venuspilot.adapters.prices.epex_predictor",
    "venuspilot.adapters.solar.open_meteo",
    "venuspilot.adapters.solar.none",
    "venuspilot.adapters.meters.p1_bridge_http",
    "venuspilot.adapters.meters.dsmr_bridge.sources.homey_dongle_ws",
)

_builtins_loaded = False


def ensure_builtins_loaded() -> None:
    """Import all built-in adapter packages once so their decorators populate the registry."""
    global _builtins_loaded
    if _builtins_loaded:
        return
    for mod_path in _BUILTIN_MODULES:
        try:
            importlib.import_module(mod_path)
        except ModuleNotFoundError:
            # Built-in module may not be migrated yet or may require an optional extra
            logger.debug("Optional/unregistered built-in adapter module skipped: %s", mod_path)
    _builtins_loaded = True


def register_adapter(
    category: AdapterCategory,
    name: str,
    *,
    description: str = "",
    tier: SupportTier = "community",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register an adapter factory under `(category, name)`."""
    key = name.strip().lower()
    if not key:
        raise ValueError("Adapter name cannot be empty")

    def decorator(factory: Callable[..., Any]) -> Callable[..., Any]:
        _REGISTRY[category][key] = AdapterMeta(
            name=key,
            category=category,
            description=description,
            tier=tier,
            factory=factory,
        )
        return factory

    return decorator


def register_battery(name: str, *, description: str = "", tier: SupportTier = "community") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    return register_adapter("battery", name, description=description, tier=tier)


def register_price(name: str, *, description: str = "", tier: SupportTier = "community") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    return register_adapter("price", name, description=description, tier=tier)


def register_solar(name: str, *, description: str = "", tier: SupportTier = "community") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    return register_adapter("solar", name, description=description, tier=tier)


def register_meter(name: str, *, description: str = "", tier: SupportTier = "community") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    return register_adapter("meter", name, description=description, tier=tier)


def register_p1_source(name: str, *, description: str = "", tier: SupportTier = "community") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    return register_adapter("p1_source", name, description=description, tier=tier)


def list_adapters(category: AdapterCategory | None = None) -> dict[str, list[AdapterMeta]]:
    """List all registered adapters grouped by category."""
    ensure_builtins_loaded()
    if category is not None:
        return {category: sorted(_REGISTRY[category].values(), key=lambda m: m.name)}
    return {
        cat: sorted(items.values(), key=lambda m: m.name)
        for cat, items in _REGISTRY.items()
    }


def _resolve(category: AdapterCategory, name: str) -> AdapterMeta:
    ensure_builtins_loaded()
    key = name.strip().lower()
    meta = _REGISTRY[category].get(key)
    if meta is None:
        available = ", ".join(sorted(_REGISTRY[category].keys())) or "(none)"
        raise KeyError(
            f"Unknown {category} adapter {name!r}. Available {category} adapters: {available}"
        )
    return meta


def create_battery_driver(settings: Settings, **kwargs: Any) -> Any:
    meta = _resolve("battery", settings.battery.type)
    return meta.factory(settings, **kwargs)


def create_price_provider(settings: Settings, **kwargs: Any) -> Any:
    primary_name = settings.prices.type.strip().lower()
    meta = _resolve("price", primary_name)
    provider = meta.factory(settings, **kwargs)

    fallback_name = (settings.prices.fallback_type or "").strip().lower()
    if fallback_name and fallback_name != primary_name:
        from venuspilot.adapters.prices.fallback import FallbackPriceProvider

        fb_meta = _resolve("price", fallback_name)
        fb_provider = fb_meta.factory(settings, **kwargs)
        provider = FallbackPriceProvider(
            provider,
            fb_provider,
            primary_name=primary_name,
            fallback_name=fallback_name,
            tz_name=settings.location.timezone,
            publish_hour=settings.prices.day_ahead_publish_hour,
            publish_minute=settings.prices.day_ahead_publish_minute,
        )

    if settings.prices.forecast.enabled and primary_name != "epex_predictor":
        from venuspilot.adapters.prices.epex_predictor.provider import ForecastTailPriceProvider

        return ForecastTailPriceProvider(
            provider,
            settings.prices.forecast,
            settings.tariff,
            latitude=settings.location.latitude,
            longitude=settings.location.longitude,
        )
    return provider


def create_solar_provider(settings: Settings, **kwargs: Any) -> Any:
    meta = _resolve("solar", settings.solar.type)
    return meta.factory(settings, **kwargs)


def create_meter_provider(settings: Settings, **kwargs: Any) -> Any:
    meta = _resolve("meter", settings.meter.type)
    return meta.factory(settings, **kwargs)


def create_p1_source(source_type: str, *args: Any, **kwargs: Any) -> Any:
    meta = _resolve("p1_source", source_type)
    return meta.factory(*args, **kwargs)
