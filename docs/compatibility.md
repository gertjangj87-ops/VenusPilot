# Adapter Compatibility & Support Matrix

VenusPilot uses three clear support tiers so users know what is field-verified and community maintainers can take ownership of adapters for their own hardware:

- **Core:** Maintained by the core repository maintainers; covered by CI contract tests.
- **Community:** Maintained by a volunteer contributor (listed in `.github/CODEOWNERS`); covered by CI contract tests.
- **Experimental:** Early or sidecar integration; test thoroughly in Shadow Mode (`DRY_RUN=true`) before going live.

---

## 1. Batteries (`adapters/batteries/`)

| Adapter (`battery.type`) | Hardware / Protocol | Tier | `EXPORT` | Hardware Target SoC | PV in `HOLD` | Maintainer |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `marstek_venus_e3` | Marstek Venus E 3.0 (wired Modbus TCP `:502`, FW V144+) | **Core** | Yes | Yes (`42011`) | Yes (`44003=0`) | `@gertjangj87-ops` |
| `simulator` | Full stateful virtual battery (SoC, 2-tier RTE, SQLite persistence) | **Core** | Yes | Yes | Yes | `@gertjangj87-ops` |

*Community opportunities:* Zendure Hyper / SolarFlow, Sessy, Victron GX (Modbus), Anker SOLIX, Hoymiles MS-A2, SolarEdge. See [batteries/README.md](../src/venuspilot/adapters/batteries/README.md).

## 2. Electricity Prices & Tariffs (`adapters/prices/`)

| Adapter (`prices.type`) | Region / Market | Resolution | Tier | Maintainer |
| :--- | :--- | :---: | :---: | :--- |
| `entsoe` | Pan-European official ENTSO-E A44 (`NL`, `DE_LU`, `BE`, `FR`, `AT`, `DK`, `SE`, `ES`, `PT`, `NO`, `PL`, `CZ`; requires `ENTSOE_API_KEY`; supports `fallback_type`) | 15 min / 60 min | **Core** | `@gertjangj87-ops` |
| `energyzero_nl` | Netherlands (EPEX SPOT NL, zero-config, public v1 + legacy fallback) | 15 min | **Core** | `@gertjangj87-ops` |
| `epex_predictor` | Optional `b3nn0/EpexPredictor` ML forecast tail appended strictly after official EPEX (`prices.forecast.enabled`, Compose profile `predictor`) | 15 min (72h–7d) | **Community** | `@gertjangj87-ops` |

Built-in tariff models (`prices.tariff.type`): `nl_dynamic_2027` (with optional positive-spot `sell_bonus_multiplier`), `fixed`, `passthrough`.

*Community opportunities:* Nord Pool, Tibber, Frank Energie, aWATTar, Octopus Energy UK. See [prices/README.md](../src/venuspilot/adapters/prices/README.md).

## 3. Solar Forecasts (`adapters/solar/`)

| Adapter (`solar.type`) | Source | API Key Required? | Tier | Maintainer |
| :--- | :--- | :---: | :---: | :--- |
| `open_meteo` | Open-Meteo `minutely_15` tilted GTI + DNI/DHI (multi-plane + NNLS growth model) | No | **Core** | `@gertjangj87-ops` |
| `none` | No PV panels (0 network calls) | No | **Core** | `@gertjangj87-ops` |

*Community opportunities:* Forecast.Solar, Solcast, KNMI Harmonie. See [solar/README.md](../src/venuspilot/adapters/solar/README.md).

## 4. Smart Meters & P1 Sources (`adapters/meters/`)

| Adapter (`meter.type` / `source_type`) | Hardware / Protocol | Tier | Maintainer |
| :--- | :--- | :---: | :--- |
| `p1_bridge_http` | Standalone `p1-bridge` HTTP JSON client | **Core** | `@gertjangj87-ops` |
| `homey_dongle_ws` *(P1 source)* | Homey Energy Dongle Local API WebSocket (DSMR 4/5 with strict CRC16) | **Core** | `@gertjangj87-ops` |

*Community opportunities:* HomeWizard P1 Wi-Fi Meter, Shelly Pro 3EM, USB serial DSMR cable, ESPHome TCP P1, MQTT DSMR-reader. See [meters/README.md](../src/venuspilot/adapters/meters/README.md).

## 5. Smart-Home & External Integration (Pure REST API)

VenusPilot intentionally keeps smart-home hub logic **outside** the core controller. Any platform (standalone Homey SDK 3 app, Home Assistant REST sensors/automations, Node-RED, or scripts) integrates via the local HTTP API (`GET /api/live`, `GET /api/status` incl. `today` & `alarms`, `GET /api/schedule`, `POST /api/ev`, `POST /api/pv`, `POST /api/state`, `POST /api/override`) and embeds `/live` or `/schedule`.

## 6. Sidecars (`deploy/realtime_meter/` & `docker-compose.yml`)

| Compose Profile | Component | Tier | Notes |
| :--- | :--- | :---: | :--- |
| `p1-bridge,astrameter` | Standalone P1-Bridge + AstraMeter (virtual CT002 / Shelly + low-load hysteresis) | **Core** | Default for Marstek without physical CT |
| `p1-bridge,uni-meter` | Standalone P1-Bridge + `uni-meter` | **Experimental** | Community alternative for Shelly/EcoTracker emulation |
| `p1-bridge` or *(empty)* | Physical CT clamp (CT002/CT003, Shelly Pro 3EM) or Simulator Mode | **Core** | No virtual meter container needed |
| `...,predictor` | `b3nn0/EpexPredictor` local LightGBM sidecar (`ghcr.io/b3nn0/epexpredictor:main`) | **Community** | Optional 72h–7d ML price tail (~0.6–1.0 GB RAM; recommended >= 3–4 GB VM) |
