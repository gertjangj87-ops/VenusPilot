# VenusPilot — Architecture & Control Overview

> **Language / Taal:** **English** · [Nederlands](nl/architecture_and_control.md) · [Overview](../README.md) · [Installation](installation_and_configuration.md)

This document explains *how* VenusPilot makes decisions, *why* the architecture is split the way it is, and how hardware safety and modularity are enforced — keeping the focus on the solution rather than low-level code internals.

---

## 1. The Big Picture: Two Control Speeds + Core & Adapters

Controlling a home battery reliably involves two very different timescales:
1. **Fast zero-export (~1 second):** Reacting to a kettle turning on or a cloud passing over solar panels.
2. **Strategic planning (15 minutes, 36h–72h+ lookahead):** Deciding *when* to charge from the grid, *when* to save stored energy for a pricier evening peak, *when* to export back to the grid, and *when* to pause for an EV — using official Day-Ahead prices (`entsoe` / `energyzero_nl` with optional automatic fallback) plus an optional multi-day ML forecast tail (`b3nn0/EpexPredictor`, recommended `72h` / `288` quarters) that is seamlessly replaced as soon as official prices publish around `13:05 CET`.

VenusPilot deliberately **separates** those two layers so strategic restarts or software updates never interrupt sub-second balancing, and encapsulates every external dependency behind a small, swappable **adapter**:

```mermaid
flowchart LR
    subgraph Fast["Fast Layer (~1s zero-export)"]
        MeterHW["Smart Meter / CT Clamp"] --> Sidecar["Physical CT or Virtual Meter Sidecar (AstraMeter / uni-meter)"]
        Sidecar -->|"~1s zero-export"| BattHW["Home Battery"]
    end

    subgraph VP["VenusPilot Core (Docker :8080)"]
        Core["LP Planner · Self-Calibration · Safety · SQLite · HTTP API"]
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
    A_Price <--|"15m day-ahead prices"| Market["Wholesale / Utility Feed"]
    A_Solar <--|"15m irradiance"| Weather["Solar Forecast API"]
    Core <-->|"REST API (/api/*) + /live & /schedule"| Clients["Browser / Homey App / Home Assistant"]
```

- **Vendor-neutral core (`src/venuspilot/core/`):** Contains the LP optimizer, self-calibration, shared battery safety guards (BMS glitch filter + LFP cell balancing), SQLite storage, bounded non-blocking logging, and the local REST API + `/live` & `/schedule` dashboards. It has **zero** vendor-specific or smart-home hub logic.
- **Swappable adapters (`src/venuspilot/adapters/`):** Batteries, price feeds, solar providers, and smart-meter readers each live in their own folder with a clear protocol contract, starter template, and automated contract test suite.
- **Optional 1-second sidecars (`deploy/realtime_meter/`):** Managed via Docker Compose profiles (`astrameter`, `uni-meter`, or none when using a physical CT clamp or built-in P1 battery).

---

## 2. How the Strategic Optimizer Thinks

Every 15 minutes (and immediately on EV or override events), VenusPilot solves a deterministic **Linear Program (LP)** using SciPy HiGHS across all available 15-minute slots (up to 36 hours ahead, typically solved in a few milliseconds).

### 2.1 Separate Buy & Export Prices (Including Negative Prices)

Most post-net-metering dynamic contracts pay a different rate for buying power than for exporting it. VenusPilot models both explicitly (defaulting to the Dutch 2027 dynamic formula, customizable via `prices.tariff`):

```math
p_{\text{buy}}(t) = (1 + \text{VAT}) \cdot p_{\text{spot}}(t) + c_{\text{markup}} + c_{\text{tax}} \qquad p_{\text{sell}}(t) = p_{\text{spot}}(t) + c_{\text{bonus}}
```

Crucially, $`p_{\text{sell}}(t)`$ is **never clamped to zero**. When wholesale spot prices turn negative (for example on sunny, windy afternoons), the optimizer recognizes that exporting surplus PV costs money and automatically prioritizes absorbing solar power into the battery.

> **Geographic scope:** Built-in defaults and simulations target the Netherlands (no net metering, flat per-kWh grid tariff). Regions with peak-demand/capacity charges (e.g., Belgium's *capaciteitstarief*) or fixed feed-in regimes (e.g., Germany's EEG) can plug in regional price/tariff adapters or adjust the tariff parameters.

### 2.2 Usable AC Capacity (No Double-Counted Losses)

Rather than multiplying nameplate cell capacity by both Depth-of-Discharge and efficiency twice, the optimizer tracks battery state directly in **usable AC-dischargeable kWh** (for example `0 .. 4.70 kWh` across `12% .. 100%` SoC):

```math
e_{t+1} = e_t + \text{RTE} \cdot (c_{\text{grid}, t} + c_{\text{pv}, t}) - (d_{\text{house}, t} + d_{\text{export}, t})
```

Charging adds energy scaled by real round-trip efficiency (`RTE`), while discharging to the house ($`d_{\text{house}}`$) or exporting to the grid ($`d_{\text{export}}`$) subtracts 1-to-1.

### 2.3 Economic Objective & Break-Even Intuition

The LP minimizes total electricity cost plus battery wear over the horizon, crediting remaining stored energy at the end of the horizon with a conservative full-day terminal value ($`v_{\text{end}}`$):

```math
\min \sum_{t=0}^{N-1} \Big( (p_{\text{buy}, t} + m_{\text{arb}})\, c_{\text{grid}, t} + p_{\text{sell}, t}\, c_{\text{pv}, t} + (c_{\text{deg}} - p_{\text{buy}, t})\, d_{\text{house}, t} + (c_{\text{deg}} + m_{\text{arb}} - p_{\text{sell}, t})\, d_{\text{export}, t} \Big) - v_{\text{end}} \cdot e_N
```

With the default parameters ($`c_{\text{deg}} = €\ 0.02/\text{kWh}`$ discharged, $`m_{\text{arb}} = €\ 0.01/\text{kWh}`$ on grid charge and export, and `RTE = 80%`):
- **Free solar storage for self-consumption** pays off once the later buy price exceeds $`p_{\text{sell}} / 0.80 + 0.02`$ (e.g., exporting at `€ 0.10` vs. buying later above `€ 0.145`).
- **Grid charging for self-consumption** pays off once the later peak exceeds $`(p_{\text{buy}} + 0.01) / 0.80 + 0.02`$ (e.g., buying at `€ 0.20` requires a later peak above `€ 0.283` — a `€ 0.0325/kWh` buffer above pure RTE loss).
- **Active grid export (`EXPORT`)** only triggers after higher-value house demand is satisfied, when export revenue exceeds charge/opportunity cost + RTE + `€ 0.03/kWh` (most valuable when shifting negative-price midday solar into positive evening export peaks, or during extreme price spikes).

Before day-ahead prices for tomorrow are published (around `13:05 CET` in Western Europe), VenusPilot never fabricates fake prices by copying today — it plans over today's remaining quarters anchored on a full-day terminal value so thresholds stay steady throughout the day.

### 2.4 The 5 Operating Modes

The continuous LP flows are mapped cleanly to five discrete operating modes, enhanced by two practical smoothing rules:
- **Busy-hour & solar unmasking:** On expensive sunny hours where average solar roughly matches average demand, the battery stays in `DISCHARGE` (self-consumption) rather than `HOLD` — so it still absorbs solar surplus automatically while standing ready if an oven, kettle, or `P75`-level spike kicks in.
- **Anti-chatter protection:** Small price ripples around the `HOLD ↔ DISCHARGE` cutoff (`mode_hysteresis_eur`) and isolated single-quarter grid-charge spikes (`min_charge_block_quarters`) are filtered out to prevent unnecessary mode switching and hardware wear.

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

## 3. Self-Adapting Calibration (Zero Manual Schedules)

VenusPilot continuously learns three physical parameters from live SQLite telemetry (`telemetry_15m`, 90-day rolling retention), without requiring weekly calendars or holiday rules:

| Parameter | What It Learns | How It Adapts Safely |
| :--- | :--- | :--- |
| **Household Load (`load_profile_w`)** | Typical non-EV demand across 5 configurable daily blocks (`night`, `morning`, `afternoon`, `evening_peak`, `late_evening`) | Computes daily block means over the last 7 completed days with exponential recency weighting (5-day half-life). Extracts `P25`/`P50`/`P75` quantiles: **Tukey's trimean** (`0.25·P25 + 0.50·P50 + 0.25·P75`) drives the LP, while `P75` protects sunny-hour unmasking. A single outlier day holds ≤ 21% weight (cannot hijack the profile), whereas multi-day changes like summer AC adapt within 2–3 days. |
| **Solar Yield Factor (`pv_factor`)** | Ratio between actual roof output and raw weather irradiance forecast | Updated once daily on sunny days with sufficient telemetry via slow smoothing (`α = 0.10`, bounded `[0.50, 1.30]`). Absorbs shading, inverter efficiency, and roof orientation nuances automatically. |
| **Round-Trip Efficiency (`measured_rte`)** | Real AC-to-AC battery efficiency (including conversion & standby losses) | Measured from cumulative battery energy counters adjusted for SoC changes, only after sufficient time and throughput (`≥ 7 days` and `≥ 15 kWh`), smoothed slowly (`α = 0.05`, bounded `[0.74, 0.86]`). |

---

## 4. Hardware Safety & 24/7 Reliability

Because VenusPilot runs unattended 24/7 against physical batteries, safety is built into the core and enforced across adapters via automated contract tests:

- **Shadow Mode (`DRY_RUN=true` default):** Runs full polling, planning, logging, and dashboard updates while sending **zero** write commands to the battery.
- **Hardware crash-stop target:** When grid charging starts on compatible batteries, VenusPilot writes the planned block-end SoC directly to the battery (`target_soc`), so charging stops autonomously even if the host crashes or loses power.
- **Write-on-change, read-back & drift circuit breaker:** Drivers only write when a setting actually changes, verify writes via read-back, detect unexpected external changes, and pause recovery writes (circuit breaker + alert) if repeated attempts fail — protecting inverter flash/EEPROM endurance.
- **BMS glitch filtering:** Single-poll `0%` SoC drops or implausible power/voltage spikes are filtered out until confirmed by consecutive consistent readings.
- **Peak-aware LFP cell balancing (7–14 days):** Soft-triggers a 100% top-balance from day 7 (preferring cheap/sunny slots) and hard-triggers from day 14 while **pausing in `HOLD` during price peaks** so balancing never buys peak-priced power.
- **EV charging protection:** `POST /api/ev` blocks discharging immediately (`< 1 s`), uses a configurable release debounce (`45 s`) to avoid flapping, enforces fail-closed override interlocks (`HTTP 409` on `DISCHARGE`/`EXPORT` during active EV charging unless `force=true`), and enforces a 12-hour safety timeout persisted across restarts.
- **Resilience & bounded storage:** Price and solar forecasts are cached in SQLite WAL so restarts during external API outages keep planning smoothly. Automated daily SQLite backups run at `03:20` (7-day retention), operational logs are bounded both in RAM and on disk (`event_log`) with automatic secret masking, and `/health` + an internal watchdog ensure clean recovery if a background loop ever stalls.

### Failure Behavior Summary

| Scenario | Immediate Behavior | Recovery & Alerting |
| :--- | :--- | :--- |
| **Host crashes during `CHARGE`** | Battery stops autonomously at its hardware `target_soc` limit. | Docker restarts container; mode, balance progress, and caches restore from SQLite. |
| **Battery unreachable / write fails** | Connection closes cleanly; circuit breaker prevents endless write loops. | Sends deduplicated operational alert; retries automatically on schedule or new mode. |
| **Smart-meter feed drops (`stale`)** | Standalone P1-Bridge fails closed (`HTTP 503` or `0 W`) so virtual meters do not use frozen readings. | Alert sent after 60 s; auto-reconnects with exponential backoff. |
| **Price or weather API outage** | Continues planning from cached SQLite forecasts; if cache empties completely (> 36 h), falls back safely to `DISCHARGE`. | Retries automatically every hour; alerts once if fallback engages. |
| **External hub reboots** | Core controller and 1-second loop keep running independently on the Docker host. | External apps reconnect via `GET /api/status` & `alarms`; 12h EV timeout guarantees `EV_PAUSE` never gets stuck. |

---

## 5. Extending VenusPilot

Want to support another battery, country price feed, solar provider, smart meter, or smart-home platform?
- Browse the adapter contracts, starter templates (`_template.py`), and per-folder guides in **[src/venuspilot/adapters/README.md](../src/venuspilot/adapters/README.md)**.
- See **[CONTRIBUTING.md](../CONTRIBUTING.md)** for the adapter checklist and reusable contract test suites (`tests/contracts/`).
- Check **[docs/compatibility.md](compatibility.md)** for supported adapters and maintainership tiers.
