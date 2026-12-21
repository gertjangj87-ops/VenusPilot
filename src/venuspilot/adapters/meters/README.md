# Smart-Meter Adapters (`MeterProvider` & `P1Source`)

Smart-meter integration has two clean extension points under `src/venuspilot/adapters/meters/`:

1. **`MeterProvider`** — Used by the main `venuspilot` container every 30 seconds to measure household grid exchange (`+` import / `-` export) and optional cumulative kWh counters.
   - Built-in: **`p1_bridge_http`** *(Core)* — polls `/api/p1` on the standalone `p1-bridge` container.
   - Community ideas: `homewizard_p1` (`/api/v1/data`), `shelly_pro_3em`, `mqtt_dsmr`, `tibber_pulse`.
2. **`P1Source` (inside `dsmr_bridge/sources/`)** — Used by the standalone 1-second `p1-bridge` container that feeds both virtual meters (AstraMeter / `uni-meter`) and `venuspilot`.
   - Built-in: **`homey_dongle_ws`** *(Core)* — Homey Energy Dongle Local API WebSocket.
   - Community ideas: `dsmr_serial` (USB P1 cable), `dsmr_tcp` (ESPHome / ser2net raw socket).

## Sign & Accuracy Contract ([base.py](base.py))

1. **Net total power across all phases:** `power_w > 0` = net grid import; `power_w < 0` = net grid export. For DSMR meters, always compute `(1-0:1.7.0 - 1-0:2.7.0) * 1000` (never sum per-phase registers).
2. **Stale signaling:** Always set `stale=True` when the underlying meter feed is older than `stale_after_s` or unreachable.
3. **Cumulative kWh counters (recommended):** Populate `import_t1_kwh`, `import_t2_kwh`, `export_t1_kwh`, `export_t2_kwh` when available so VenusPilot computes exact quarter-hour averages from meter counter deltas.

## How to Add a New Meter Provider

- **Direct meter for `venuspilot`:** Copy [`_template.py`](_template.py) to `adapters/meters/<name>/provider.py`, register with `@register_meter("<name>", tier="community")`, and subclass `MeterProviderContractTests`.
- **New 1-second DSMR source for `p1-bridge`:** Copy [`dsmr_bridge/sources/_template.py`](dsmr_bridge/sources/_template.py) to `dsmr_bridge/sources/<name>.py` and register with `@register_p1_source("<name>", tier="community")`.
