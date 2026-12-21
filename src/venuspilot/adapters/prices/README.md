# Electricity Price & Tariff Adapters (`PriceProvider`)

Every market price feed lives in its own subfolder under `src/venuspilot/adapters/prices/<provider>/`.

## Built-in Providers & Tariff Models

- **`energyzero_nl`** *(Core)* — Dutch 15-minute EPEX SPOT day-ahead prices via EnergyZero Public v1 (with hourly legacy fallback).
- **Reusable tariff models ([tariffs.py](tariffs.py)):**
  - `nl_dynamic_2027`: `(1 + VAT) * spot + markup + energy_tax` buy, `spot + bonus` export.
  - `fixed`: constant buy and export rates.
  - `passthrough`: use provider prices directly (for utilities that already publish all-in retail prices, such as Tibber or Octopus).

## Contract Rules ([base.py](base.py))

1. **15-minute UTC slots:** Every `PriceSlot` must have timezone-aware UTC `start_utc` and `end_utc = start_utc + 15 min`. If an upstream API only publishes hourly prices, expand each hour into 4 identical 15-minute slots and log a warning.
2. **Finite values only:** Filter out `null`, `NaN`, or `Inf` entries safely; raise `ValueError` only if zero valid entries remain.
3. **Never clamp negative export prices to zero:** Negative `sell_eur_kwh` tells the LP planner that exporting costs money and prioritizes absorbing surplus PV.
4. **Full-day reference (`include_past_today=True`):** When requested, retain earlier quarters of today so the planner's terminal value and peak detection stay stable all day.

## How to Add a New Price Provider (e.g. ENTSO-E, Tibber, Nord Pool, aWATTar)

1. Copy [`_template.py`](_template.py) to `src/venuspilot/adapters/prices/<name>/provider.py` (plus `__init__.py` and `README.md`).
2. Register with `@register_price("<name>", tier="community", description="...")` and add the module to `_BUILTIN_MODULES` in [`../registry.py`](../registry.py).
3. Subclass `PriceProviderContractTests` from `tests/contracts/price_contract.py` and verify with `pytest -v`.
