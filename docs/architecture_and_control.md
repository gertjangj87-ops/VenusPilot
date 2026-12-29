# VenusPilot — Architecture & Control Overview

> **Language / Taal:** **English** · [Nederlands](nl/architecture_and_control.md) · [Overview](../README.md) · [Installation](installation_and_configuration.md)

This document explains *how* VenusPilot makes decisions, *why* the architecture is split the way it is, and how hardware safety and self-calibration work — focusing on the solution rather than low-level code internals.

---

## 1. The Big Picture: Two Control Speeds + Core & Adapters

Controlling a home battery reliably involves two very different timescales:
1. **Fast zero-export (~1 second):** Reacting immediately to a kettle turning on or a cloud passing over solar panels.
2. **Strategic planning (15 minutes, 36h–72h+ lookahead):** Deciding *when* to charge from the grid, *when* to save stored energy for a pricier evening peak, *when* to export back to the grid, and *when* to pause for an EV — using official day-ahead prices (`entsoe` or `energyzero_nl`, with optional automatic fallback) plus an optional local ML forecast tail (`b3nn0/EpexPredictor`, recommended `72h` / `288` quarters) that is seamlessly replaced as soon as official prices publish around `13:05 CET`.

VenusPilot deliberately **separates** those two layers so strategic restarts or software updates never interrupt sub-second balancing, and encapsulates every external dependency behind a small, swappable **adapter**:

```mermaid
flowchart LR
    subgraph Fast["Fast Layer (~1s zero-export)"]
        MeterHW["Smart Meter / CT Clamp"] --> Sidecar["Physical CT or Virtual Meter Sidecar (AstraMeter / uni-meter)"]
        Sidecar -->|"~1s zero-export"| BattHW["Home Battery"]
    end

    subgraph VP["VenusPilot Core (Docker :8080)"]
        Core["LP Planner · Calibration 2.0 · Safety · SQLite · HTTP API"]
        A_Batt["Battery Adapter"]
        A_Price["Price & Tariff Adapter"]
        A_Solar["Solar Adapter"]
        A_Meter["Meter Adapter"]

        Core <--> A_Batt
        Core <-- A_Price
        Core <-- A_Solar
        Core <-- A_Meter
    end

    A_Batt <-->|"15m modes + 30s telemetry"| BattHW
    A_Meter <--|"30s net power + kWh"| MeterHW
    A_Price <--|"15m day-ahead + optional ML tail"| Market["ENTSO-E / EnergyZero / EpexPredictor"]
    A_Solar <--|"15m GTI + DNI/DHI"| Weather["Solar Forecast API"]
    Core <-->|"REST API (/api/*) + /live & /schedule"| Clients["Browser / Homey App / Home Assistant"]
```

- **Vendor-neutral core (`src/venuspilot/core/`):** Contains the LP optimizer, Load Profile 2.0 & Calibration 2.0, shared battery safety guards (BMS glitch filter + LFP cell balancing), SQLite WAL storage, bounded non-blocking logging, and the local REST API + `/live` & `/schedule` dashboards. It has **zero** vendor-specific or smart-home hub logic.
- **Swappable adapters (`src/venuspilot/adapters/`):** Batteries, price feeds, solar providers, and smart-meter readers each live in their own folder with a clear protocol contract, starter template, and automated contract test suite.
- **Optional sidecars (`deploy/realtime_meter/` & `docker-compose.yml`):** Managed via Docker Compose profiles (`astrameter`, `uni-meter`, `predictor`, or none when using a physical CT clamp or official-only prices).

---

## 2. How the Strategic Optimizer Thinks

Every 15 minutes (and immediately on EV, presence, or override events), VenusPilot solves a deterministic **Linear Program (LP)** using SciPy HiGHS across all available 15-minute slots (up to 36h official, or 72h–7d with `EpexPredictor`, typically solved in 10–50 ms).

### 2.1 Separate Buy & Export Prices (Including Negative Prices)

Most post-net-metering dynamic contracts pay a different rate for buying power than for exporting it. VenusPilot models both explicitly (defaulting to the Dutch 2027 dynamic formula, customizable via `prices.tariff`):

```math
p_{\text{buy}}(t) = (1 + \text{VAT}) \cdot p_{\text{spot}}(t) + c_{\text{markup}} + c_{\text{tax}}
```

For export, $`p_{\text{sell}}(t)`$ uses $`p_{\text{spot}}(t) + c_{\text{bonus}}`$ and optionally applies a positive-spot multiplier (`sell_bonus_multiplier`, guarded strictly for $`p_{\text{spot}}(t) > 0`$ so negative prices are never amplified). Crucially, $`p_{\text{sell}}(t)`$ is **never clamped to zero**: when spot prices turn negative, the optimizer recognizes that exporting surplus PV costs money and prioritizes absorbing solar power into the battery — and raises `curtail_pv_recommended` if the battery is full or saturated while exporting at a negative price.

> **Geographic scope:** Built-in defaults and simulations target the Netherlands (no net metering, flat per-kWh grid tariff). Regions with peak-demand/capacity charges (e.g. Belgium) or fixed feed-in regimes (e.g. Germany's EEG) can adjust `prices.tariff` or plug in regional adapters.

### 2.2 Usable AC Capacity & 2-Tier Power Efficiency

Rather than double-counting Depth-of-Discharge and inverter efficiency, the optimizer tracks battery state directly in **usable AC-dischargeable kWh** (recommended Marstek Venus E 3.0 default: `4.10 kWh` across `15% .. 100%` SoC, continuously refined by `measured_usable_kwh`):

```math
e_{t+1} = e_t + \text{RTE} \cdot (c_{\text{grid}, t} + c_{\text{pv}, t}) - (d_{\text{house}, t} + d_{\text{export}, t})
```

To reflect real inverter efficiency curves while staying 100% linear/convex (no MILP), both charging and discharging support an optional **2-tier efficiency split** (`charge_low_tier_w`, `discharge_low_tier_w`, and `*_high_tier_rte_penalty`):
- The LP fills the quieter, more efficient **low tier** first (e.g. up to `1500 W`).
- It only scales into the **high tier** (e.g. `1500–2500 W`, carrying a small extra RTE penalty) when a short cheap dip, solar peak, or steep evening spike makes the extra power worthwhile.
- On `800 W` setups (where `low_tier_w >= max_w`) or when penalty = `0.0`, this automatically collapses to a single tier.
- Inefficient ultra-low discharge (`< 60 W`) is handled outside the LP in the 1-second meter layer (`MIN_DISCHARGE_POWER` + `MIN_POWER_HYSTERESIS` in AstraMeter).

### 2.3 Economic Objective, Break-Even & Shadow Prices

The LP minimizes total electricity cost plus battery wear over the horizon, crediting remaining stored energy at the end of the horizon with a conservative full-day terminal value ($`v_{\text{end}}`$):

```math
\min \sum_{t=0}^{N-1} \Big( (p_{\text{buy}, t} + m_{\text{arb}})\, c_{\text{grid}, t} + p_{\text{sell}, t}\, c_{\text{pv}, t} + (c_{\text{deg}} - p_{\text{buy}, t})\, d_{\text{house}, t} + (c_{\text{deg}} + m_{\text{arb}} - p_{\text{sell}, t})\, d_{\text{export}, t} \Big) - v_{\text{end}} \cdot e_N
```

With the default parameters ($`c_{\text{deg}} = €\ 0.02/\text{kWh}`$ discharged, $`m_{\text{arb}} = €\ 0.01/\text{kWh}`$ on grid charge and export, and `RTE = 80%`):
- **Free solar storage for self-consumption** pays off once the later buy price exceeds $`p_{\text{sell}} / 0.80 + 0.02`$ (e.g. exporting at `€ 0.10` vs. buying later above `€ 0.145`).
- **Grid charging for self-consumption** pays off once the later peak exceeds $`(p_{\text{buy}} + 0.01) / 0.80 + 0.02`$ (e.g. buying at `€ 0.20` requires a later peak above `€ 0.283`).
- **Active grid export (`EXPORT`)** only triggers after higher-value house demand is satisfied, when export revenue exceeds charge/opportunity cost + RTE + wear + margin.
- **Transparent "Why not?" shadow prices:** For every `HOLD` quarter, VenusPilot extracts the exact LP dual value (`marginal_energy_value_eur_kwh`) and shows the live charge/discharge break-even prices directly in `/schedule` tooltips (e.g. `Hold — value € 0.24/kWh (charge < € 0.19, dis > € 0.26)`).

Without `EpexPredictor`, VenusPilot never fabricates fake tomorrow prices by copying today — it plans over today's remaining quarters anchored on a full-day terminal value. With `EpexPredictor` enabled, predicted quarters (`is_predicted: true`) extend the lookahead smoothly (recommended `72h`) and are overwritten automatically as soon as official day-ahead prices publish around `13:05 CET`.

### 2.4 The 5 Operating Modes

The continuous LP flows map to five discrete modes, refined by practical smoothing rules:
- **Busy-hour & solar unmasking:** On expensive sunny hours where solar roughly matches demand, the battery stays in `DISCHARGE` (self-consumption) rather than `HOLD` — absorbing solar surplus automatically while standing ready for cooking or `P75`-level spikes.
- **Anti-chatter & sawtooth-aware filtering:** Small price ripples at `t = 0` (`mode_hysteresis_eur`) and isolated single-quarter grid-charge spikes (`min_charge_block_quarters`, preserving legitimate ±4-quarter hourly sawtooth dips) are filtered out to protect inverter hardware.

```mermaid
stateDiagram-v2
    [*] --> HOLD
    HOLD --> CHARGE : Cheap/negative grid power or 100% balance
    HOLD --> DISCHARGE : Expensive period (or sunny peak standby)
    HOLD --> EXPORT : Profitable export spike (if battery supports it)
    DISCHARGE --> HOLD : Cheaper hours, min SoC, or balance peak pause
    DISCHARGE --> EXPORT : Export spike beyond house demand
    EXPORT --> DISCHARGE : Export spike ends, house peak continues
    EXPORT --> HOLD : Peak ends or min SoC reached
    CHARGE --> HOLD : Block complete or balance peak pause
    CHARGE --> DISCHARGE : Direct transition into peak hours

    DISCHARGE --> EV_PAUSE : EV charging starts (<1 s)
    EXPORT --> EV_PAUSE : EV charging starts (<1 s)
    HOLD --> EV_PAUSE : EV charging starts (<1 s)
    CHARGE --> EV_PAUSE : EV starts (when grid co-charging blocked)
    EV_PAUSE --> DISCHARGE : EV stops (debounced) -> peak hours
    EV_PAUSE --> HOLD : EV stops (debounced) -> off-peak
    EV_PAUSE --> CHARGE : Cheap grid slot (when co-charging allowed)
```

---

## 3. Self-Adapting Calibration (Load Profile 2.0 & Calibration 2.0)

VenusPilot continuously learns household demand, solar response, and real battery health from SQLite telemetry (`telemetry_15m`, 90-day rolling retention), without manual schedules:

| Parameter | What It Learns | How It Adapts Safely |
| :--- | :--- | :--- |
| **Coverable Load (`load_profile_coverable_w` + 24h Hourly)** | Household non-EV, non-`away` demand **capped at `max_discharge_w`** (so 3 kW oven/dryer spikes don't trick the LP into over-charging) | Uses recency-weighted `P25`/`P50`/`P75` quantiles (**Tukey's trimean**) across 5 daily blocks; once ≥ 7 days of clean history accumulate, automatically upgrades to a smoothed **24-hour weekday/weekend hourly profile** with smooth fallback to the 5 blocks. |
| **Away Floor (`away_base_load_w`)** | True unattended household baseload for `POST /api/state` (`away`) | Derived from the quietest overnight window (`04:00–07:00` P25) instead of a full-night average, and `away` quarters are excluded from normal load calibration. |
| **Solar Yield (`pv_factor` + Multi-Plane NNLS)** | Real roof output vs. weather forecast (shading, tilt, inverter losses) | Updates `pv_factor` daily (`α = 0.10`, bounded `[0.50, 1.30]`). When `pv_multiplane_enabled: true`, fits a 4-plane virtual NNLS model (East/South/West/Flat) on Open-Meteo DNI/DHI in shadow mode and only blends it in once enough diverse samples confirm lower MAE than `pv_factor`. |
| **Usable Capacity (`measured_usable_kwh`)** | Real AC-dischargeable kWh across your configured `min_soc_pct..max_soc_pct` | Learned from real discharge/charge cycles with sufficient SoC span, slowly smoothed and bounded so BMS noise cannot distort capacity. |
| **Standby Loss & Cycle RTE (`measured_standby_loss_w`, `measured_rte`)** | Idle inverter draw separated from true cycle conversion efficiency | Measures idle standby watts separately during `HOLD` periods and removes them before computing `measured_rte` (`α = 0.05`, bounded `[0.74, 0.86]`). |
| **BMS Drift (`last_bms_drift_pct`)** | Difference between expected and BMS-reported SoC at 100% top-balance | Recorded automatically on every 100% LFP balance so you can spot gradual coulomb-counter drift early. |

---

## 4. Hardware Safety & 24/7 Reliability

Because VenusPilot runs unattended 24/7 against physical batteries, safety is built into the core and enforced across adapters via automated contract tests:

- **Shadow Mode (`DRY_RUN=true` default):** Runs full polling, planning, logging, and dashboard updates while sending **zero** write commands to the battery.
- **Hardware crash-stop target:** When grid charging starts on compatible batteries, VenusPilot writes the planned block-end SoC directly to the battery (`target_soc`), so charging stops autonomously even if the host crashes or loses power.
- **Write-on-change, read-back & drift circuit breaker:** Drivers only write when a setting actually changes, verify writes via read-back, detect unexpected external changes, and pause recovery writes (circuit breaker + alert) if repeated attempts fail — protecting inverter flash/EEPROM endurance.
- **BMS glitch filtering:** Single-poll `0%` SoC drops or implausible power/voltage spikes are filtered out until confirmed by consecutive consistent readings.
- **Peak-aware LFP cell balancing (7–14 days):** Soft-triggers a 100% top-balance from day 7 (targeting the end of expected solar surplus before the evening peak) and hard-triggers from day 14 while **pausing in `HOLD` during price peaks** so balancing never buys peak-priced power.
- **EV charging protection & persistent state:** `POST /api/ev` blocks discharging immediately (`< 1 s`) with configurable lookahead (`ev_lookahead_quarters: 8` = 2h), a `45 s` release debounce, fail-closed override interlocks (`HTTP 409` on `DISCHARGE`/`EXPORT` during active EV charging unless `force=true`), and a 12-hour safety timeout. EV state, presence (`home`/`away` with TTL), and manual overrides all persist in SQLite across container restarts.
- **Resilience & bounded storage:** Price and solar forecasts are cached in SQLite WAL so restarts during external API outages keep planning smoothly (and a non-blocking boot retry automatically picks up `EpexPredictor` after VM reboots). Automated daily SQLite backups run at `03:20` (7-day retention), operational logs are bounded with automatic secret masking, and `/health` + an internal watchdog ensure clean recovery if a background loop ever stalls.

### Failure Behavior Summary

| Scenario | Immediate Behavior | Recovery & Alerting |
| :--- | :--- | :--- |
| **Host crashes during `CHARGE`** | Battery stops autonomously at its hardware `target_soc` limit. | Docker restarts container; mode, overrides, EV/away state, balance progress, and caches restore from SQLite. |
| **Battery unreachable / write fails** | Connection closes cleanly; circuit breaker prevents endless write loops. | Sets `alarms.battery_unreachable` / `circuit_breaker_open`; retries automatically on schedule or new mode. |
| **Smart-meter feed drops (`stale`)** | Standalone P1-Bridge fails closed (`HTTP 503` or `0 W`) so virtual meters do not use frozen readings. | Sets `alarms.meter_stale` after 60 s; auto-reconnects with exponential backoff. |
| **Price or weather API outage** | Primary provider fails over to configured `fallback_type`, then cached SQLite forecasts; if cache empties completely, falls back safely to `DISCHARGE`. | Retries automatically; sets `alarms.epex_fallback` if fallback engages. |
| **External hub reboots** | Core controller and 1-second loop keep running independently on the Docker host. | External apps reconnect via `GET /api/status` & `alarms`; 12h EV timeout and `away` TTL guarantee states never get stuck. |

---

## 5. Extending VenusPilot

Want to support another battery, country price feed, solar provider, or smart meter?
- Browse the adapter contracts, starter templates (`_template.py`), and per-folder guides in **[src/venuspilot/adapters/README.md](../src/venuspilot/adapters/README.md)**.
- See **[CONTRIBUTING.md](../CONTRIBUTING.md)** for the adapter checklist and reusable contract test suites (`tests/contracts/`).
- Check **[docs/compatibility.md](compatibility.md)** for supported adapters and maintainership tiers.
