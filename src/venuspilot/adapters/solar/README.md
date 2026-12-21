# Solar Forecast Adapters (`SolarProvider`)

Every solar/weather forecast source lives in its own subfolder under `src/venuspilot/adapters/solar/<provider>/`.

## Built-in Providers

- **`open_meteo`** *(Core)* — Free 15-minute `global_tilted_irradiance` forecast supporting 1 or more roof planes (no API key required).
- **`none`** *(Core)* — Zero-call provider for households without solar panels.

## Contract Rules ([base.py](base.py))

1. **UTC quarter-start alignment:** Keys in the returned `dict[datetime, PvForecastSlot]` MUST be timezone-aware UTC quarter-start timestamps matching `PriceSlot.start_utc` (if your upstream API labels intervals by their *end* timestamp like Open-Meteo, shift by `-15 min`).
2. **Raw power before calibration:** Return `raw_w >= 0.0` (finite float) **before** applying `pv_factor` — VenusPilot's core self-calibration applies `pv_factor` automatically.

## How to Add a New Solar Provider (e.g. Forecast.Solar, Solcast, KNMI)

1. Copy [`_template.py`](_template.py) to `src/venuspilot/adapters/solar/<name>/provider.py` (plus `__init__.py` and `README.md`).
2. Register with `@register_solar("<name>", tier="community", description="...")` and add the module to `_BUILTIN_MODULES` in [`../registry.py`](../registry.py).
3. Subclass `SolarProviderContractTests` from `tests/contracts/solar_contract.py` and verify with `pytest -v`.
