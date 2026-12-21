# VenusPilot

> **Language / Taal:** **English** · [Nederlands](docs/nl/README.md)

VenusPilot is a local controller for the Marstek Venus E 3.0 home battery, designed to run in Docker (for example on Proxmox) alongside AstraMeter and Homey Pro / Self-Hosted.

The goal is straightforward: fill the battery with surplus solar energy or cheap grid electricity, and discharge it when electricity is most expensive. For a few cents of price spread, the battery stays idle so it does not wear unnecessarily.

> [!NOTE]
> **Geographic focus — Netherlands:** VenusPilot is designed and calibrated specifically for the **Netherlands** (Dutch 2027 post-net-metering dynamic tariffs, Dutch 15-minute EPEX SPOT via EnergyZero, DSMR P1 smart meters, Dutch 800 W plug-in rules, `Europe/Amsterdam`, and Dutch solar/household benchmarks). Electricity taxes, VAT, export/feed-in tariffs, capacity/peak demand charges (e.g., Belgium's *capaciteitstarief* or Germany's EEG rules), grid regulations, and bidding-zone prices differ significantly by country — so **all cost, profit, payback, and optimization outcomes may differ substantially outside the Netherlands** and will require adapting `config.yaml` (and potentially the price/meter data sources).

## How It Works

### Two Control Speeds

Control is split cleanly into two independent layers:

- **Every second:** net grid power from the smart meter is read continuously. When a kettle turns on or a cloud passes over the panels, the battery adjusts within roughly one second to keep net grid exchange at zero.
- **Every 15 minutes:** the strategic planner looks up to 36 hours ahead using real 15-minute EPEX prices (including tomorrow's prices once published around 13:05 CET) and a local solar forecast. That way it accounts for both current prices and expected solar generation.

### Deterministic Math Instead of AI

Planning is not a black box, but a deterministic Linear Program (SciPy HiGHS). Every quarter-hour accounts for real costs: round-trip conversion loss (`measured_rte`), battery wear (`€ 0.02/kWh` discharged), an extra arbitrage margin on grid charging and grid export (`€ 0.01/kWh`), and separate buy and export tariffs (including negative prices). The battery only charges from or exports to the grid when the price spread genuinely covers those costs.

For each 15-minute slot, VenusPilot selects one of five modes:

- **Charge (`CHARGE`):** draw cheap or negatively priced grid power for a pricier peak later, limited to what still fits alongside expected solar surplus.
- **Discharge (`DISCHARGE`):** run self-consumption during the most expensive quarters of the day (while still absorbing unexpected PV surplus automatically).
- **Export (`EXPORT`):** actively feed stored power back to the grid via Force Discharge (`42010 = 2`, `42021 = W`) during rare, genuinely lucrative price spikes where export revenue beats charge/opportunity cost + RTE + wear + margin (`allow_grid_export_arbitrage: true`).
- **Hold (`HOLD`):** preserve stored charge for pricier hours later. If unexpected solar surplus appears, it is still stored automatically.
- **EV Pause (`EV_PAUSE`):** engages immediately (`< 1 s`) when the EV charger starts so the home battery does not discharge into the car with double conversion losses.

Small price fluctuations around the economic boundary are ignored (`mode_hysteresis_eur: 0.015`, `min_charge_block_quarters: 2`) to prevent restless switching and EEPROM wear.

### Self-Adapting Calibration

There are no weekly schedules or holiday calendars to maintain. Using the past 7 completed days (with exponential recency weighting, half-life 5 days), VenusPilot learns recency-weighted `P25`/`P50`/`P75` consumption across five daily blocks: `night` (00–07), `morning` (07–12), `afternoon` (12–17), `evening_peak` (17–21), and `late_evening` (21–24), feeding Tukey's trimean (`0.25·P25 + 0.50·P50 + 0.25·P75`) into the LP and `P75` into PV unmasking. A single night dining out or a heavy laundry day barely shifts the profile, whereas running air conditioning every afternoon during a heatwave adapts the plan within a few days. In the same way, it tracks real solar yield versus the weather forecast (`pv_factor`) and real round-trip efficiency (`measured_rte`).

### Local and Safe

Everything runs locally on your LAN. Whenever grid charging starts, VenusPilot writes an explicit stop target (`42011 TARGET_SOC`) directly to the battery. If your server or internet drops out, the battery stops charging on its own and falls back to normal self-consumption. Every mode change is verified via Modbus read-back, protected by a drift circuit breaker against flash/EEPROM wear.

Every one to two weeks, VenusPilot charges the battery to 100% to balance the LFP cells—preferring sunny or cheap slots and automatically pausing during price peaks. The built-in `/schedule` dashboard shows the exact reasoning for every quarter-hour.

There are honest limits too: on the very first day of a heatwave or an unexpected dinner party, VenusPilot cannot know in advance that demand will spike—though it replans every 15 minutes from the real SoC. Expect a calm, predictable controller that extracts what is realistically available from an 800 W / 4.7 kWh battery.

## Architecture Overview

The stack consists of three Docker containers:

1. **`p1-bridge`** (`0.0.0.0:8081`, host-bound to `127.0.0.1:8081` only)
   Reads raw DSMR telegrams over an auto-reconnecting WebSocket from the Homey Energy Dongle, enforces strict ASCII and CRC16 validation (`allow_empty_crc=False`), computes net total power (`1-0:1.7.0 - 1-0:2.7.0`), and serves `/api/p1`. Running it in a separate container ensures `venuspilot` restarts never interrupt AstraMeter's 1-second loop.
2. **`astrameter`** (`network_mode: host`)
   Emulates a virtual Marstek CT002 over UDP using `http://127.0.0.1:8081/api/p1`. The Marstek runs in native *Self-Consumption* mode and tracks zero grid export in roughly 0.6–1.0 seconds.
3. **`venuspilot`** (port `8080` + SQLite WAL)
   - Fetches 15-minute EPEX prices (96 quarters/day via EnergyZero Public v1) and Open-Meteo 15m GTI forecasts, caching both in SQLite so restarts during external API outages continue planning seamlessly.
   - Solves the 36-hour LP every 15 minutes (`:00/:15/:30/:45 + 3s`) and on EV events in AC-dischargeable kWh (`0..4.70 kWh` over `12%..100%` SoC). Pre-configured for 2027 Zonneplan tariffs (`1.21 * epex + 0.1265` buy, `epex + 0.0200` export), `€ 0.02/kWh` wear per discharged kWh, `€ 0.01/kWh` arbitrage safety margin, and split house-offset vs. grid-export trading (`allow_grid_export_arbitrage: true`).
   - Drives the Marstek via Modbus TCP (`:502`, with `timeout=2s`, `retries=0`, `reconnect_delay=0`, and TCP keepalives) with `42011 TARGET_SOC` crash safety, Force Discharge (`42010=2` / `42021=W`) for `EXPORT`, per-register write-on-change, read-back verification, drift circuit breaker, BMS 0% glitch filtering, and 7–14 day 100% cell balancing.
   - Calibrates the 5-block load profile (`load_profile_w`, recency-weighted `P25`/`P50`/`P75` Tukey trimean over 7 daily means), physical `pv_factor`, and SoC-compensated `measured_rte` in SQLite (WAL, 4 tables incl. bounded `event_log`), with automated daily backups at `03:20` (7-day retention).
   - Pushes 7 fields (`Base load` = `night` block) to a Homey Advanced Virtual Device via a Homey Local API Key, serves `/schedule` as a single-request, zero-`innerHTML` iframe widget for Homey Dashboard, and exposes bounded logs (`GET /api/logs`) plus interactive Swagger UI (`/docs`).

## HTTP API & Interactive Swagger (`/docs`)

VenusPilot serves its local LAN API on port `8080` with interactive OpenAPI documentation at `http://<host-ip>:8080/docs` (Swagger UI, with **Authorize** for `X-API-Key`), `/redoc`, and `/openapi.json`:

| Method & Path | Auth (`X-API-Key`) | Purpose |
| :--- | :---: | :--- |
| `GET /health` | No | Process & background-loop liveness (`200` / `503`) |
| `GET /api/status` | No | Live battery telemetry, P1 reading, calibration, EV & override state |
| `GET /api/schedule` | No | Current 36-hour LP schedule + widget status fields (single request) |
| `GET /schedule` | No | Self-contained HTML/SVG dashboard iframe for Homey |
| `GET /api/logs` | Yes | Query bounded in-memory ring buffer (`memory`) & SQLite `event_log` (`db`) with secret masking |
| `POST /api/ev` | Yes | EV charging start (`EV_PAUSE` `< 1 s`) / stop (`45 s` debounce) webhook |
| `POST /api/override` | Yes | Temporary manual override (`AUTO`, `CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`) |
| `GET /docs`, `/redoc`, `/openapi.json` | No | Interactive Swagger UI, ReDoc, and OpenAPI JSON schema |

## Documentation

- **[Installation & Configuration Guide](docs/installation_and_configuration.md):** comprehensive step-by-step setup for Marstek Venus E 3.0, Homey Energy Dongle, Docker/Proxmox, `.env`, `config.yaml`, AstraMeter, Homey AVD & Flows, Shadow Mode checklist, going live, backups, and troubleshooting.
- **[Architecture & Control Reference](docs/architecture_and_control.md):** deep technical specification covering the three layers, DSMR/CRC16, 2027 tariff formulas, LP formulation, multi-pass mode mapping & PV unmasking, Modbus TCP register map & write sequences, watchdogs, cell balancing, calibration, and failure modes.
- **[Comprehensive Simulation Report & Parameter Study](docs/simulation_report.md):** calibrated Dutch closed-loop simulation across 59 scenarios (~444,700 15-min LP solves) comparing 1/2/4-person households, 1–3 batteries (800 W & unrestricted), with/without PV, 23 parameter sensitivities (including `EXPORT` trading and `0.00–0.10` wear hurdles), and 6 SVG charts, reproducible via `python scripts/simulate.py`.
- **[Git Way of Working & Release Process](docs/git_workflow.md):** lightweight `main` / `develop` branching model, Release Candidate (`v0.1.0-rc.x`) to `v1.0.0` versioning, Proxmox tag deployment & rollback, and CI guidelines.
- **[Nederlandse documentatie](docs/nl/README.md):** [Installatie & Configuratie (NL)](docs/nl/installation_and_configuration.md) · [Technische documentatie (NL)](docs/nl/architecture_and_control.md).

## Quick Start

> For full step-by-step instructions, Homey setup, and the Shadow Mode verification checklist, see the [Installation & Configuration Guide](docs/installation_and_configuration.md).

```bash
# 1. Copy example configs and fill in your local IPs, credentials, and roof geometry
cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini

# 2. Build the shared image once and run live pre-flight checks (before going live)
docker compose build p1-bridge
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus --test-neutral --test-charge-order
docker compose run --rm venuspilot python -m venuspilot.cli probe-homey
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50

# 3. Start in Shadow Mode (DRY_RUN=true in .env — zero Modbus writes)
docker compose up -d

# 4. Go live after verifying Shadow Mode (set DRY_RUN=false in .env)
docker compose up -d venuspilot

# 5. Weekly operational report & offline regret analysis on your real data
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03
```

## Local Development & Testing

GitHub Actions (`.github/workflows/ci.yml`) runs on every push and pull request to `main` and `develop` (plus `v*` release tags) on `ubuntu-latest` (`linux/amd64`, Python 3.12) with strict hash-pinned lockfile installation (`--require-hashes --no-deps`), `compileall`, `ruff check`, `config/config.yaml.example` validation, Markdown table & GitHub-safe MathJax verification (including `docs/nl/`), and `pytest -v`. See [Git Way of Working](docs/git_workflow.md) for branching and tagging conventions.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --require-hashes --no-deps -r requirements.lock
pip install pytest pytest-asyncio respx ruff
PYTHONPATH=src pytest -v
ruff check src tests scripts
```
