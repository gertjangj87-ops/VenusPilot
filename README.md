# VenusPilot

> **Language / Taal:** **English** · [Nederlands](docs/nl/README.md) · **License:** [MIT](LICENSE)

**VenusPilot** is an open-source, 100% local optimizer for home batteries — born for the Marstek Venus E 3.0 and structured as a modular **Core + Adapters** platform with a clean local REST API and built-in dashboards (`/live` and `/schedule`) so any smart-home hub (Homey, Home Assistant, Node-RED) can integrate without coupling hub code into the controller.

Instead of blindly discharging a battery 24/7 or relying on an opaque vendor cloud, VenusPilot plans up to 36 hours ahead using deterministic math (Linear Programming). It fills the battery from solar surplus or cheap/negative grid prices, discharges during the most expensive hours, exports back to the grid only when genuinely profitable, and stays idle when spreads are too small to beat conversion loss and wear.

> [!NOTE]
> **Built-in regional defaults:** Out of the box, VenusPilot ships with Dutch defaults (2027 dynamic tariffs without net metering, EnergyZero NL 15-minute EPEX SPOT, DSMR P1 smart meter, `Europe/Amsterdam`). Because electricity taxes, VAT, export rules, capacity tariffs, and bidding zones vary per country, **cost and savings outcomes differ outside the Netherlands** — use the modular `prices/` and `tariff` adapters to tailor VenusPilot to your local market.

---

## How It Works

### Two Clean Control Speeds

- **Sub-second zero-export (optional fast layer):** A physical CT clamp or a lightweight sidecar (such as AstraMeter or `uni-meter`) mirrors your net smart-meter power so the battery reacts to appliances and passing clouds within ~1 second.
- **15-minute strategic planning (`venuspilot`):** Every quarter-hour, the planner optimizes across up to 36 hours of official quarter-hour electricity prices (or 72 hours to 7 days with the optional `epex_predictor` forecast tail) and multi-day solar forecasts, choosing one of **five modes**:
  - **`CHARGE`** — Grid-charge during cheap or negative hours, sized to leave room for expected solar surplus.
  - **`DISCHARGE`** — Run normal self-consumption during high-price periods (while still absorbing unexpected PV surplus).
  - **`EXPORT`** — Actively feed stored energy back to the grid when export prices genuinely beat charge/opportunity cost, efficiency loss, wear, and safety margin (automatically disabled if a battery driver does not support export).
  - **`HOLD`** — Preserve charge for pricier hours later while still capturing unexpected solar surplus.
  - **`EV_PAUSE`** — Engage immediately (`< 1 s`) when an EV charger starts so the home battery does not drain into the car.

### Self-Adapting, Local & Hardware-Safe

- **No manual schedules:** VenusPilot learns your household consumption across five daily blocks (`night`, `morning`, `afternoon`, `evening_peak`, `late_evening`) using recency-weighted `P25`/`P50`/`P75` quantiles over the past week, alongside real solar yield (`pv_factor`) and real round-trip efficiency (`measured_rte`).
- **Safe by default:** Starts in **Shadow Mode (`DRY_RUN=true`)** with zero battery writes. Uses write-on-change, read-back verification, a drift circuit breaker, BMS glitch filtering, hardware target-SoC stop limits, and periodic 7–14 day 100% LFP cell balancing that pauses automatically during price peaks.
- **Pure API & built-in dashboards:** Works completely standalone with its built-in `/live` real-time energy flow + calibration view, `/schedule` strategic chart, and interactive Swagger UI (`/docs`). External smart-home hubs (such as a dedicated Homey SDK 3 app or Home Assistant) connect cleanly over the local REST API.

---

## Modular Architecture (Core + Adapters)

Everything hardware-, market-, or hub-specific lives in its own adapter folder under [`src/venuspilot/adapters/`](src/venuspilot/adapters/README.md) (or Docker Compose profile under [`deploy/realtime_meter/`](deploy/realtime_meter/README.md)):

| Building Block | Built-in Options | Folder & Guide |
| :--- | :--- | :--- |
| **Home Battery** | `marstek_venus_e3`, `simulator` | [adapters/batteries/](src/venuspilot/adapters/batteries/README.md) |
| **Prices & Tariffs** | `energyzero_nl`, `entsoe` (pan-EU A44 + `fallback_type`), `epex_predictor` tail (`nl_dynamic_2027`, `fixed`, `passthrough`) | [adapters/prices/](src/venuspilot/adapters/prices/README.md) |
| **Solar Forecast** | `open_meteo`, `none` (no PV) | [adapters/solar/](src/venuspilot/adapters/solar/README.md) |
| **Smart Meter / P1** | `p1_bridge_http`, `dsmr_bridge` (`homey_dongle_ws`) | [adapters/meters/](src/venuspilot/adapters/meters/README.md) |
| **1s Real-Time Meter** | Compose profiles: `astrameter`, `uni-meter`, or physical CT | [deploy/realtime_meter/](deploy/realtime_meter/README.md) |

See the full **[Adapter Compatibility Matrix](docs/compatibility.md)** and **[Contributing Guide](CONTRIBUTING.md)** if you want to add support for your own hardware or region.

---

## Quick Start (Any Docker Host)

> For full setup instructions, adapter examples, and the Shadow Mode checklist, see the **[Installation & Configuration Guide](docs/installation_and_configuration.md)**.

```bash
# 1. Copy starter configs and select your adapters + COMPOSE_PROFILES
cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini  # only if using AstraMeter

# 2. Build once and inspect available adapters & pre-flight checks
docker compose build venuspilot
docker compose run --rm venuspilot python -m venuspilot.cli list-adapters
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50

# 3. Start in Shadow Mode (DRY_RUN=true in .env — zero battery writes)
docker compose up -d

# 4. Go live once Shadow Mode looks right (set DRY_RUN=false in .env)
docker compose up -d venuspilot

# 5. Weekly report & offline regret analysis on your real history
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03
```

---

## Local HTTP API & Dashboards (`/live`, `/schedule` & `/docs`)

VenusPilot exposes a local LAN API on port `8080` with interactive Swagger UI at `http://<host-ip>:8080/docs`:

| Endpoint | Auth (`X-API-Key`) | Purpose |
| :--- | :---: | :--- |
| `GET /health` | No | Process & scheduler liveness (`200` / `503`) |
| `GET /api/live` | No | Real-time 1s grid meter, derived home load & RAM-cached battery (zero extra Modbus polls) |
| `GET /api/status` | No | Battery, meter, calibration (`P25`/`P50`/`P75` + 24h/7d accuracy), EV, override & structured `alarms` |
| `GET /api/schedule` | No | Current strategic LP plan (36h–7d, incl. `is_predicted` flags) and status snapshot |
| `GET /live` | No | Self-contained real-time energy flow, 10m rolling chart & calibration dashboard |
| `GET /schedule` | No | Self-contained HTML/SVG strategic schedule dashboard (iframe-ready) |
| `GET /api/logs` | Yes | Bounded in-memory & SQLite event logs with secret masking |
| `POST /api/ev` | Yes | EV charging start (`EV_PAUSE` `< 1 s`) / stop (debounced) webhook |
| `POST /api/pv` | Yes | Optional live solar power push (`power_w`) or 15m PV history backfill (`slots`) |
| `POST /api/state` | Yes | Household presence state (`home` / `away`, optional `ttl_hours`) |
| `POST /api/override` | Yes | Temporary manual override (`AUTO`, `CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`) |

---

## Documentation

- **[Installation & Configuration Guide](docs/installation_and_configuration.md):** Step-by-step setup for any Docker host, adapter selection, Compose profiles, Shadow Mode checklist, smart-home/EV webhooks, and operations.
- **[Architecture & Control Overview](docs/architecture_and_control.md):** How the two control speeds, LP optimization, self-calibration, hardware safeguards, and modular adapters fit together.
- **[Adapter Compatibility Matrix](docs/compatibility.md):** Supported hardware, providers, support tiers, and maintainers.
- **[Simulation Report & Parameter Study](docs/simulation_report.md):** Calibrated Dutch closed-loop study across 59 scenarios (~444,700 15-min LP solves), 23 parameter sensitivities, and 6 SVG charts (`python scripts/simulate.py`).
- **[Contributing](CONTRIBUTING.md) · [Security & Safety](SECURITY.md) · [Git Workflow](docs/git_workflow.md)**
- **[Nederlandse documentatie](docs/nl/README.md):** [Installatie & Configuratie (NL)](docs/nl/installation_and_configuration.md) · [Architectuur & Aansturing (NL)](docs/nl/architecture_and_control.md).

## Local Development & Testing

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --require-hashes --no-deps -r requirements.lock
pip install pytest pytest-asyncio respx ruff
PYTHONPATH=src pytest -v
```

Licensed under the **[MIT License](LICENSE)**.
