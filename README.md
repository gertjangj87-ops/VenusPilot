# VenusPilot

> **Language / Taal:** **English** · [Nederlands](docs/nl/README.md) · **License:** [MIT](LICENSE)

**VenusPilot** is an open-source, 100% local optimizer for home batteries — built as a modular **Core + Adapters** platform with a clean local REST API and built-in web dashboards (`/live` and `/schedule`), so any smart-home hub (Homey, Home Assistant, Node-RED) can integrate without coupling hub code into the controller.

Instead of blindly discharging a battery 24/7 or relying on an opaque vendor cloud, VenusPilot plans 36 hours ahead on official quarter-hour day-ahead prices — and optionally up to **72 hours–7 days** with a local ML forecast tail (`b3nn0/EpexPredictor`) — using deterministic Linear Programming (SciPy HiGHS). It fills the battery from solar surplus or cheap/negative grid prices, discharges during the most expensive hours, exports back to the grid only when genuinely profitable, and stays idle when spreads do not beat conversion loss and wear.

> [!NOTE]
> **Built-in regional defaults:** Out of the box, VenusPilot ships with Dutch defaults (2027 dynamic tariffs without net metering, `entsoe` / `energyzero_nl` 15-minute EPEX SPOT, DSMR P1 smart meter, `Europe/Amsterdam`). Because taxes, VAT, export rules, capacity tariffs, and bidding zones differ per country, **cost and savings outcomes vary outside the Netherlands** — configure `prices/` and `tariff` to match your local market.

---

## How It Works

### Two Clean Control Speeds

- **Sub-second zero-export (optional fast layer):** A physical CT clamp or a lightweight sidecar (such as AstraMeter with low-load hysteresis or `uni-meter`) mirrors net smart-meter power so the battery reacts to appliances and passing clouds within ~1 second.
- **15-minute strategic planning (`venuspilot`):** Every quarter-hour, the LP optimizer plans across official day-ahead prices (plus an optional `EpexPredictor` tail, recommended `72h` / `288` quarters) and multi-day solar forecasts, with optional **2-tier power efficiency** (preferring a quieter, higher-RTE sweet spot and scaling up to full inverter power only when spreads justify it). It chooses one of **five modes**:
  - **`CHARGE`** — Grid-charge during cheap or negative hours, sized to leave room for expected solar surplus.
  - **`DISCHARGE`** — Run normal self-consumption during high-price periods (while still absorbing unexpected PV surplus).
  - **`EXPORT`** — Actively feed stored energy back to the grid when export prices genuinely beat charge/opportunity cost, efficiency loss, wear, and margin (automatically disabled if a battery driver does not support export).
  - **`HOLD`** — Preserve charge for pricier hours later while still capturing unexpected solar surplus.
  - **`EV_PAUSE`** — Engage immediately (`< 1 s`) when an EV charger starts so the home battery does not drain into the car.

### Self-Adapting, Local & Hardware-Safe

- **Load Profile 2.0 & Calibration 2.0:** Automatically learns your **battery-coverable household load** (capped at `max_discharge_w` across 5 daily blocks, upgrading smoothly to a **24-hour weekday/weekend hourly profile** after ≥ 7 days), a clean `away` floor (`04:00–07:00` P25), solar yield (`pv_factor` plus an optional 4-plane **NNLS multi-plane** growth model using Open-Meteo DNI/DHI), real **usable battery capacity** (`measured_usable_kwh`), **standby loss** separated from cycle **round-trip efficiency** (`measured_rte`), and **BMS SoC drift** on every 100% balance.
- **Safe by default:** Starts in **Shadow Mode (`DRY_RUN=true`)** with zero battery writes. Uses write-on-change, read-back verification, a drift circuit breaker, BMS glitch filtering, hardware target-SoC stop limits, persistent manual overrides/EV state in SQLite, and peak-aware 7–14 day 100% LFP cell balancing.
- **Pure API & built-in dashboards:** Works completely standalone with `/live` (real-time energy flow, 10m rolling chart & full Calibration 2.0 view), `/schedule` (strategic chart with shadow-price explanations & predicted-tail indicator), and interactive Swagger UI (`/docs`).

---

## Modular Architecture (Core + Adapters)

Everything hardware-, market-, or hub-specific lives in its own adapter folder under [`src/venuspilot/adapters/`](src/venuspilot/adapters/README.md) (or Docker Compose profile under [`deploy/realtime_meter/`](deploy/realtime_meter/README.md)):

| Building Block | Built-in Options | Folder & Guide |
| :--- | :--- | :--- |
| **Home Battery** | `marstek_venus_e3`, `simulator` | [adapters/batteries/](src/venuspilot/adapters/batteries/README.md) |
| **Prices & Tariffs** | `entsoe` (pan-EU A44 + `fallback_type`), `energyzero_nl`, optional `epex_predictor` tail (`nl_dynamic_2027`, `fixed`, `passthrough`) | [adapters/prices/](src/venuspilot/adapters/prices/README.md) |
| **Solar Forecast** | `open_meteo` (tilted GTI + DNI/DHI multi-plane), `none` (no PV) | [adapters/solar/](src/venuspilot/adapters/solar/README.md) |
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
docker compose up -d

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
| `GET /api/live` | No | Real-time 1s grid meter, derived home load, `pv_charging`, `curtail_pv_recommended` & RAM-cached battery |
| `GET /api/status` | No | Battery, meter, daily totals (`today`), Calibration 2.0 & Load Profile 2.0, EV/presence, override & structured `alarms` |
| `GET /api/schedule` | No | Current strategic LP plan (36h–7d, incl. `is_predicted` flags & shadow-price reasons) + calibration/battery snapshot |
| `GET /live` | No | Self-contained real-time energy flow, 10m rolling chart & Calibration 2.0 dashboard |
| `GET /schedule` | No | Self-contained HTML/SVG strategic schedule dashboard (iframe-ready) |
| `GET /api/logs` | Yes | Bounded in-memory & SQLite event logs with secret masking |
| `POST /api/ev` | Yes | EV charging start (`EV_PAUSE` `< 1 s`) / stop (debounced) webhook |
| `POST /api/pv` | Yes | Optional live solar power push (`power_w`) or 15m PV history backfill (`slots`) |
| `POST /api/state` | Yes | Household presence state (`home` / `away`, optional `ttl_hours`) |
| `POST /api/override` | Yes | Temporary manual override (`AUTO`, `CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`, persisted across restarts) |

---

## Documentation

- **[Installation & Configuration Guide](docs/installation_and_configuration.md):** Step-by-step setup for any Docker host, adapter selection, Compose profiles (incl. `predictor`), Shadow Mode checklist, webhooks, and safe upgrades (`scripts/deploy.sh`).
- **[Architecture & Control Overview](docs/architecture_and_control.md):** How the two control speeds, LP optimization (incl. 2-tier efficiency & shadow prices), Load Profile 2.0, Calibration 2.0, hardware safeguards, and modular adapters fit together.
- **[Adapter Compatibility Matrix](docs/compatibility.md):** Supported hardware, price/solar/meter providers, support tiers, and maintainers.
- **[Simulation Report & Parameter Study](docs/simulation_report.md):** Calibrated Dutch 2027 closed-loop study across 37 scenarios (20 household/battery/PV + 13 parameter sensitivities + 4 stress tests) and 5 SVG charts (`python scripts/simulate.py`).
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
