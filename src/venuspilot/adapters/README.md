# VenusPilot Adapters

VenusPilot separates its **vendor-neutral core** (`src/venuspilot/core/`) from all hardware, market, weather, meter, and smart-home integrations in `src/venuspilot/adapters/`.

You can add a new adapter in any category **without modifying core code**:

| Folder | Protocol | Built-in Adapters | Purpose |
| :--- | :--- | :--- | :--- |
| [batteries/](batteries/README.md) | `BatteryDriver` | `marstek_venus_e3`, `simulator` | Read battery telemetry and apply the 5 modes (`CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`, `EV_PAUSE`) |
| [prices/](prices/README.md) | `PriceProvider` + `TariffModel` | `energyzero_nl` (+ `nl_dynamic_2027`, `fixed`, `passthrough`) | Supply 15-minute UTC buy/export electricity prices |
| [solar/](solar/README.md) | `SolarProvider` | `open_meteo`, `none` | Supply 15-minute raw PV generation forecasts (W) |
| [meters/](meters/README.md) | `MeterProvider` + `P1Source` | `p1_bridge_http`, `dsmr_bridge` (`homey_dongle_ws`) | Read net grid power (`+` import / `-` export) and energy counters |
| [smarthome/](smarthome/README.md) | `SmartHomeAdapter` | `homey`, `none` | Push status, send operational alerts, and optionally poll history / PV / EV |

For the external 1-second zero-export meter layer (AstraMeter, `uni-meter`, or physical CT clamp), see [deploy/realtime_meter/](../../../deploy/realtime_meter/README.md).

## Quick Workflow to Add Any Adapter

1. Open the target category folder and read its `README.md`.
2. Copy `_template.py` into a new subfolder (e.g., `adapters/batteries/my_battery/driver.py`).
3. Register the factory with `@register_<category>("my_name", tier="community", description="...")` and add the module path to `_BUILTIN_MODULES` in [registry.py](registry.py).
4. Add a test class inheriting the matching contract suite from `tests/contracts/`.
5. Run `PYTHONPATH=src .venv/bin/python -m venuspilot.cli list-adapters` and `pytest -v`.
